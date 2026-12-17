import json
import os
import site
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from _proofread_harness import (
    CHEAP_MODEL,
    DRAFT_MODEL,
    EDITOR_MODEL,
    PipelineWorker,
    execute,
    log_records,
    make_paths,
    read_row,
)

from retranslator import export, lifecycle, runner, store
from retranslator.omp_client import OmpClient

SRC_DIR = Path(__file__).resolve().parents[1] / "src"


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    paths = [str(SRC_DIR)]
    paths.extend(str(path) for path in site.getsitepackages())
    existing = env.get("PYTHONPATH")
    if existing:
        paths.append(existing)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    return env


def _base_python() -> str:
    # Windows venv launchers spawn a child interpreter, so use the real interpreter
    # when the test needs proc.kill() to terminate the process holding the lock.
    return getattr(sys, "_base_executable", sys.executable)


def _run_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "retranslator", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
        check=False,
    )


def _wait_for_file(path: Path, process: subprocess.Popen[str], timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            pytest.fail(f"child exited before signalling readiness: {stdout!r} {stderr!r}")
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for child file {path}")
        time.sleep(0.05)


def _wait_for_lock_release(lock_path: Path, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while lifecycle.is_lock_held(lock_path):
        if time.monotonic() > deadline:
            pytest.fail("runner lock was not released after child exit")
        time.sleep(0.05)


HOLD_LOCK_SCRIPT = """
import os
import sys
import time
from pathlib import Path

from retranslator.lifecycle import RunnerLock, RunnerStatus, write_runner_status

lock_path = Path(sys.argv[1])
status_path = Path(sys.argv[2])
ready_path = Path(sys.argv[3])
service_name = sys.argv[4]
lock = RunnerLock(lock_path, status_path=status_path)
lock.acquire()
try:
    write_runner_status(
        status_path,
        RunnerStatus(
            pid=os.getpid(),
            service_name=service_name,
            chapter_num=2,
            stage="draft",
            started_at="2026-12-17T00:00:00+00:00",
            updated_at="2026-12-17T00:01:00+00:00",
        ),
    )
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(0.5)
finally:
    lock.release()
"""

KILLED_WRITER_SCRIPT = """
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from retranslator import store
from retranslator.lifecycle import RunnerLock, RunnerStatus, write_runner_status

lock_path = Path(sys.argv[1])
status_path = Path(sys.argv[2])
ready_path = Path(sys.argv[3])
db_path = Path(sys.argv[4])
service_name = sys.argv[5]

lock = RunnerLock(lock_path, status_path=status_path)
lock.acquire()
try:
    meta_conn = sqlite3.connect(db_path, autocommit=True)
    try:
        meta_conn.execute("PRAGMA busy_timeout=5000")
        meta_conn.execute("BEGIN IMMEDIATE")
        meta_conn.execute(
            "UPDATE book_meta SET run_state = 'running', quota_reset_at = NULL WHERE id = 1"
        )
        meta_conn.execute("COMMIT")
    finally:
        meta_conn.close()
    write_runner_status(
        status_path,
        RunnerStatus(
            pid=os.getpid(),
            service_name=service_name,
            chapter_num=2,
            stage="tx1_commit",
            started_at="2026-12-17T00:00:00+00:00",
            updated_at="2026-12-17T00:01:00+00:00",
        ),
    )
    conn = store.open_writer(db_path)
    try:
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE chapters SET draft_prose = ? WHERE chapter_num = 2",
            (json.dumps(["partial draft"]),),
        )
        conn.execute(
            "INSERT INTO glossary (entity_id, type, source, target) "
            "VALUES (99, 'character', 'Partial', 'Частичный')"
        )
        conn.execute(
            "INSERT INTO character_facts (entity_id, chapter_num, fact_text) "
            "VALUES (99, 2, 'orphan fact')"
        )
        journal_path = db_path.with_name(db_path.name + "-journal")
        deadline = time.monotonic() + 5
        while not journal_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        ready_path.write_text(str(os.getpid()), encoding="utf-8")
        while True:
            time.sleep(0.5)
    finally:
        conn.close()
finally:
    lock.release()
"""


def _stop_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    try:
        process.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.communicate(timeout=10)


def test_cross_process_lock_cli_reports_active_runner_pause_and_abrupt_stop(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    execute(
        paths,
        "UPDATE book_meta SET run_state = 'running', active_range = '1-2' WHERE id = 1",
    )
    db_snapshot = paths.db_path.read_bytes()
    mtime_snapshot = paths.db_path.stat().st_mtime_ns
    status_path = paths.status_path
    service_name = lifecycle.service_name_for_book(paths.book_path)
    ready = tmp_path / "lock-ready.txt"
    process = subprocess.Popen(
        [
            _base_python(),
            "-c",
            HOLD_LOCK_SCRIPT,
            str(paths.lock_path),
            str(status_path),
            str(ready),
            service_name,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
    )
    try:
        _wait_for_file(ready, process)
        child_pid = int(ready.read_text(encoding="utf-8"))
        assert child_pid == process.pid
        assert lifecycle.is_lock_held(paths.lock_path)

        blocked = _run_cli(tmp_path, "translate", str(paths.book_path))
        assert blocked.returncode != 0
        assert str(child_pid) in blocked.stderr
        assert "draft" in blocked.stderr
        assert paths.db_path.read_bytes() == db_snapshot
        assert paths.db_path.stat().st_mtime_ns == mtime_snapshot
        assert not paths.db_path.with_name(paths.db_path.name + "-journal").exists()

        paused = _run_cli(tmp_path, "pause", str(paths.book_path))
        assert paused.returncode == 0, paused.stderr
        assert "pause" in paused.stdout.lower()
        assert str(child_pid) in paused.stdout
        assert "draft" in paused.stdout
        assert paths.pause_request_path.is_file()
        assert paths.db_path.read_bytes() == db_snapshot
        assert paths.db_path.stat().st_mtime_ns == mtime_snapshot

        live_json = _run_cli(tmp_path, "status", str(paths.book_path), "--json")
        assert live_json.returncode == 0, live_json.stderr
        live_data = json.loads(live_json.stdout)
        assert live_data["run_state"] == "running"
        assert live_data["active_range"] == "1-2"
        assert live_data["service_name"] == service_name
        assert live_data["runner_lock_held"] is True
        assert live_data["abrupt_stop_detected"] is False
        assert live_data["runner_status"] is not None
        assert live_data["runner_status"]["pid"] == child_pid
        assert live_data["runner_status"]["stage"] == "draft"
        assert paths.db_path.read_bytes() == db_snapshot

        live_text = _run_cli(tmp_path, "status", str(paths.book_path))
        assert live_text.returncode == 0, live_text.stderr
        assert "Active runner" in live_text.stdout
        assert str(child_pid) in live_text.stdout
        assert "draft" in live_text.stdout
    finally:
        _stop_process(process)
    _wait_for_lock_release(paths.lock_path)

    dead_json = _run_cli(tmp_path, "status", str(paths.book_path), "--json")
    assert dead_json.returncode == 0, dead_json.stderr
    dead_data = json.loads(dead_json.stdout)
    assert dead_data["run_state"] == "running"
    assert dead_data["runner_lock_held"] is False
    assert dead_data["abrupt_stop_detected"] is True
    assert dead_data["runner_status"]["pid"] == child_pid
    assert dead_data["runner_status"]["stage"] == "draft"
    assert dead_data["runner_status"]["chapter_num"] == 2

    dead_text = _run_cli(tmp_path, "status", str(paths.book_path))
    assert dead_text.returncode == 0, dead_text.stderr
    assert "Abrupt stop detected" in dead_text.stdout
    assert "dead runner" in dead_text.stdout
    assert "draft" in dead_text.stdout
    assert str(child_pid) in dead_text.stdout
    assert "chapter=2" in dead_text.stdout
    assert paths.db_path.read_bytes() == db_snapshot
    assert paths.db_path.stat().st_mtime_ns == mtime_snapshot
    assert not lifecycle.is_lock_held(paths.lock_path)


def test_killed_writer_recovers_rollback_journal_and_resumes_cleanly(tmp_path):
    paths = make_paths(
        tmp_path,
        (("abcdefghij",), ("klmnopqrst",), ("uvwxyzabcd",)),
    )
    service_name = lifecycle.service_name_for_book(paths.book_path)
    ready = tmp_path / "writer-ready.txt"
    process = subprocess.Popen(
        [
            _base_python(),
            "-c",
            KILLED_WRITER_SCRIPT,
            str(paths.lock_path),
            str(paths.status_path),
            str(ready),
            str(paths.db_path),
            service_name,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
    )
    journal_path = paths.db_path.with_name(paths.db_path.name + "-journal")
    try:
        _wait_for_file(ready, process)
        child_pid = int(ready.read_text(encoding="utf-8"))
        assert child_pid == process.pid
        assert journal_path.is_file()
        assert lifecycle.is_lock_held(paths.lock_path)
    finally:
        _stop_process(process)
    _wait_for_lock_release(paths.lock_path)
    assert journal_path.is_file()

    status = export.get_status(paths.book_path)
    assert status.run_state == "running"
    assert status.runner_lock_held is False
    assert status.abrupt_stop_detected is True
    assert status.runner_status is not None
    assert status.runner_status.pid == child_pid
    assert status.runner_status.stage == "tx1_commit"
    assert status.runner_status.chapter_num == 2
    assert not journal_path.exists()

    chapter_two = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert chapter_two["draft_prose"] is None
    assert chapter_two["final_prose"] is None
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM character_facts").fetchone()[0] == 0
        assert (
            conn.execute("SELECT COUNT(*) FROM glossary WHERE entity_id = 99").fetchone()[0]
            == 0
        )

    status_json = _run_cli(tmp_path, "status", str(paths.book_path), "--json")
    assert status_json.returncode == 0, status_json.stderr
    data = json.loads(status_json.stdout)
    assert data["run_state"] == "running"
    assert data["runner_lock_held"] is False
    assert data["abrupt_stop_detected"] is True
    assert data["runner_status"]["pid"] == child_pid
    assert data["runner_status"]["stage"] == "tx1_commit"
    assert data["runner_status"]["chapter_num"] == 2

    status_text = _run_cli(tmp_path, "status", str(paths.book_path))
    assert status_text.returncode == 0, status_text.stderr
    assert "Abrupt stop detected" in status_text.stdout
    assert "tx1_commit" in status_text.stdout
    assert str(child_pid) in status_text.stdout
    assert "chapter=2" in status_text.stdout

    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        resumed = runner.run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert resumed.run_state == "idle"
    assert resumed.abrupt_stop_status is not None
    assert resumed.abrupt_stop_status.pid == child_pid
    assert resumed.abrupt_stop_status.stage == "tx1_commit"
    assert resumed.abrupt_stop_status.chapter_num == 2
    assert resumed.chapters_translated == 3
    records = log_records(paths)
    abrupt_records = [
        record for record in records if record["outcome"] == "abrupt_stop_detected"
    ]
    assert len(abrupt_records) == 1
    assert abrupt_records[0]["prior_stage"] == "tx1_commit"
    assert abrupt_records[0]["prior_pid"] == child_pid
    assert abrupt_records[0]["chapter_num"] == 2
    chapter_two = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert chapter_two["final_prose"] is not None
    assert chapter_two["translation_status"] == "translated"
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "idle"
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM character_facts").fetchone()[0] == 0
    final_status = export.get_status(paths.book_path)
    assert final_status.abrupt_stop_detected is False
    assert final_status.run_state == "idle"


def test_cli_pause_without_runner_commits_paused_directly(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    execute(
        paths,
        "UPDATE book_meta SET run_state = 'waiting_quota', "
        "quota_reset_at = '2030-01-01T00:00:00+00:00' WHERE id = 1",
    )
    lifecycle.write_pause_request(paths.pause_request_path)

    paused = _run_cli(tmp_path, "pause", str(paths.book_path))

    assert paused.returncode == 0, paused.stderr
    assert "paused" in paused.stdout.lower()
    assert not paths.pause_request_path.exists()
    assert not lifecycle.is_lock_held(paths.lock_path)
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None

    execute(
        paths,
        "UPDATE book_meta SET run_state = 'waiting_quota', "
        "quota_reset_at = '2030-01-01T00:00:00+00:00' WHERE id = 1",
    )
    result = runner.pause_book(paths.book_path)
    assert result.book_path == paths.book_path.resolve()
    assert result.mode == "direct"
    assert result.run_state == "paused"
    assert result.active_status is None
    assert result.pause_request_path is None
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None


def test_parse_and_format_chapter_range_accepts_single_range_and_rejects_invalid():
    assert runner.parse_chapter_range("5") == (5, 5)
    assert runner.parse_chapter_range("101-150") == (101, 150)
    assert runner.parse_chapter_range("5-5") == (5, 5)
    assert runner.parse_chapter_range("1-4", max_chapter=4) == (1, 4)
    formatted = runner.format_chapter_range(5, 5)
    assert formatted == "5-5"
    assert runner.parse_chapter_range(formatted) == (5, 5)
    assert runner.parse_chapter_range(runner.format_chapter_range(2, 3)) == (2, 3)
    for bad in ("0", "-1", "10-5", "abc", "", "2-", "-2", "1-2-3", "5-x", "  "):
        with pytest.raises(ValueError):
            runner.parse_chapter_range(bad)
    with pytest.raises(ValueError):
        runner.parse_chapter_range("1-5", max_chapter=4)
    with pytest.raises(ValueError):
        runner.format_chapter_range(5, 2)


def test_explicit_chapters_range_2_3_translates_only_range_and_warns_mid_book(tmp_path):
    paths = make_paths(
        tmp_path,
        (("one text",), ("two text",), ("three text",), ("four text",)),
    )
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            no_review=True,
            chapters_range="2-3",
        )

    assert result.run_state == "idle"
    assert result.chapters_translated == 2
    assert result.active_range == "2-3"
    assert len(result.warnings) == 1
    assert "chapter 2" in result.warnings[0].lower() or "starting at chapter 2" in (
        result.warnings[0].lower()
    )
    assert "Warning:" in result.format_summary()
    meta = read_row(paths, "book_meta")
    assert meta["active_range"] == "2-3"
    assert meta["run_state"] == "idle"
    for chapter_num, expected in ((1, None), (2, "translated"), (3, "translated"), (4, None)):
        chapter = read_row(
            paths, "chapters", "WHERE chapter_num = ?", (chapter_num,)
        )
        assert chapter["translation_status"] == (
            expected if expected is not None else "pending"
        )
        if expected is None:
            assert chapter["final_prose"] is None
            assert chapter["draft_prose"] is None
        else:
            assert chapter["final_prose"] is not None
    records = log_records(paths)
    advisory = [record for record in records if record["outcome"] == "advisory"]
    assert len(advisory) == 1
    assert advisory[0]["active_range"] == "2-3"
    assert advisory[0]["book_slug"] == lifecycle.book_slug(paths.book_path)


def test_explicit_chapters_range_1_2_replaces_saved_range_without_warning(tmp_path):
    paths = make_paths(
        tmp_path,
        (("one text",), ("two text",), ("three text",), ("four text",)),
    )
    execute(paths, "UPDATE book_meta SET active_range = '2-3' WHERE id = 1")
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            no_review=True,
            chapters_range="1-2",
        )

    assert result.run_state == "idle"
    assert result.active_range == "1-2"
    assert result.warnings == ()
    assert result.chapters_translated == 2
    meta = read_row(paths, "book_meta")
    assert meta["active_range"] == "1-2"
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["translation_status"] == "translated"
        assert chapter["final_prose"] is not None
    for chapter_num in (3, 4):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["translation_status"] == "pending"
        assert chapter["final_prose"] is None


def test_bare_resume_after_completed_active_range_continues_remaining_chapters(tmp_path):
    paths = make_paths(
        tmp_path,
        (("one",), ("two",), ("three",), ("four",)),
    )

    def recording_worker():
        observed: list[str] = []

        def responder(root):
            observed.append(root.findtext("./source/paragraph") or "")
            return "\n\n".join(
                "Перевод " + (item.text or "")
                for item in root.findall("./source/paragraph")
            )

        return PipelineWorker(paths, draft_responder=responder), observed

    first_worker, first_seen = recording_worker()
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=first_worker) as client:
        first = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            no_review=True,
            chapters_range="1-2",
        )
    assert first.run_state == "idle"
    assert first.active_range == "1-2"
    assert first_seen == ["one", "two"]
    assert read_row(paths, "book_meta")["active_range"] == "1-2"
    chapter_one_before = read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"]
    chapter_two = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert chapter_two["final_prose"] is not None

    second_worker, second_seen = recording_worker()
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=second_worker) as client:
        second = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            no_review=True,
        )

    assert second.run_state == "idle"
    assert second.active_range is None
    assert second.chapters_translated == 2
    assert second_seen == ["three", "four"]
    meta = read_row(paths, "book_meta")
    assert meta["active_range"] is None
    assert meta["content_version"] == 4
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] == (
        chapter_one_before
    )
    for chapter_num in (1, 2, 3, 4):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["translation_status"] == "translated"
        assert chapter["final_prose"] is not None


