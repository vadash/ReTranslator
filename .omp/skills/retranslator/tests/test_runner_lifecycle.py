import os
import sqlite3
import stat
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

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
    stream,
)

from retranslator import export, lifecycle, store
from retranslator.constants import PAUSE_POLL_INTERVAL_SECONDS
from retranslator.omp_client import OmpClient, WorkerQuotaError
from retranslator.runner import RunnerHaltError, run_translation


class FakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


class QuotaOnceClient:
    def __init__(
        self,
        inner: OmpClient,
        *,
        reset_at: datetime | None,
        fail_stage: str = "draft",
        fail_calls: int = 1,
    ) -> None:
        self.inner = inner
        self.reset_at = reset_at
        self.fail_stage = fail_stage
        self.fail_calls = fail_calls
        self.prose_calls: list[tuple[str, str]] = []
        self.structured_calls: list[tuple[str, str]] = []
        self.on_retry = None

    def call_prose(self, *, model_selector, system_prompt_path, user_prompt, stage="draft"):
        self.prose_calls.append((stage, model_selector))
        if stage == self.fail_stage and self.fail_calls > 0:
            self.fail_calls -= 1
            raise WorkerQuotaError("quota exceeded", reset_at=self.reset_at, stage=stage)
        return self.inner.call_prose(
            model_selector=model_selector,
            system_prompt_path=system_prompt_path,
            user_prompt=user_prompt,
            stage=stage,
        )

    def call_structured(
        self, *, model_selector, system_prompt_path, user_prompt, schema_model, stage="align"
    ):
        self.structured_calls.append((stage, model_selector))
        return self.inner.call_structured(
            model_selector=model_selector,
            system_prompt_path=system_prompt_path,
            user_prompt=user_prompt,
            schema_model=schema_model,
            stage=stage,
        )


class FailingWorker(PipelineWorker):
    def __init__(
        self,
        paths,
        *,
        fail_kind: str,
        failure_kind: str,
        failures: int,
    ) -> None:
        super().__init__(paths)
        self.fail_kind = fail_kind
        self.failure_kind = failure_kind
        self.failures = failures
        self.invocations: dict[str, int] = {}

    @staticmethod
    def _kind(argv, root: ElementTree.Element) -> str:
        if "--output-schema" in argv:
            if root.tag == "memory_request":
                return "memory"
            if root.tag == "focused_review_request":
                return "focused_review"
            if root.tag == "repair_request":
                return "repair"
            return "alignment"
        if root.tag == "proofreading_request":
            return "proofread"
        return "draft"

    def _failure(self, argv, provider: str, model_name: str) -> subprocess.CompletedProcess[bytes]:
        kind = self.failure_kind
        if kind == "transient":
            return subprocess.CompletedProcess(argv, 1, b"", b"HTTP 503 Service Unavailable")
        if kind == "schema":
            return subprocess.CompletedProcess(argv, 4, b"", b"structured schema rejected")
        if kind == "auth":
            return subprocess.CompletedProcess(argv, 1, b"", b"HTTP 401 Unauthorized")
        if kind == "cli":
            return subprocess.CompletedProcess(argv, 2, b"", b"CLI crashed")
        if kind == "identity":
            output = stream("x", provider="wrong", model="wrong")
            return subprocess.CompletedProcess(argv, 0, output, b"")
        if kind == "fallback":
            return subprocess.CompletedProcess(
                argv, 0, b'{"type": "retry_fallback_model"}\n', b""
            )
        if kind == "malformed":
            return subprocess.CompletedProcess(argv, 0, b"not well formed json\n", b"")
        raise AssertionError(f"unknown failure kind: {kind}")

    def __call__(self, argv, **kwargs):
        try:
            root = ElementTree.fromstring(kwargs["input"])
        except ElementTree.ParseError:
            if self.fail_kind != "alignment" or self.failures <= 0:
                raise
            kind = "alignment"
        else:
            kind = self._kind(argv, root)
        self.invocations[kind] = self.invocations.get(kind, 0) + 1
        if kind == self.fail_kind and self.failures > 0:
            self.failures -= 1
            model_selector = argv[argv.index("--model") + 1]
            provider, _, model_part = model_selector.partition("/")
            return self._failure(argv, provider, model_part.split(":", 1)[0])
        return super().__call__(argv, **kwargs)


