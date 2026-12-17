import json
import os
import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from _proofread_harness import (
    PipelineWorker,
    execute,
    log_records,
    make_paths,
    read_row,
)

from retranslator import export, lifecycle, store
from retranslator.constants import BACKUP_INTERVAL_CHAPTERS, BACKUP_RETENTION_COUNT
from retranslator.omp_client import OmpClient
from retranslator.runner import RunnerHaltError, run_translation


def backup_files(paths: store.WorkspacePaths) -> list[Path]:
    if not paths.backups_dir.is_dir():
        return []
    return sorted(paths.backups_dir.glob("book-*.db"))


def temp_files(paths: store.WorkspacePaths) -> list[Path]:
    if not paths.backups_dir.is_dir():
        return []
    return list(paths.backups_dir.glob("*.tmp"))


def test_verified_backup_publishes_atomic_timestamped_snapshot_with_exact_data(
    tmp_path, monkeypatch
):
    paths = make_paths(tmp_path)
    execute(paths, "UPDATE book_meta SET title = 'Known Title'")
    execute(
        paths,
        "UPDATE chapters SET final_prose = ?, translation_status = 'translated'",
        (json.dumps(["Глава текстом"], ensure_ascii=False),),
    )
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(store.os, "replace", recording_replace)
    result = store.create_verified_backup(paths)

    assert result.backup_path.is_file()
    assert result.backup_path.parent == paths.backups_dir
    assert isinstance(result.created_at, str) and result.created_at
    assert result.pruned_paths == ()
    assert re.fullmatch(r"book-\d{8}T\d{12}Z\.db", result.backup_path.name)
    assert len(replace_calls) == 1
    temp_src, destination = replace_calls[0]
    assert temp_src.parent == paths.backups_dir
    assert temp_src.name.endswith(".tmp")
    assert destination == result.backup_path
    assert temp_files(paths) == []
    assert backup_files(paths) == [result.backup_path]

    with closing(sqlite3.connect(result.backup_path)) as conn:
        store.verify_sqlite_backup(conn)
        assert conn.execute("SELECT title FROM book_meta WHERE id = 1").fetchone()[0] == (
            "Known Title"
        )
        row = conn.execute(
            "SELECT final_prose, translation_status FROM chapters WHERE chapter_num = 1"
        ).fetchone()
        assert json.loads(row[0]) == ["Глава текстом"]
        assert row[1] == "translated"


def test_retention_keeps_newest_three_and_prunes_only_after_publish(tmp_path, monkeypatch):
    paths = make_paths(tmp_path)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    results = [
        store.create_verified_backup(
            paths, now_fn=lambda index=index: start + timedelta(seconds=index)
        )
        for index in range(5)
    ]
    assert BACKUP_RETENTION_COUNT == 3
    files = backup_files(paths)
    assert len(files) == 3
    newest = [result.backup_path for result in results[-3:]]
    oldest = [result.backup_path for result in results[:2]]
    assert files == newest
    assert all(path.is_file() for path in newest)
    assert all(not path.exists() for path in oldest)
    assert results[3].pruned_paths == (oldest[0],)
    assert results[4].pruned_paths == (oldest[1],)
    bytes_before = {path: path.read_bytes() for path in files}

    real_replace = os.replace

    def failing_replace(src, dst):
        raise OSError("simulated publish failure")

    monkeypatch.setattr(store.os, "replace", failing_replace)
    with pytest.raises(store.BackupError, match="simulated publish failure"):
        store.create_verified_backup(paths, now_fn=lambda: start + timedelta(seconds=6))
    assert backup_files(paths) == files
    assert {path: path.read_bytes() for path in files} == bytes_before
    assert temp_files(paths) == []

    def failing_verify(conn):
        raise store.BackupError("PRAGMA integrity_check failed: simulated corruption")

    with pytest.raises(store.BackupError, match="simulated corruption"):
        store.create_verified_backup(
            paths,
            now_fn=lambda: start + timedelta(seconds=7),
            verify_fn=failing_verify,
        )
    assert backup_files(paths) == files
    assert {path: path.read_bytes() for path in files} == bytes_before
    assert temp_files(paths) == []

    existing_at_publish: list[list[Path]] = []

    def checking_replace(src, dst):
        existing_at_publish.append(backup_files(paths))
        return real_replace(src, dst)

    monkeypatch.setattr(store.os, "replace", checking_replace)
    sixth = store.create_verified_backup(paths, now_fn=lambda: start + timedelta(seconds=8))
    assert existing_at_publish == [files]
    assert sixth.pruned_paths == (files[0],)
    assert backup_files(paths) == [files[1], files[2], sixth.backup_path]
    assert not files[0].exists()


