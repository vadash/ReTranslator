import json
import os
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from retranslator.lifecycle import (
    RunnerLock,
    RunnerLockError,
    RunnerStatus,
    book_slug,
    clear_pause_request,
    has_pause_request,
    is_lock_held,
    read_runner_status,
    service_name_for_book,
    write_pause_request,
    write_runner_status,
)
from retranslator.store import WorkspacePaths

SERVICE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,48}$")

CHILD_SCRIPT = """
import os
import sys
import time
from pathlib import Path

from retranslator.lifecycle import RunnerLock, RunnerStatus, write_runner_status

lock_path = Path(sys.argv[1])
status_path = Path(sys.argv[2])
ready_path = Path(sys.argv[3])
lock = RunnerLock(lock_path, status_path=status_path)
lock.acquire()
try:
    status = RunnerStatus(
        pid=os.getpid(),
        service_name="retranslator-witch",
        chapter_num=5,
        stage="draft",
        started_at="2026-12-17T00:00:00Z",
        updated_at="2026-12-17T00:01:00Z",
    )
    write_runner_status(status_path, status)
    ready_path.write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(1)
finally:
    lock.release()
"""


def sample_status() -> RunnerStatus:
    return RunnerStatus(
        pid=1234,
        service_name="retranslator-witch",
        chapter_num=5,
        stage="draft",
        started_at="2026-12-17T00:00:00Z",
        updated_at="2026-12-17T00:01:00Z",
    )


def test_workspace_paths_exposes_lifecycle_files(tmp_path):
    paths = WorkspacePaths.for_book(tmp_path / "witch.txt")
    workspace = tmp_path / "witch.retranslator"
    assert paths.lock_path == workspace / "runner.lock"
    assert paths.status_path == workspace / "runner.status.json"
    assert paths.pause_request_path == workspace / "pause.request"


def test_service_name_matches_worked_examples():
    assert book_slug("witch.txt") == "witch"
    assert service_name_for_book("witch.txt") == "retranslator-witch"
    assert service_name_for_book("my novel (v1).txt") == "retranslator-my-novel-v1"


def test_service_name_is_deterministic_bounded_ascii_and_distinct():
    names = [
        "放开那个女巫.txt",
        "放开那个女巫第二部.txt",
        "a" * 60 + "1.txt",
        "a" * 60 + "2.txt",
        "café.txt",
        "cafe.txt",
        "---.txt",
        "???.txt",
    ]
    services = [service_name_for_book(name) for name in names]
    assert len(set(services)) == len(names)
    assert [service_name_for_book(name) for name in names] == services
    assert all(SERVICE_NAME_PATTERN.fullmatch(service) for service in services)
    assert "retranslator-" not in book_slug("witch.txt")


def test_runner_status_round_trip_and_payload(tmp_path):
    path = tmp_path / "runner.status.json"
    status = sample_status()
    write_runner_status(path, status)
    assert read_runner_status(path) == status
    assert RunnerStatus.from_dict(status.to_dict()) == status
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {
        "pid": 1234,
        "service_name": "retranslator-witch",
        "chapter_num": 5,
        "stage": "draft",
        "started_at": "2026-12-17T00:00:00Z",
        "updated_at": "2026-12-17T00:01:00Z",
    }
    assert sorted(item.name for item in tmp_path.iterdir()) == ["runner.status.json"]


def test_runner_status_supports_null_chapter_and_missing_or_malformed(tmp_path):
    path = tmp_path / "runner.status.json"
    status = RunnerStatus.from_dict({**sample_status().to_dict(), "chapter_num": None})
    write_runner_status(path, status)
    assert read_runner_status(path) == status
    assert read_runner_status(tmp_path / "missing.json") is None
    for content in [
        "not json",
        "[]",
        "{}",
        json.dumps({**status.to_dict(), "pid": "1234"}),
        json.dumps({**status.to_dict(), "chapter_num": "5"}),
        json.dumps({**status.to_dict(), "stage": 1}),
    ]:
        path.write_text(content, encoding="utf-8")
        assert read_runner_status(path) is None