def test_pause_after_tx1_skips_proofreading_and_resume_runs_proofreading(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    wrote_pause = []

    def draft_responder(root):
        if not wrote_pause:
            lifecycle.write_pause_request(paths.pause_request_path)
            wrote_pause.append(True)
        return "\n\n".join(
            "Перевод " + (item.text or "") for item in root.findall("./source/paragraph")
        )

    worker = PipelineWorker(paths, draft_responder=draft_responder)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, auto=True)

    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert result.run_state == "paused"
    assert result.chapters_translated == 0
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None
    assert chapter["proofread_status"] == "pending"
    assert chapter["draft_prose"] is not None
    assert chapter["final_prose"] is None
    assert worker.proofread_models == []
    assert not paths.pause_request_path.exists()
    assert not lifecycle.is_lock_held(paths.lock_path)
    assert not paths.output_txt_path("ru").exists()
    paused_status = lifecycle.read_runner_status(paths.status_path)
    assert paused_status is not None and paused_status.stage == "paused"

    resume_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=resume_worker) as client:
        resumed = run_translation(paths.book_path, client=client, auto=True)

    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert resumed.run_state == "idle"
    assert resumed.chapters_translated == 1
    assert resume_worker.draft_models == []
    assert resume_worker.proofread_models == [EDITOR_MODEL]
    assert chapter["proofread_status"] == "completed"
    assert chapter["final_prose"] is not None
    assert meta["content_version"] == 1
    assert meta["published_version"] == 1


def test_pause_after_tx2_and_publication_does_not_start_next_chapter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    wrote_pause = []

    def proofread_responder(root):
        if not wrote_pause:
            lifecycle.write_pause_request(paths.pause_request_path)
            wrote_pause.append(True)

    worker = PipelineWorker(paths, proofread_responder=proofread_responder)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, auto=True)

    meta = read_row(paths, "book_meta")
    chapter1 = read_row(paths, "chapters", "WHERE chapter_num = 1")
    chapter2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert result.run_state == "paused"
    assert result.chapters_translated == 1
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None
    assert meta["published_version"] == 1
    assert chapter1["final_prose"] is not None
    assert chapter1["proofread_status"] == "completed"
    assert chapter2["draft_prose"] is None
    assert chapter2["final_prose"] is None
    assert chapter2["translation_status"] == "pending"
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.proofread_models == [EDITOR_MODEL]
    assert not paths.pause_request_path.exists()
    paused_status = lifecycle.read_runner_status(paths.status_path)
    assert paused_status is not None and paused_status.stage == "paused"
    published = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert "Перевод abcdefghij" in published
    assert "klmnopqrst" not in published


def test_pause_during_quota_cooldown_wakes_runner_and_pauses_cleanly(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    clock = FakeClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    reset_at = clock.now + timedelta(seconds=120)
    inner_worker = PipelineWorker(paths)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if len(clock.sleeps) == 1:
            lifecycle.write_pause_request(paths.pause_request_path)

    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=inner_worker) as inner:
        quota_client = QuotaOnceClient(inner, reset_at=reset_at)
        result = run_translation(
            paths.book_path,
            client=quota_client,
            no_review=True,
            now_fn=clock,
            sleep_fn=sleep,
            pause_poll_interval=PAUSE_POLL_INTERVAL_SECONDS,
            auto=True,
        )

    meta = read_row(paths, "book_meta")
    assert result.run_state == "paused"
    assert result.chapters_translated == 0
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None
    assert not paths.pause_request_path.exists()
    assert len(clock.sleeps) == 1
    assert clock.sleeps[0] <= PAUSE_POLL_INTERVAL_SECONDS
    assert inner_worker.draft_models == []
    assert not lifecycle.is_lock_held(paths.lock_path)