def test_backup_fails_on_real_foreign_key_violation_and_preserves_prior_snapshots(tmp_path):
    paths = make_paths(tmp_path)
    start = datetime(2026, 2, 1, tzinfo=UTC)
    first = store.create_verified_backup(paths, now_fn=lambda: start)
    second = store.create_verified_backup(paths, now_fn=lambda: start + timedelta(seconds=1))
    before = {path.name: path.read_bytes() for path in (first.backup_path, second.backup_path)}

    raw = sqlite3.connect(paths.db_path, autocommit=True)
    try:
        raw.execute("PRAGMA foreign_keys=OFF")
        raw.execute(
            "INSERT INTO character_facts (entity_id, chapter_num, fact_text) "
            "VALUES (999, 1, 'orphan fact')"
        )
    finally:
        raw.close()

    with pytest.raises(store.BackupError) as caught:
        store.create_verified_backup(paths, now_fn=lambda: start + timedelta(seconds=2))
    assert "foreign_key_check" in str(caught.value)
    assert backup_files(paths) == [first.backup_path, second.backup_path]
    assert {
        path.name: path.read_bytes() for path in (first.backup_path, second.backup_path)
    } == before
    assert temp_files(paths) == []
    with (
        closing(sqlite3.connect(paths.db_path)) as conn,
        pytest.raises(store.BackupError) as direct,
    ):
        store.verify_sqlite_backup(conn)
    assert "foreign_key_check" in str(direct.value)


def test_backup_fails_when_integrity_check_reports_corruption(tmp_path):
    paths = make_paths(tmp_path)
    earlier = store.create_verified_backup(paths)
    earlier_bytes = earlier.backup_path.read_bytes()

    def corrupt_verification(conn):
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        raise store.BackupError("PRAGMA integrity_check failed: simulated corrupt page 7")

    with pytest.raises(store.BackupError, match="simulated corrupt page 7") as caught:
        store.create_verified_backup(paths, verify_fn=corrupt_verification)
    assert "integrity_check" in str(caught.value)
    assert backup_files(paths) == [earlier.backup_path]
    assert earlier.backup_path.read_bytes() == earlier_bytes
    assert temp_files(paths) == []


def test_automatic_backup_triggers_at_interval_and_resets_counter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    execute(
        paths,
        "UPDATE book_meta SET chapters_since_backup = ? WHERE id = 1",
        (BACKUP_INTERVAL_CHAPTERS - 1,),
    )
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert result.chapters_translated == 1
    meta = read_row(paths, "book_meta")
    assert meta["chapters_since_backup"] == 0
    files = backup_files(paths)
    assert len(files) == 1
    assert temp_files(paths) == []
    with closing(sqlite3.connect(files[0])) as conn:
        prose = conn.execute("SELECT final_prose FROM chapters WHERE chapter_num = 1").fetchone()[0]
    assert json.loads(prose) == ["Перевод abcdefghij"]
    backup_logs = [record for record in log_records(paths) if record["stage"] == "backup"]
    assert [record["outcome"] for record in backup_logs] == ["started", "completed"]
    assert Path(backup_logs[-1]["backup_path"]) == files[0]
    assert backup_logs[-1]["pruned_count"] == 0


def test_retry_of_draft_does_not_double_increment_backup_counter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    draft_calls = 0

    def draft_responder(root):
        nonlocal draft_calls
        draft_calls += 1
        if draft_calls == 1:
            return "[C1_P1] marked prose"
        return "<chapter_heading>Глава</chapter_heading>\n\nПеревод abcdefghij"

    worker = PipelineWorker(paths, draft_responder=draft_responder)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert result.chapters_translated == 1
    assert len(worker.draft_roots) == 2
    meta = read_row(paths, "book_meta")
    assert meta["chapters_since_backup"] == 1
    assert BACKUP_INTERVAL_CHAPTERS > 1


def test_standalone_review_and_export_preserve_backup_counter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, no_review=True, auto=True)
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 1
    execute(
        paths,
        "UPDATE book_meta SET chapters_since_backup = ? WHERE id = 1",
        (BACKUP_INTERVAL_CHAPTERS - 1,),
    )

    review_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=review_worker) as client:
        run_translation(paths.book_path, client=client, no_review=False, auto=True)
    assert len(review_worker.proofread_roots) == 1
    meta = read_row(paths, "book_meta")
    assert meta["chapters_since_backup"] == BACKUP_INTERVAL_CHAPTERS - 1
    assert backup_files(paths) == []

    exported = export.export_book(paths.book_path)
    assert exported.chapter_count == 1
    assert read_row(paths, "book_meta")["chapters_since_backup"] == (BACKUP_INTERVAL_CHAPTERS - 1)
    assert backup_files(paths) == []