def test_settings_update_applies_only_to_unfinished_stages_without_replay(tmp_path):
    paths = make_paths(
        tmp_path,
        (("one",), ("two",), ("three",)),
    )
    first_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=first_worker) as client:
        first = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            no_review=True,
            chapters_range="1-2",
        )
    assert first.chapters_translated == 2
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == DRAFT_MODEL
    assert meta["editor_model"] == EDITOR_MODEL
    assert meta["cheap_model"] == CHEAP_MODEL
    assert meta["no_review"] == 1
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["translation_status"] == "translated"
        assert chapter["proofread_status"] == "pending"
    assert read_row(paths, "chapters", "WHERE chapter_num = 3")["translation_status"] == (
        "pending"
    )

    new_draft = "provider/new-draft:high"
    new_editor = "provider/new-editor:high"
    new_cheap = "provider/new-cheap:low"
    second_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=second_worker) as client:
        second = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            translation_model=new_draft,
            editor_model=new_editor,
            cheap_model=new_cheap,
            no_review=False,
        )

    assert second.run_state == "idle"
    assert second_worker.draft_models == []
    assert second_worker.proofread_models == [new_editor, new_editor]
    assert set(second_worker.models) <= {new_editor, new_cheap}
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == new_draft
    assert meta["editor_model"] == new_editor
    assert meta["cheap_model"] == new_cheap
    assert meta["no_review"] == 0
    assert meta["active_range"] == "1-2"
    assert meta["content_version"] == 4
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["proofread_status"] == "completed"
    assert read_row(paths, "chapters", "WHERE chapter_num = 3")["translation_status"] == (
        "pending"
    )

    third_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=third_worker) as client:
        third = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
        )

    assert third.run_state == "idle"
    assert third.active_range is None
    assert third.chapters_translated == 1
    assert third_worker.draft_models == [new_draft]
    assert third_worker.proofread_models == [new_editor]
    assert read_row(paths, "book_meta")["active_range"] is None
    for chapter_num in (1, 2, 3):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["proofread_status"] == "completed"

    version_before = read_row(paths, "book_meta")["content_version"]
    fourth_worker = PipelineWorker(paths)
    later_draft = "provider/later-draft:high"
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=fourth_worker) as client:
        fourth = runner.run_translation(
            paths.book_path,
            client=client,
            auto=True,
            translation_model=later_draft,
            no_review=True,
        )
    assert fourth.chapters_translated == 0
    assert fourth_worker.models == []
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == later_draft
    assert meta["no_review"] == 1
    assert meta["content_version"] == version_before