def test_quota_cooldown_auto_resumes_same_stage_and_model(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    clock = FakeClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    reset_at = clock.now + timedelta(seconds=12)
    observed_states: list[tuple[object, object]] = []
    inner_worker = PipelineWorker(paths)

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        meta = read_row(paths, "book_meta")
        observed_states.append((meta["run_state"], meta["quota_reset_at"]))

    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=inner_worker) as inner:
        quota_client = QuotaOnceClient(inner, reset_at=reset_at)
        result = run_translation(
            paths.book_path,
            client=quota_client,
            no_review=True,
            now_fn=clock,
            sleep_fn=sleep,
            pause_poll_interval=5,
            auto=True,
        )

    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert result.run_state == "idle"
    assert result.chapters_translated == 1
    assert meta["run_state"] == "idle"
    assert meta["quota_reset_at"] is None
    assert chapter["final_prose"] is not None
    assert clock.sleeps == pytest.approx([5, 5, 2])
    assert clock.now == reset_at
    assert observed_states
    assert all(state == ("waiting_quota", reset_at.isoformat()) for state in observed_states)
    assert quota_client.prose_calls == [
        ("draft", DRAFT_MODEL),
        ("draft", DRAFT_MODEL),
    ]
    assert inner_worker.draft_models == [DRAFT_MODEL]
    assert quota_client.structured_calls == [
        ("align", CHEAP_MODEL),
        ("memory", CHEAP_MODEL),
    ]


def test_quota_restart_honors_remaining_wait_before_any_worker(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    clock = FakeClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    reset_at = clock.now + timedelta(seconds=12)
    execute(
        paths,
        "UPDATE book_meta SET run_state = 'waiting_quota', quota_reset_at = ? WHERE id = 1",
        (reset_at.isoformat(),),
    )
    worker_times: list[datetime] = []

    class ClockRecordingWorker(PipelineWorker):
        def _before_call(self, argv):
            worker_times.append(clock.now)
            super()._before_call(argv)

    worker = ClockRecordingWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(
            paths.book_path,
            client=client,
            no_review=True,
            now_fn=clock,
            sleep_fn=clock.sleep,
            pause_poll_interval=5,
            auto=True,
        )

    meta = read_row(paths, "book_meta")
    assert result.run_state == "idle"
    assert result.chapters_translated == 1
    assert worker_times
    assert min(worker_times) >= reset_at
    assert clock.sleeps == pytest.approx([5, 5, 2])
    assert meta["run_state"] == "idle"
    assert meta["quota_reset_at"] is None


@pytest.mark.parametrize("offset", [None, -1])
def test_quota_without_future_reset_pauses_without_sleeping_or_switching_models(tmp_path, offset):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    clock = FakeClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    reset_at = None if offset is None else clock.now + timedelta(seconds=offset)
    inner_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=inner_worker) as inner:
        quota_client = QuotaOnceClient(inner, reset_at=reset_at)
        result = run_translation(
            paths.book_path,
            client=quota_client,
            no_review=True,
            now_fn=clock,
            sleep_fn=clock.sleep,
            auto=True,
        )

    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert result.run_state == "paused"
    assert result.chapters_translated == 0
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None
    assert clock.sleeps == []
    assert quota_client.prose_calls == [("draft", DRAFT_MODEL)]
    assert inner_worker.draft_models == []
    assert chapter["draft_prose"] is None
    assert not paths.pause_request_path.exists()