def test_overdue_backup_on_resume_runs_before_next_chapter_and_resets_counter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    execute(
        paths,
        "UPDATE book_meta SET chapters_since_backup = ? WHERE id = 1",
        (BACKUP_INTERVAL_CHAPTERS,),
    )
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert result.chapters_translated == 1
    files = backup_files(paths)
    assert len(files) == 1
    with closing(sqlite3.connect(files[0])) as conn:
        row = conn.execute(
            "SELECT final_prose, translation_status FROM chapters WHERE chapter_num = 1"
        ).fetchone()
    assert row[0] is None
    assert row[1] == "pending"
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 1


def test_overdue_backup_failure_halts_before_translating_pending_chapter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    earlier = store.create_verified_backup(paths)
    earlier_bytes = earlier.backup_path.read_bytes()
    execute(
        paths,
        "UPDATE book_meta SET chapters_since_backup = ? WHERE id = 1",
        (BACKUP_INTERVAL_CHAPTERS,),
    )
    worker = PipelineWorker(paths)

    def failing_verify(conn):
        raise store.BackupError("PRAGMA foreign_key_check failed: injected overdue failure")

    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(
            paths.book_path,
            client=client,
            no_review=True,
            verify_backup_fn=failing_verify,
            auto=True,
        )

    assert caught.value.stage == "backup"
    assert "injected overdue failure" in str(caught.value)
    assert worker.models == []
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert chapter["final_prose"] is None
    assert chapter["draft_prose"] is None
    assert chapter["translation_status"] == "pending"
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == "backup"
    assert "injected overdue failure" in meta["last_error_message"]
    assert meta["last_error_log_path"] is None
    assert meta["chapters_since_backup"] == BACKUP_INTERVAL_CHAPTERS
    status = lifecycle.read_runner_status(paths.status_path)
    assert status is not None and status.stage == "halted"
    assert backup_files(paths) == [earlier.backup_path]
    assert earlier.backup_path.read_bytes() == earlier_bytes
    assert temp_files(paths) == []
    backup_logs = [record for record in log_records(paths) if record["stage"] == "backup"]
    assert backup_logs[-1]["outcome"] == "halted"


def test_backup_failure_after_chapter_halts_before_next_chapter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    execute(
        paths,
        "UPDATE book_meta SET chapters_since_backup = ? WHERE id = 1",
        (BACKUP_INTERVAL_CHAPTERS - 1,),
    )
    worker = PipelineWorker(paths)

    def failing_verify(conn):
        raise store.BackupError("PRAGMA integrity_check failed: injected mid-run failure")

    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(
            paths.book_path,
            client=client,
            no_review=True,
            verify_backup_fn=failing_verify,
            auto=True,
        )

    assert caught.value.stage == "backup"
    assert len(worker.draft_roots) == 1
    chapter1 = read_row(paths, "chapters", "WHERE chapter_num = 1")
    chapter2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert chapter1["final_prose"] is not None
    assert chapter2["final_prose"] is None
    assert chapter2["draft_prose"] is None
    assert chapter2["translation_status"] == "pending"
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == "backup"
    assert "injected mid-run failure" in meta["last_error_message"]
    assert meta["chapters_since_backup"] == BACKUP_INTERVAL_CHAPTERS
    status = lifecycle.read_runner_status(paths.status_path)
    assert status is not None and status.stage == "halted"
    assert backup_files(paths) == []
    assert temp_files(paths) == []
    backup_logs = [record for record in log_records(paths) if record["stage"] == "backup"]
    assert [record["outcome"] for record in backup_logs] == ["started", "halted"]
    assert backup_logs[0]["chapter_num"] == 1


def test_backup_validation_reset_counter_and_interval_validation(tmp_path):
    paths = make_paths(tmp_path)
    with pytest.raises(ValueError, match="retention_count"):
        store.create_verified_backup(paths, retention_count=0)
    missing = store.WorkspacePaths.for_book(tmp_path / "missing.txt")
    with pytest.raises(store.BackupError):
        store.create_verified_backup(missing)

    execute(paths, "UPDATE book_meta SET chapters_since_backup = 7 WHERE id = 1")
    with closing(store.open_writer(paths.db_path)) as conn:
        store.reset_backup_counter(conn)
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 0

    with pytest.raises(ValueError, match="backup_interval"):
        run_translation(paths.book_path, backup_interval=0)
    with pytest.raises(ValueError, match="backup_interval"):
        run_translation(paths.book_path, backup_interval=-1)