def test_invalid_chapters_range_cli_fails_and_leaves_book_meta_untouched(tmp_path):
    paths = make_paths(
        tmp_path,
        (("one",), ("two",), ("three",), ("four",)),
    )
    before_meta = dict(read_row(paths, "book_meta"))
    before_bytes = paths.db_path.read_bytes()
    for spec in ("0", "5-2", "abc", "1-99"):
        result = _run_cli(
            tmp_path,
            "translate",
            str(paths.book_path),
            "--chapters",
            spec,
            "--no-review",
        )
        assert result.returncode != 0, (spec, result.stdout)
        assert "error:" in result.stderr
        assert "chapter" in result.stderr.lower()
        assert dict(read_row(paths, "book_meta")) == before_meta
        assert paths.db_path.read_bytes() == before_bytes
        assert not paths.db_path.with_name(paths.db_path.name + "-journal").exists()


def test_pause_succeeds_while_runner_holds_lock_before_db_created(tmp_path):
    book_path = tmp_path / "fresh.txt"
    book_path.write_text("Chapter 1\n\nBody\n", encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book_path)
    assert not paths.db_path.exists()

    with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
        lifecycle.write_runner_status(
            paths.status_path,
            lifecycle.RunnerStatus(
                pid=os.getpid(),
                service_name=lifecycle.service_name_for_book(book_path),
                chapter_num=None,
                stage="preparing",
                started_at="2026-12-17T00:00:00+00:00",
                updated_at="2026-12-17T00:00:00+00:00",
            ),
        )
        result = runner.pause_book(book_path)
    assert result.mode == "sentinel"
    assert result.pause_request_path == paths.pause_request_path
    assert lifecycle.has_pause_request(paths.pause_request_path)
    assert not paths.db_path.exists()