def test_transient_failure_halts_after_five_attempts_then_fresh_resume_succeeds(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = FailingWorker(
        paths, fail_kind="draft", failure_kind="transient", failures=5
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        with pytest.raises(RunnerHaltError) as caught:
            run_translation(paths.book_path, client=client, no_review=True, auto=True)
        assert caught.value.stage == "draft"
        assert worker.invocations["draft"] == 5
        meta = read_row(paths, "book_meta")
        assert meta["run_state"] == "halted"
        assert meta["last_error_stage"] == "draft"
        assert read_row(paths, "chapters")["draft_prose"] is None
        assert meta["content_version"] == 0

        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    meta = read_row(paths, "book_meta")
    assert result.chapters_translated == 1
    assert worker.invocations["draft"] == 6
    assert read_row(paths, "chapters")["final_prose"] is not None
    assert meta["run_state"] == "idle"
    assert meta["content_version"] == 1


def test_schema_failure_halts_after_three_attempts_then_fresh_resume_succeeds(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = FailingWorker(paths, fail_kind="alignment", failure_kind="schema", failures=3)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        with pytest.raises(RunnerHaltError) as caught:
            run_translation(paths.book_path, client=client, no_review=True, auto=True)
        assert caught.value.stage == "alignment"
        assert worker.invocations["alignment"] == 3
        meta = read_row(paths, "book_meta")
        assert meta["run_state"] == "halted"
        assert read_row(paths, "chapters")["draft_prose"] is None

        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert result.chapters_translated == 1
    assert worker.invocations["alignment"] == 4
    assert read_row(paths, "book_meta")["run_state"] == "idle"


def test_structural_alignment_failure_halts_after_three_attempts_then_fresh_resume_succeeds(
    tmp_path,
):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    remaining = {"failures": 3, "calls": 0}

    def alignment_responder(root):
        remaining["calls"] += 1
        source = root.findall("./source_paragraphs/paragraph")
        target = root.findall("./target_paragraphs/paragraph")
        rows = [
            {"source_seq": index, "target_seqs": [min(index, len(target))]}
            for index in range(1, len(source) + 1)
        ]
        missing = [source[-1].text] if remaining["failures"] > 0 else []
        if remaining["failures"] > 0:
            remaining["failures"] -= 1
        return {"alignments": rows, "missing_source_quotes": missing}

    worker = PipelineWorker(paths, alignment_responder=alignment_responder)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        with pytest.raises(RunnerHaltError) as caught:
            run_translation(paths.book_path, client=client, no_review=True, auto=True)
        assert caught.value.stage == "alignment"
        assert remaining["calls"] == 3
        assert read_row(paths, "chapters")["draft_prose"] is None

        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert result.chapters_translated == 1
    assert remaining["calls"] == 4
    assert read_row(paths, "book_meta")["run_state"] == "idle"


@pytest.mark.parametrize(
    ("failure_kind", "fragments"),
    [
        ("auth", ("authentication",)),
        ("cli", ("exited with code",)),
        ("identity", ("identity",)),
        ("fallback", ("fallback",)),
        ("malformed", ("ndjson",)),
    ],
)
def test_immediate_failure_halts_once_and_persists_error_metadata(
    tmp_path, failure_kind, fragments
):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = FailingWorker(paths, fail_kind="draft", failure_kind=failure_kind, failures=1)
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(paths.book_path, client=client, no_review=True, auto=True)

    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert worker.invocations["draft"] == 1
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == caught.value.stage == "draft"
    assert any(fragment in meta["last_error_message"].lower() for fragment in fragments)
    log_path = Path(meta["last_error_log_path"])
    assert log_path.is_file()
    assert log_path.parent == paths.logs_dir
    assert meta["last_error_log_path"] == str(caught.value.log_path)
    assert chapter["draft_prose"] is None
    assert meta["content_version"] == 0


def test_sqlite_write_failure_rolls_back_commit_and_records_halt_when_writable(
    tmp_path, capsys
):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    execute(
        paths,
        "CREATE TRIGGER fail_content_version BEFORE UPDATE OF content_version ON book_meta "
        "WHEN NEW.content_version > OLD.content_version "
        "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END",
    )
    worker = PipelineWorker(paths)
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(sqlite3.Error),
    ):
        run_translation(paths.book_path, client=client, no_review=True, auto=True)
    stderr = capsys.readouterr().err
    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert "simulated write failure" in stderr
    assert chapter["draft_prose"] is None
    assert chapter["final_prose"] is None
    assert meta["content_version"] == 0
    assert meta["published_version"] == 0
    assert meta["run_state"] == "halted"
    assert "simulated write failure" in meta["last_error_message"]
    assert not lifecycle.is_lock_held(paths.lock_path)


def test_abrupt_stop_is_detected_logged_and_exposed_on_result(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    prior = lifecycle.RunnerStatus(
        pid=4242,
        service_name=lifecycle.service_name_for_book(paths.book_path),
        chapter_num=1,
        stage="draft",
        started_at="2026-12-17T00:00:00+00:00",
        updated_at="2026-12-17T00:01:00+00:00",
    )
    lifecycle.write_runner_status(paths.status_path, prior)
    execute(paths, "UPDATE book_meta SET run_state = 'running' WHERE id = 1")
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert result.abrupt_stop_status == prior
    assert result.run_state == "idle"
    abrupt = [
        record for record in log_records(paths) if record["outcome"] == "abrupt_stop_detected"
    ]
    assert len(abrupt) == 1
    assert abrupt[0]["prior_pid"] == 4242
    assert abrupt[0]["prior_chapter_num"] == 1
    assert abrupt[0]["prior_stage"] == "draft"


def test_unwritable_readonly_database_reports_stderr_and_leaves_database_unchanged(
    tmp_path, capsys
):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    snapshot = paths.db_path.read_bytes()
    os.chmod(paths.db_path, stat.S_IREAD)
    try:
        worker = PipelineWorker(paths)
        with (
            OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
            pytest.raises(sqlite3.Error),
        ):
            run_translation(paths.book_path, client=client, no_review=True, auto=True)
        stderr = capsys.readouterr().err
        assert "sqlite" in stderr.lower()
        assert str(paths.db_path) in stderr
        assert paths.db_path.read_bytes() == snapshot
        assert not lifecycle.is_lock_held(paths.lock_path)
        records = log_records(paths)
        assert any(record["outcome"] == "sqlite_error" for record in records)
        halted_status = lifecycle.read_runner_status(paths.status_path)
        assert halted_status is not None and halted_status.stage == "halted"
    finally:
        os.chmod(paths.db_path, stat.S_IREAD | stat.S_IWRITE)


class _WindowsExclusiveFile:
    def __init__(self, path: Path) -> None:
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        self._kernel32.CreateFileW.restype = wintypes.HANDLE
        self._kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._kernel32.CloseHandle.restype = wintypes.BOOL
        generic_read = 0x80000000
        generic_write = 0x40000000
        open_always = 4
        file_attribute_normal = 0x80
        handle = self._kernel32.CreateFileW(
            str(path),
            generic_read | generic_write,
            0,
            None,
            open_always,
            file_attribute_normal,
            None,
        )
        if handle == ctypes.c_void_p(-1).value or handle is None:
            raise ctypes.WinError(ctypes.get_last_error())
        self._handle = handle

    def release(self) -> None:
        if self._handle is not None:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows exclusive file locking")
def test_locked_windows_export_marks_stale_continues_and_resumed_run_catches_up(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    txt_path = paths.output_txt_path("ru")
    locked = _WindowsExclusiveFile(txt_path)
    observations: dict[str, object] = {}
    draft_calls = {"count": 0}

    def draft_responder(root):
        draft_calls["count"] += 1
        if draft_calls["count"] == 2:
            before = paths.db_path.read_bytes()
            status = export.get_status(paths.book_path)
            after = paths.db_path.read_bytes()
            observations["export_stale"] = status.export_stale
            observations["published_version"] = status.published_version
            observations["content_version"] = status.content_version
            observations["status_left_db_unchanged"] = before == after
        return "\n\n".join(
            "Перевод " + (item.text or "") for item in root.findall("./source/paragraph")
        )

    worker = PipelineWorker(paths, draft_responder=draft_responder)
    try:
        with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
            first = run_translation(paths.book_path, client=client, no_review=True, auto=True)
    finally:
        locked.release()

    meta = read_row(paths, "book_meta")
    assert observations == {
        "export_stale": True,
        "published_version": 0,
        "content_version": 1,
        "status_left_db_unchanged": True,
    }
    assert first.chapters_translated == 2
    assert first.published is False
    assert meta["content_version"] == 2
    assert meta["published_version"] == 0
    assert draft_calls["count"] == 2
    records = log_records(paths)
    stale = [record for record in records if record["outcome"] == "stale_output"]
    assert stale
    assert all(str(txt_path) in record["message"] for record in stale)
    assert any(record["output_path"] == str(txt_path) for record in stale)

    db_before_export = paths.db_path.read_bytes()
    exported = export.export_book(paths.book_path)
    assert exported.chapter_count == 2
    assert paths.db_path.read_bytes() == db_before_export
    published_text = txt_path.read_text(encoding="utf-8")
    assert "Перевод abcdefghij" in published_text
    assert "Перевод klmnopqrst" in published_text

    resumed = run_translation(paths.book_path)
    meta = read_row(paths, "book_meta")
    assert resumed.run_state == "idle"
    assert resumed.chapters_translated == 0
    assert resumed.published is True
    assert meta["content_version"] == 2
    assert meta["published_version"] == 2
    assert meta["overrides_sha256"] == store.compute_overrides_sha256(paths.overrides_path)
    assert resumed.txt_path == txt_path
    assert not lifecycle.is_lock_held(paths.lock_path)


def test_atomic_status_transitions_and_structured_runner_log_fields(tmp_path, monkeypatch):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    execute(paths, "UPDATE book_meta SET active_range = '1-1' WHERE id = 1")
    captured: list[lifecycle.RunnerStatus] = []
    real_write = lifecycle.write_runner_status

    def recording_write(path, status):
        captured.append(status)
        real_write(path, status)

    monkeypatch.setattr(lifecycle, "write_runner_status", recording_write)
    ticks = {"current": datetime(2026, 12, 17, 12, 0, tzinfo=UTC)}

    def now_fn() -> datetime:
        current = ticks["current"]
        ticks["current"] += timedelta(seconds=1)
        return current

    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, now_fn=now_fn, auto=True)

    assert result.run_state == "idle"
    stages = [status.stage for status in captured]
    expected_stages = [
        "starting",
        "draft",
        "draft_alignment",
        "tx1_commit",
        "proofread",
        "revision_alignment",
        "memory",
        "continuity",
        "tx2_commit",
        "publish",
        "idle",
    ]
    positions = [stages.index(stage) for stage in expected_stages]
    assert positions == sorted(positions)
    assert len({status.started_at for status in captured}) == 1
    assert len({status.updated_at for status in captured}) == len(captured)
    assert all(status.pid == os.getpid() for status in captured)
    assert all(
        status.service_name == lifecycle.service_name_for_book(paths.book_path)
        for status in captured
    )
    assert lifecycle.read_runner_status(paths.status_path) == captured[-1]
    assert not list(paths.workspace_dir.glob(".*.tmp"))

    records = log_records(paths)
    assert records
    required_keys = {
        "timestamp",
        "book_slug",
        "active_range",
        "chapter_num",
        "stage",
        "outcome",
        "attempt",
        "reason",
        "reset_at",
        "output_path",
    }
    for record in records:
        assert required_keys <= set(record)
        assert record["book_slug"] == lifecycle.book_slug(paths.book_path) == "novel"
        assert record["active_range"] == "1-1"
        assert record["chapter_num"] == 1
    logged_stages = {record["stage"] for record in records}
    assert set(expected_stages) <= logged_stages
    publication = next(
        record
        for record in records
        if record["stage"] == "publish" and record["outcome"] == "published"
    )
    assert publication["output_path"] == str(paths.output_txt_path("ru"))
    assert publication["published_version"] == 1


def test_locked_glossary_logs_glossary_stale_output_path(tmp_path, monkeypatch):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = PipelineWorker(paths)
    real_export = export.export_book

    def fail_glossary(book_path: Path):
        real_export(book_path)
        raise PermissionError(13, "Permission denied", str(paths.glossary_path))

    monkeypatch.setattr(export, "export_book", fail_glossary)
    with OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client:
        summary = run_translation(paths.book_path, client=client, no_review=True, auto=True)
    assert summary.published is False
    records = log_records(paths)
    stale = [record for record in records if record["outcome"] == "stale_output"]
    assert stale and stale[-1]["output_path"] == str(paths.glossary_path)


def test_transient_retry_emits_structured_retry_lines_in_runner_log(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = PipelineWorker(paths)
    attempts = 0

    def flaky_worker(argv, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            return subprocess.CompletedProcess(argv, 1, b"", b"HTTP 503 Service Unavailable")
        return worker(argv, **kwargs)

    with OmpClient(subprocess_runner=flaky_worker, logs_dir=paths.logs_dir) as client:
        summary = run_translation(paths.book_path, client=client, no_review=True, auto=True)
    assert summary.chapters_translated == 1
    records = log_records(paths)
    retries = [record for record in records if record["outcome"] == "retry"]
    assert [record["attempt"] for record in retries] == [1, 2]


def test_overrides_dirty_after_prior_export_catches_up_glossary_on_resume(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",),))
    execute(
        paths,
        "UPDATE book_meta SET overrides_sha256 = ? WHERE id = 1",
        (store.compute_overrides_sha256(paths.overrides_path),),
    )
    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\n王\tКороль\ttitle\t\n", encoding="utf-8"
    )
    worker = PipelineWorker(paths)
    with OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client:
        run_translation(paths.book_path, client=client, no_review=True, auto=True)
    assert paths.glossary_path.is_file()
    assert "Король" in paths.glossary_path.read_text(encoding="utf-8")