def test_write_runner_status_cleans_temp_file_on_replace_failure(tmp_path, monkeypatch):
    path = tmp_path / "runner.status.json"
    path.write_text("original", encoding="utf-8")

    def fail_replace(source, destination):
        raise OSError("replace failed")

    monkeypatch.setattr("retranslator.lifecycle.os.replace", fail_replace)
    with pytest.raises(OSError):
        write_runner_status(path, sample_status())
    assert path.read_text(encoding="utf-8") == "original"
    assert sorted(item.name for item in tmp_path.iterdir()) == ["runner.status.json"]


def test_pause_request_atomic_lifecycle(tmp_path):
    path = tmp_path / "pause.request"
    assert not has_pause_request(path)
    write_pause_request(path)
    assert has_pause_request(path)
    assert sorted(item.name for item in tmp_path.iterdir()) == ["pause.request"]
    clear_pause_request(path)
    assert not has_pause_request(path)
    clear_pause_request(path)
    assert not has_pause_request(path)


def test_is_lock_held_missing_file_does_not_create_it(tmp_path):
    lock_path = tmp_path / "runner.lock"
    assert not is_lock_held(lock_path)
    assert not lock_path.exists()


def test_cross_process_lock_contention_reports_child_status_and_releases_on_kill(tmp_path):
    lock_path = tmp_path / "runner.lock"
    status_path = tmp_path / "runner.status.json"
    ready_path = tmp_path / "ready.txt"
    src_dir = Path(__file__).resolve().parents[1] / "src"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src_dir) + os.pathsep + env.get("PYTHONPATH", "")
    # Windows venv launchers spawn the base interpreter as a child process, so use it directly.
    python_executable = getattr(sys, "_base_executable", sys.executable)
    process = subprocess.Popen(
        [
            python_executable,
            "-c",
            CHILD_SCRIPT,
            str(lock_path),
            str(status_path),
            str(ready_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        deadline = time.monotonic() + 15
        while not ready_path.exists():
            if process.poll() is not None:
                stdout, stderr = process.communicate()
                pytest.fail(f"child exited before acquiring lock: {stdout!r} {stderr!r}")
            if time.monotonic() > deadline:
                pytest.fail("timed out waiting for child to acquire runner lock")
            time.sleep(0.05)
        child_pid = int(ready_path.read_text(encoding="utf-8"))
        assert child_pid == process.pid
        active = read_runner_status(status_path)
        assert active is not None
        assert active.pid == child_pid and active.stage == "draft"
        assert is_lock_held(lock_path)
        contender = RunnerLock(lock_path, status_path=status_path)
        with pytest.raises(RunnerLockError) as caught:
            contender.acquire()
        assert caught.value.lock_path == lock_path
        assert caught.value.active_status == active
        message = str(caught.value)
        assert str(child_pid) in message
        assert "draft" in message
        assert "retranslator-witch" in message
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate(timeout=10)
    assert not is_lock_held(lock_path)
    with RunnerLock(lock_path, status_path=status_path):
        pass
    assert lock_path.exists()
    assert not is_lock_held(lock_path)


def test_pause_request_can_be_written_while_lock_is_held(tmp_path):
    lock_path = tmp_path / "runner.lock"
    status_path = tmp_path / "runner.status.json"
    pause_path = tmp_path / "pause.request"
    with RunnerLock(lock_path, status_path=status_path):
        write_runner_status(
            status_path,
            RunnerStatus(
                pid=os.getpid(),
                service_name="retranslator-witch",
                chapter_num=1,
                stage="draft",
                started_at=datetime.now(UTC).isoformat(),
                updated_at=datetime.now(UTC).isoformat(),
            ),
        )
        write_pause_request(pause_path)
        assert has_pause_request(pause_path)
        clear_pause_request(pause_path)
        assert not has_pause_request(pause_path)
