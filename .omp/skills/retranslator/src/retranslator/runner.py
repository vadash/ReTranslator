import json
import logging
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel

from retranslator import context, continuity, export, glossary, lifecycle, repair, sample, store
from retranslator.alignment import (
    AlignmentInvariantError,
    SectionAlignmentSlice,
    align_chapter,
)
from retranslator.constants import (
    BACKUP_INTERVAL_CHAPTERS,
    CALIBRATION_WINDOW_SAMPLES,
    CHAR_RATIO_MIN_CHAPTERS,
    CHAR_RATIO_WARN_HIGH,
    CHAR_RATIO_WARN_LOW,
    CHAR_RATIO_WINDOW_CHAPTERS,
    CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    DEFAULT_INPUT_BUDGET_TOKENS,
    DEFAULT_OUTPUT_BUDGET_TOKENS,
    DEFAULT_SECTION_TARGET_UNITS,
    DRAFT_PRECEDING_PARAGRAPHS,
    EDITOR_INPUT_BUDGET_TOKENS,
    MAX_STRUCTURAL_ATTEMPTS,
    PAUSE_POLL_INTERVAL_SECONDS,
    REPAIR_MODEL_INPUT_BUDGET_TOKENS,
)
from retranslator.continuity import AdvisoryConflictItem, AdvisoryReviewItem
from retranslator.contracts import AlignmentOut, MemoryOut
from retranslator.memory import (
    SectionMemorySlice,
    extract_chapter_memory,
)
from retranslator.omp_client import (
    OmpClient,
    ProseResult,
    StructuredResult,
    WorkerError,
    WorkerQuotaError,
    WorkerTruncationError,
)
from retranslator.prepare import prepare_book
from retranslator.proofreading import (
    ProofreadFormatError,
    ProofreadRequest,
    plan_edit_sections,
    proofread_section,
    split_edit_section_in_half,
)
from retranslator.sectioning import (
    OverflowFallbackResult,
    compute_section_cap,
    estimate_paragraphs_units,
    plan_sections,
    split_section_in_half,
)
from retranslator.translation import (
    DraftFormatError,
    DraftResult,
    SourceParagraph,
    decode_prose_paragraphs,
    draft_section,
)

logger = logging.getLogger(__name__)


class RunnerHaltError(RuntimeError):
    def __init__(self, message: str, *, stage: str, log_path: Path | None = None) -> None:
        self.stage = stage
        self.log_path = log_path
        super().__init__(message)


@dataclass(frozen=True)
class CharRatioDiagnostic:
    ratio: float
    baseline_median: float
    relative_ratio: float
    reason: str


@dataclass(frozen=True)
class ChapterRunResult:
    chapter_num: int
    translated_heading: str | None
    paragraph_count: int
    published: bool
    diagnostic: CharRatioDiagnostic | None


@dataclass(frozen=True)
class RunSummary:
    book_path: Path
    chapters_translated: int
    published: bool
    txt_path: Path | None
    glossary_path: Path | None
    diagnostics_logged: int
    run_state: str = "idle"
    abrupt_stop_status: lifecycle.RunnerStatus | None = None
    active_range: str | None = None
    warnings: tuple[str, ...] = ()
    awaiting_sample_approval: bool = False
    sample_presentation: sample.SamplePresentation | None = None

    def format_summary(self) -> str:
        if self.sample_presentation is not None:
            lines = [
                "Translated 0 production chapters; awaiting Sample approval.",
                f"Book: {self.book_path}",
                self.sample_presentation.format_presentation(),
            ]
            if self.active_range is not None:
                lines.insert(2, f"Active range: {self.active_range}")
            for warning in self.warnings:
                lines.append(f"Warning: {warning}")
            if self.run_state != "idle":
                lines.append(f"Run state: {self.run_state}")
            return "\n".join(lines)
        lines = [
            f"Translated {self.chapters_translated} chapters: {self.book_path}",
            f"Advisory diagnostics: {self.diagnostics_logged}",
        ]
        if self.active_range is not None:
            lines.append(f"Active range: {self.active_range}")
        if self.abrupt_stop_status is not None:
            prior = self.abrupt_stop_status
            lines.append(
                f"Recovered abrupt stop: prior pid={prior.pid} stage={prior.stage} "
                f"chapter={prior.chapter_num}"
            )
        for warning in self.warnings:
            lines.append(f"Warning: {warning}")
        if self.run_state != "idle":
            lines.append(f"Run state: {self.run_state}")
        if self.published:
            lines.extend([f"Published: {self.txt_path}", f"Glossary: {self.glossary_path}"])
        else:
            lines.append("Not published; committed work remains in book.db.")
        return "\n".join(lines)


RunResult = RunSummary


@dataclass(frozen=True, slots=True)
class PauseResult:
    book_path: Path
    mode: str
    run_state: str
    active_status: lifecycle.RunnerStatus | None
    pause_request_path: Path | None


def _parse_chapter_number(token: str, spec: str) -> int:
    if not token or not token.isascii() or not token.isdigit():
        raise ValueError(f"Invalid chapter range {spec!r}; expected N or START-END")
    value = int(token)
    if value < 1:
        raise ValueError(f"Invalid chapter range {spec!r}; chapter numbers start at 1")
    return value


def format_chapter_range(start: int, end: int) -> str:
    if isinstance(start, bool) or not isinstance(start, int) or start < 1:
        raise ValueError("start chapter must be a positive integer")
    if isinstance(end, bool) or not isinstance(end, int) or end < 1:
        raise ValueError("end chapter must be a positive integer")
    if start > end:
        raise ValueError(f"start chapter {start} exceeds end chapter {end}")
    return f"{start}-{end}"


def parse_chapter_range(spec: str, *, max_chapter: int | None = None) -> tuple[int, int]:
    text = spec.strip()
    if not text:
        raise ValueError("Chapter range must not be empty")
    parts = text.split("-")
    if len(parts) == 1:
        start = _parse_chapter_number(parts[0], spec)
        end = start
    elif len(parts) == 2:
        start = _parse_chapter_number(parts[0], spec)
        end = _parse_chapter_number(parts[1], spec)
    else:
        raise ValueError(f"Invalid chapter range {spec!r}; expected N or START-END")
    if start > end:
        raise ValueError(
            f"Invalid chapter range {spec!r}; start chapter {start} exceeds end chapter {end}"
        )
    if max_chapter is not None:
        if isinstance(max_chapter, bool) or not isinstance(max_chapter, int) or max_chapter < 1:
            raise ValueError("max_chapter must be a positive integer")
        if end > max_chapter:
            raise ValueError(
                f"Chapter range {format_chapter_range(start, end)} exceeds book chapter "
                f"count {max_chapter}"
            )
    return start, end


def _read_book_run_state(paths: store.WorkspacePaths) -> str:
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        row = conn.execute("SELECT run_state FROM book_meta WHERE id = 1").fetchone()
    if row is None:
        raise ValueError("Book metadata row is missing; book is not prepared")
    return str(row[0] or "idle")


def _sentinel_pause_result(paths: store.WorkspacePaths) -> PauseResult:
    lifecycle.write_pause_request(paths.pause_request_path)
    active = lifecycle.read_runner_status(paths.status_path)
    try:
        current_state = _read_book_run_state(paths)
    except (OSError, sqlite3.Error, ValueError):
        current_state = "running"
    return PauseResult(
        book_path=paths.book_path,
        mode="sentinel",
        run_state=current_state,
        active_status=active,
        pause_request_path=paths.pause_request_path,
    )


def pause_book(book_path: Path | str) -> PauseResult:
    paths = store.WorkspacePaths.for_book(book_path)
    if lifecycle.is_lock_held(paths.lock_path):
        return _sentinel_pause_result(paths)
    if not paths.db_path.is_file():
        raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
    try:
        with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                cursor = conn.execute(
                    "UPDATE book_meta SET run_state = 'paused', quota_reset_at = NULL WHERE id = 1"
                )
                if cursor.rowcount == 0:
                    raise ValueError("Book metadata row is missing; book is not prepared")
            lifecycle.clear_pause_request(paths.pause_request_path)
    except lifecycle.RunnerLockError:
        return _sentinel_pause_result(paths)
    return PauseResult(
        book_path=paths.book_path,
        mode="direct",
        run_state="paused",
        active_status=None,
        pause_request_path=None,
    )


def compute_char_ratio(
    source_texts: Sequence[str],
    target_texts: Sequence[str],
) -> float | None:
    source_chars = sum(len("".join(text.split())) for text in source_texts)
    if source_chars == 0:
        return None
    target_chars = sum(len("".join(text.split())) for text in target_texts)
    return target_chars / source_chars


def evaluate_char_ratio_diagnostic(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    source_texts: Sequence[str],
    target_texts: Sequence[str],
) -> CharRatioDiagnostic | None:
    current_ratio = compute_char_ratio(source_texts, target_texts)
    if current_ratio is None:
        return None
    rows = conn.execute(
        "SELECT chapter_num, final_prose FROM chapters "
        "WHERE origin = 'generated' AND final_prose IS NOT NULL AND chapter_num != ? "
        "ORDER BY chapter_num DESC LIMIT ?",
        (chapter_num, CHAR_RATIO_WINDOW_CHAPTERS),
    ).fetchall()
    baseline: list[float] = []
    for other_num, final_prose in rows:
        source = [
            text
            for (text,) in conn.execute(
                "SELECT text FROM source_paragraphs WHERE chapter_num = ? ORDER BY seq",
                (other_num,),
            )
        ]
        ratio = compute_char_ratio(source, decode_prose_paragraphs(final_prose))
        if ratio is not None:
            baseline.append(ratio)
    if len(baseline) < CHAR_RATIO_MIN_CHAPTERS:
        return None
    median = statistics.median(baseline)
    if median == 0:
        return None
    relative = current_ratio / median
    if CHAR_RATIO_WARN_LOW <= relative <= CHAR_RATIO_WARN_HIGH:
        return None
    reason = (
        f"char ratio {current_ratio:.2f} is {relative:.2f}x baseline median "
        f"{median:.2f} (expected {CHAR_RATIO_WARN_LOW:.2f}..{CHAR_RATIO_WARN_HIGH:.2f})"
    )
    return CharRatioDiagnostic(current_ratio, median, relative, reason)


def load_source_paragraphs(conn: sqlite3.Connection, chapter_num: int) -> list[SourceParagraph]:
    return [
        SourceParagraph(seq, text, bool(scene))
        for seq, text, scene in conn.execute(
            "SELECT seq, text, is_scene_break FROM source_paragraphs "
            "WHERE chapter_num = ? ORDER BY seq",
            (chapter_num,),
        )
    ]


@dataclass
class _LiveSection:
    part: list[SourceParagraph]
    draft: list[str] | None = None
    output_tokens: int | None = None
    attempts: int = 0


@dataclass
class _EditSection:
    part: list[SourceParagraph]
    prose: list[str] | None = None
    output_tokens: int | None = None
    attempts: int = 0


def default_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ChapterLogContext:
    paths: store.WorkspacePaths
    chapter_num: int | None
    active_range: str | None
    now_fn: Callable[[], datetime] = default_now

    def log(
        self,
        *,
        stage: str,
        outcome: str,
        message: str,
        reason: str | None = None,
        attempt: int | None = None,
        reset_at: str | None = None,
        output_path: str | None = None,
        **details: object,
    ) -> None:
        record = {
            "timestamp": self.now_fn().isoformat(),
            "book_slug": lifecycle.book_slug(self.paths.book_path),
            "active_range": self.active_range,
            "chapter_num": self.chapter_num,
            "stage": stage,
            "outcome": outcome,
            "attempt": attempt,
            "reason": reason,
            "reset_at": reset_at,
            "output_path": output_path,
            "message": message,
            **details,
        }
        structured = json.dumps(record, ensure_ascii=False, sort_keys=True)
        logger.info("%s | %s", message, structured)
        try:
            self.paths.logs_dir.mkdir(parents=True, exist_ok=True)
            with (self.paths.logs_dir / "runner.log").open("a", encoding="utf-8") as stream:
                stream.write(structured + "\n")
        except OSError as exc:
            logger.warning("Could not append runner log in %s: %s", self.paths.logs_dir, exc)


def log_override_pause(
    paths: store.WorkspacePaths,
    *,
    chapter_num: int | None,
    exc: export.OverridesValidationError,
) -> None:
    prefix = f"chapter {chapter_num}" if chapter_num is not None else "run"
    ChapterLogContext(paths, chapter_num, None).log(
        stage="overrides",
        outcome="paused",
        reason=str(exc),
        message=f"{prefix}: paused on invalid overrides/style: {exc}",
        error_path=str(exc.path),
        error_line=exc.line_num,
    )


def _report_sqlite_failure(
    paths: store.WorkspacePaths,
    exc: sqlite3.Error,
    *,
    chapter_num: int | None,
    active_range: str | None,
    stage: str,
    attempt_halt: bool,
) -> None:
    if attempt_halt:
        try:
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                conn.execute(
                    "UPDATE book_meta SET run_state = 'halted', last_error_stage = ?, "
                    "last_error_message = ?, last_error_log_path = NULL WHERE id = 1",
                    (stage, f"SQLite failure: {exc}"),
                )
        except sqlite3.Error:
            pass
    message = f"SQLite failure at {paths.db_path} during {stage}: {exc}"
    ChapterLogContext(paths, chapter_num, active_range).log(
        stage=stage,
        outcome="sqlite_error",
        reason=str(exc),
        message=message,
    )
    logger.error(message)
    print(f"error: {message}", file=sys.stderr)


def _structural_attempts(attempt_counts: Iterable[int], exc: BaseException) -> int | None:
    if isinstance(exc, WorkerError):
        return None
    return max(attempt_counts, default=0) or None


def _persist_halt_state(
    paths: store.WorkspacePaths,
    *,
    stage: str,
    message: str,
    log_path: Path | None,
    chapter_num: int | None,
    active_range: str | None,
) -> None:
    try:
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
            conn.execute(
                "UPDATE book_meta SET run_state = 'halted', last_error_stage = ?, "
                "last_error_message = ?, last_error_log_path = ? WHERE id = 1",
                (stage, message, str(log_path) if log_path is not None else None),
            )
    except sqlite3.Error as db_exc:
        _report_sqlite_failure(
            paths,
            db_exc,
            chapter_num=chapter_num,
            active_range=active_range,
            stage=stage,
            attempt_halt=False,
        )


def _halt_chapter(
    log_context: ChapterLogContext,
    paths: store.WorkspacePaths,
    *,
    stage: str,
    exc: BaseException,
    attempts: int | None = None,
) -> None:
    log_path = exc.log_path if isinstance(exc, WorkerError) else None
    if attempts is None and isinstance(exc, WorkerError):
        attempts = exc.attempts
    log_context.log(
        stage=stage,
        outcome="halted",
        attempt=attempts,
        reason=str(exc),
        message=f"chapter {log_context.chapter_num}: halted at stage {stage}: {exc}",
        error_log_path=str(log_path) if log_path is not None else None,
    )
    _persist_halt_state(
        paths,
        stage=stage,
        message=str(exc),
        log_path=log_path,
        chapter_num=log_context.chapter_num,
        active_range=log_context.active_range,
    )


def run_verified_backup(
    paths: store.WorkspacePaths,
    *,
    log_fn: Callable[..., None],
    now_fn: Callable[[], datetime],
    verify_backup_fn: Callable[[sqlite3.Connection], None] | None,
    operation: str = "backup",
    on_start: Callable[[], None] | None = None,
    chapter_num: int | None = None,
    active_range: str | None = None,
    reset_counter: bool = True,
) -> store.BackupResult:
    if on_start is not None:
        on_start()
    try:
        backup = store.create_verified_backup(
            paths,
            now_fn=now_fn,
            verify_fn=verify_backup_fn,
        )
    except store.BackupError as exc:
        label = "backup" if operation == "backup" else f"{operation} backup"
        log_fn(
            stage="backup",
            outcome="halted",
            reason=str(exc),
            message=f"{label} failed: {exc}",
        )
        _persist_halt_state(
            paths,
            stage="backup",
            message=str(exc),
            log_path=None,
            chapter_num=chapter_num,
            active_range=active_range,
        )
        raise RunnerHaltError(str(exc), stage="backup") from exc
    if reset_counter:
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
            store.reset_backup_counter(conn)
    log_fn(
        stage="backup",
        outcome="completed",
        message=f"verified backup created: {backup.backup_path}",
        backup_path=str(backup.backup_path),
        pruned_count=len(backup.pruned_paths),
    )
    return backup


def _maybe_run_scheduled_backup(
    paths: store.WorkspacePaths,
    lifecycle_obj: "_RunLifecycle",
    *,
    backup_interval: int,
    now_fn: Callable[[], datetime],
    verify_backup_fn: Callable[[sqlite3.Connection], None] | None,
) -> None:
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        row = conn.execute("SELECT chapters_since_backup FROM book_meta WHERE id = 1").fetchone()
    if row is None or int(row[0]) < backup_interval:
        return
    run_verified_backup(
        paths,
        log_fn=lifecycle_obj.log,
        on_start=lambda: lifecycle_obj.transition("backup"),
        chapter_num=lifecycle_obj.chapter_num,
        active_range=lifecycle_obj.active_range,
        now_fn=now_fn,
        verify_backup_fn=verify_backup_fn,
    )


class _PauseRequested(Exception):
    pass


_UNSET = object()


def _parse_quota_timestamp(raw: str | None) -> datetime | None:
    if not raw:
        return None
    normalized = raw.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return store.as_utc(parsed)


class _RunLifecycle:
    def __init__(
        self,
        paths: store.WorkspacePaths,
        *,
        now_fn: Callable[[], datetime],
        sleep_fn: Callable[[float], None],
        pause_poll_interval: float,
        active_range: str | None,
    ) -> None:
        self.paths = paths
        self.now_fn = now_fn
        self.sleep_fn = sleep_fn
        self.pause_poll_interval = pause_poll_interval
        self.active_range = active_range
        self.pid = os.getpid()
        self.service_name = lifecycle.service_name_for_book(paths.book_path)
        self.started_at = now_fn().isoformat()
        self.chapter_num: int | None = None
        self.stage = "starting"

    def _write_status(self, stage: str) -> None:
        status = lifecycle.RunnerStatus(
            pid=self.pid,
            service_name=self.service_name,
            chapter_num=self.chapter_num,
            stage=stage,
            started_at=self.started_at,
            updated_at=self.now_fn().isoformat(),
        )
        lifecycle.write_runner_status(self.paths.status_path, status)
        self.stage = stage

    def log(
        self,
        *,
        stage: str,
        outcome: str,
        message: str,
        reason: str | None = None,
        attempt: int | None = None,
        reset_at: str | None = None,
        output_path: str | None = None,
        chapter_num: int | None | object = _UNSET,
        **details: object,
    ) -> None:
        context_chapter = self.chapter_num if chapter_num is _UNSET else chapter_num
        ChapterLogContext(
            self.paths,
            cast(int | None, context_chapter),
            self.active_range,
            self.now_fn,
        ).log(
            stage=stage,
            outcome=outcome,
            message=message,
            reason=reason,
            attempt=attempt,
            reset_at=reset_at,
            output_path=output_path,
            **details,
        )

    def transition(self, stage: str) -> None:
        self._write_status(stage)
        self.log(stage=stage, outcome="started", message=f"stage {stage}")

    def on_stage(self, stage: str) -> None:
        self.transition(stage)

    def paused(self, reason: str) -> None:
        with closing(store.open_writer(self.paths.db_path)) as conn, store.write_transaction(conn):
            conn.execute(
                "UPDATE book_meta SET run_state = 'paused', quota_reset_at = NULL WHERE id = 1"
            )
        lifecycle.clear_pause_request(self.paths.pause_request_path)
        self._write_status("paused")
        self.log(
            stage="paused",
            outcome="paused",
            reason=reason,
            message=f"runner paused: {reason}",
        )
        raise _PauseRequested()

    def check_pause(self, reason: str = "pause requested") -> None:
        if lifecycle.has_pause_request(self.paths.pause_request_path):
            self.paused(reason)

    def wait_for_quota(
        self,
        reset_at: datetime,
        *,
        reason: str,
        quota_stage: str,
        commit_waiting: bool,
        commit_resume: bool,
    ) -> None:
        reset_at = store.as_utc(reset_at)
        reset_iso = reset_at.isoformat()
        resume_stage = self.stage
        if commit_waiting:
            with (
                closing(store.open_writer(self.paths.db_path)) as conn,
                store.write_transaction(conn),
            ):
                conn.execute(
                    "UPDATE book_meta SET run_state = 'waiting_quota', quota_reset_at = ? "
                    "WHERE id = 1",
                    (reset_iso,),
                )
        self._write_status("waiting_quota")
        self.log(
            stage="waiting_quota",
            outcome="waiting_quota",
            reason=reason,
            reset_at=reset_iso,
            message=f"quota cooldown until {reset_iso}",
            quota_stage=quota_stage,
        )
        while True:
            self.check_pause("pause requested during quota cooldown")
            current = store.as_utc(self.now_fn())
            if current >= reset_at:
                break
            remaining = (reset_at - current).total_seconds()
            sleep_for = min(self.pause_poll_interval, remaining)
            if sleep_for <= 0:
                break
            self.sleep_fn(sleep_for)
        if commit_resume:
            with (
                closing(store.open_writer(self.paths.db_path)) as conn,
                store.write_transaction(conn),
            ):
                conn.execute(
                    "UPDATE book_meta SET run_state = 'running', quota_reset_at = NULL WHERE id = 1"
                )
        self._write_status(resume_stage)
        self.log(
            stage=quota_stage,
            outcome="quota_resume",
            reason=reason,
            reset_at=reset_iso,
            message=f"quota reset reached at {reset_iso}; resuming",
        )

    def handle_quota(self, exc: WorkerQuotaError) -> None:
        now = store.as_utc(self.now_fn())
        reset_at = store.as_utc(exc.reset_at) if exc.reset_at is not None else None
        quota_stage = exc.stage or self.stage
        if reset_at is None or reset_at <= now:
            self.paused("quota without reliable reset time")
            return
        self.wait_for_quota(
            reset_at,
            reason=str(exc),
            quota_stage=quota_stage,
            commit_waiting=True,
            commit_resume=True,
        )


class _LifecycleClient:
    def __init__(self, inner: OmpClient, run_lifecycle: _RunLifecycle) -> None:
        self._inner = inner
        self._lifecycle = run_lifecycle

    def _on_worker_retry(self, stage: str, attempt: int, error: WorkerError) -> None:
        self._lifecycle.log(
            stage=stage,
            outcome="retry",
            attempt=attempt,
            reason=str(error),
            message=f"worker retry after attempt {attempt} in stage {stage}: {error}",
        )

    def _with_quota[T](self, call: Callable[[], T]) -> T:
        previous_on_retry = self._inner.on_retry
        self._inner.on_retry = self._on_worker_retry
        try:
            while True:
                try:
                    return call()
                except WorkerQuotaError as exc:
                    self._lifecycle.handle_quota(exc)
        finally:
            self._inner.on_retry = previous_on_retry

    def call_prose(
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        stage: str = "draft",
    ) -> ProseResult:
        return self._with_quota(
            lambda: self._inner.call_prose(
                model_selector=model_selector,
                system_prompt_path=system_prompt_path,
                user_prompt=user_prompt,
                stage=stage,
            )
        )

    def call_structured[T: BaseModel](
        self,
        *,
        model_selector: str,
        system_prompt_path: Path,
        user_prompt: str,
        schema_model: type[T],
        stage: str = "align",
    ) -> StructuredResult[T]:
        return self._with_quota(
            lambda: self._inner.call_structured(
                model_selector=model_selector,
                system_prompt_path=system_prompt_path,
                user_prompt=user_prompt,
                schema_model=schema_model,
                stage=stage,
            )
        )


def _resolve_stale_output_path(
    exc: OSError,
    *,
    txt_path: Path,
    glossary_path: Path,
) -> Path:
    candidates = [exc.filename2, exc.filename]
    for candidate in candidates:
        if not isinstance(candidate, (str, bytes, os.PathLike)):
            continue
        raw = os.fsdecode(candidate)
        if not raw:
            continue
        resolved = Path(raw)
        if resolved == glossary_path or (
            resolved.parent == glossary_path.parent
            and resolved.name.startswith(f".{glossary_path.name}.")
        ):
            return glossary_path
        if resolved == txt_path or resolved.name.startswith(f".{txt_path.name}."):
            return txt_path
    return txt_path


def _build_run_summary(
    paths: store.WorkspacePaths,
    *,
    results: Sequence[ChapterRunResult],
    published_catchup: bool,
    target_lang: str,
    run_state: str,
    abrupt_stop_status: lifecycle.RunnerStatus | None,
    active_range: str | None = None,
    warnings: Sequence[str] = (),
) -> RunSummary:
    published = results[-1].published if results else published_catchup
    return RunSummary(
        paths.book_path,
        len(results),
        published,
        paths.output_txt_path(target_lang) if published else None,
        paths.glossary_path if published else None,
        sum(result.diagnostic is not None for result in results),
        run_state=run_state,
        abrupt_stop_status=abrupt_stop_status,
        active_range=active_range,
        warnings=tuple(warnings),
    )


def publish_chapter(
    paths: store.WorkspacePaths,
    *,
    log_context: ChapterLogContext,
    target_lang: str,
    content_version: int,
) -> bool:
    overrides_hash = store.compute_overrides_sha256(paths.overrides_path)
    output_path = paths.output_txt_path(target_lang)
    try:
        export.export_book(paths.book_path)
    except OSError as exc:
        stale_path = _resolve_stale_output_path(
            exc, txt_path=output_path, glossary_path=paths.glossary_path
        )
        logger.warning(
            "Export skipped for locked or unwritable output %s (stale published_version): %s",
            stale_path,
            exc,
        )
        log_context.log(
            stage="publish",
            outcome="stale_output",
            reason=str(exc),
            output_path=str(stale_path),
            message=(
                f"chapter {log_context.chapter_num}: export skipped for locked or unwritable "
                f"output path {stale_path}: {exc}"
            ),
        )
        return False
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET published_version = ?, overrides_sha256 = ? WHERE id = 1",
            (content_version, overrides_hash),
        )
    log_context.log(
        stage="publish",
        outcome="published",
        output_path=str(output_path),
        message=(
            f"chapter {log_context.chapter_num}: published output "
            f"(published_version={content_version}, path={output_path})"
        ),
        published_version=content_version,
    )
    return True


def load_memory_glossary_hints(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    terms = [
        (str(source), str(target), str(entity_type))
        for source, target, entity_type in conn.execute(
            "SELECT source, target, type FROM glossary "
            "WHERE origin_chapter_num IS NULL OR origin_chapter_num < ? "
            "ORDER BY entity_id",
            (chapter_num,),
        )
    ]
    aliases = [
        (str(source_alias), str(target_alias))
        for source_alias, target_alias in conn.execute(
            "SELECT source_alias, target_alias FROM glossary_aliases ORDER BY alias_id"
        )
    ]
    return terms, aliases


def _draft_section_with_retries(
    *,
    log_context: ChapterLogContext,
    client: OmpClient,
    translation_model: str,
    target_lang: str,
    section: _LiveSection,
    original_heading: str | None,
    is_first_section: bool,
    preceding_draft_paragraphs: Sequence[str],
    chapter_context: context.ChapterContext | None,
) -> DraftResult:
    while True:
        section.attempts += 1
        try:
            return draft_section(
                client=client,
                model_selector=translation_model,
                target_lang=target_lang,
                source_paragraphs=section.part,
                original_heading=original_heading,
                is_first_section=is_first_section,
                preceding_draft_paragraphs=preceding_draft_paragraphs,
                chapter_context=chapter_context,
            )
        except DraftFormatError as exc:
            if section.attempts >= MAX_STRUCTURAL_ATTEMPTS:
                raise
            log_context.log(
                stage="draft",
                outcome="retry",
                reason=str(exc),
                attempt=section.attempts,
                message=(
                    f"chapter {log_context.chapter_num}: draft format failure on attempt "
                    f"{section.attempts}; retrying section"
                ),
            )


def _offending_section_indices(
    sections: Sequence[_LiveSection | _EditSection],
    offending_source_seqs: set[int],
    *,
    fallback_all: bool = False,
) -> set[int]:
    indices = {
        index
        for index, section in enumerate(sections)
        if any(paragraph.seq in offending_source_seqs for paragraph in section.part)
    }
    if not indices and fallback_all:
        return set(range(len(sections)))
    return indices


def _retry_alignment_failure(
    sections: Sequence[_LiveSection | _EditSection],
    exc: AlignmentInvariantError,
    *,
    log_context: ChapterLogContext,
    proofread: bool,
) -> bool:
    retry_indices = _offending_section_indices(
        sections,
        set(exc.offending_source_seqs),
        fallback_all=proofread,
    )
    if not retry_indices or any(
        sections[index].attempts >= MAX_STRUCTURAL_ATTEMPTS for index in retry_indices
    ):
        return False
    for index in retry_indices:
        section = sections[index]
        if isinstance(section, _LiveSection):
            section.draft = None
        else:
            section.prose = None
        section.output_tokens = None
    log_context.log(
        stage="proofread" if proofread else "alignment",
        outcome="retry",
        reason=str(exc),
        attempt=sections[min(retry_indices)].attempts,
        message=(
            f"chapter {log_context.chapter_num}: "
            f"{'proofread alignment' if proofread else 'alignment'} invariant failure; "
            f"retrying {len(retry_indices)} offending "
            f"{'edit section' if proofread else 'section'}(s)"
        ),
        retry_section_count=len(retry_indices),
    )
    return True


def _write_draft_checkpoint(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    prose_json: str,
    alignment_json: str,
    heading: str | None,
    translation_model: str,
    live_sections: Sequence[_LiveSection],
) -> None:
    conn.execute(
        "UPDATE chapters SET draft_prose = ?, draft_alignment = ?, "
        "translated_heading = ?, translation_status = 'translated', "
        "proofread_status = 'pending', needs_regen = 0 WHERE chapter_num = ?",
        (prose_json, alignment_json, heading, chapter_num),
    )
    for section in live_sections:
        source_units = estimate_paragraphs_units(section.part)
        if source_units <= 0 or section.output_tokens is None or section.output_tokens <= 0:
            continue
        store.record_calibration_sample(
            conn,
            model_id=translation_model,
            role="draft",
            source_units=source_units,
            reported_output_tokens=section.output_tokens,
        )


@dataclass(frozen=True, slots=True)
class _PostMemoryResult:
    target_paragraphs: tuple[str, ...]
    alignment: AlignmentOut
    memory: MemoryOut
    advisory_reviews: tuple[AdvisoryReviewItem, ...]
    advisory_conflicts: tuple[AdvisoryConflictItem, ...]


def _prompt_evidence_keys(
    chapter_context: context.ChapterContext | None,
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    if chapter_context is None:
        return (), ()
    term_keys: list[str] = []
    for entry in chapter_context.glossary_entries:
        term_keys.append(entry.source)
        if entry.canonical_source is not None:
            term_keys.append(entry.canonical_source)
    dialogue_pairs = tuple(
        (entry.speaker, entry.addressee) for entry in chapter_context.earlier_dialogue
    )
    return tuple(term_keys), dialogue_pairs


@dataclass(frozen=True, slots=True)
class _PostMemoryRepairContext:
    paths: store.WorkspacePaths
    log_context: ChapterLogContext
    client: OmpClient
    cheap_model: str
    editor_model: str
    chapter_num: int
    target_lang: str
    source_paragraphs: Sequence[SourceParagraph]
    existing_terms: Sequence[tuple[str, str, str]]
    existing_aliases: Sequence[tuple[str, str]]
    alignment_input_budget: int
    memory_input_budget: int
    repair_input_budget: int
    on_memory_fallback: Callable[[OverflowFallbackResult[MemoryOut]], None]


def _memory_section_slices_after_repair(
    *,
    source_sections: Sequence[Sequence[SourceParagraph]],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
) -> tuple[SectionMemorySlice, ...]:
    if len(source_sections) < 2 or not target_paragraphs:
        return ()
    targets_by_source = {row.source_seq: row.target_seqs for row in alignment.alignments}
    slices: list[SectionMemorySlice] = []
    previous_end = 0
    for section in source_sections:
        if not section:
            return ()
        target_indices = [
            target_seq
            for paragraph in section
            for target_seq in targets_by_source.get(paragraph.seq, ())
        ]
        if not target_indices:
            return ()
        section_end = max(target_indices)
        if (
            section_end <= previous_end
            or section_end > len(target_paragraphs)
            or min(target_indices) > previous_end + 1
        ):
            return ()
        slices.append(
            SectionMemorySlice(
                tuple(section),
                tuple(target_paragraphs[previous_end:section_end]),
            )
        )
        previous_end = section_end
    if previous_end != len(target_paragraphs):
        return ()
    return tuple(slices)


def _run_post_memory_continuity_and_repair(
    ctx: _PostMemoryRepairContext,
    *,
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    memory: MemoryOut,
    source_sections: Sequence[Sequence[SourceParagraph]],
    prompt_term_keys: Sequence[str],
    prompt_dialogue_pairs: Sequence[tuple[str, str]],
    on_stage_change: Callable[[str], None],
) -> _PostMemoryResult:
    paths = ctx.paths
    log_context = ctx.log_context
    client = ctx.client
    cheap_model = ctx.cheap_model
    editor_model = ctx.editor_model
    chapter_num = ctx.chapter_num
    target_lang = ctx.target_lang
    source_paragraphs = ctx.source_paragraphs
    existing_terms = ctx.existing_terms
    existing_aliases = ctx.existing_aliases
    memory_input_budget = ctx.memory_input_budget
    alignment_input_budget = ctx.alignment_input_budget
    repair_input_budget = ctx.repair_input_budget
    on_memory_fallback = ctx.on_memory_fallback
    stage = "continuity"
    on_stage_change(stage)

    def set_stage(next_stage: str) -> None:
        nonlocal stage
        stage = next_stage
        on_stage_change(next_stage)

    try:
        with closing(store.open_readonly(paths.db_path)) as conn:
            evidence = continuity.load_eligible_evidence(
                conn,
                chapter_num=chapter_num,
                overrides_path=paths.overrides_path,
                prompt_term_keys=prompt_term_keys,
                prompt_dialogue_pairs=prompt_dialogue_pairs,
            )
        log_context.log(
            stage="continuity",
            outcome="started",
            message=(
                f"chapter {chapter_num}: running continuity and objective surface checks "
                f"before final commit"
            ),
        )
        checks = continuity.run_continuity_and_surface_checks(
            client=client,
            model_selector=cheap_model,
            chapter_num=chapter_num,
            target_lang=target_lang,
            source_paragraphs=source_paragraphs,
            target_paragraphs=target_paragraphs,
            alignment=alignment,
            memory=memory,
            evidence=evidence,
        )
        log_context.log(
            stage="continuity",
            outcome="checked",
            message=(
                f"chapter {chapter_num}: continuity checks completed "
                f"({len(checks.confirmed_defects)} confirmed defect(s), "
                f"{len(checks.raw_findings)} raw finding(s), "
                f"{len(checks.candidate_stem_links)} candidate stem link(s))"
            ),
            raw_finding_count=len(checks.raw_findings),
            focused_review_decision_count=len(checks.focused_review_decisions),
            confirmed_defect_count=len(checks.confirmed_defects),
            candidate_stem_link_count=len(checks.candidate_stem_links),
        )
        if checks.raw_findings:
            log_context.log(
                stage="focused_review",
                outcome="reviewed",
                message=(
                    f"chapter {chapter_num}: focused source review returned "
                    f"{len(checks.focused_review_decisions)} decision(s) for "
                    f"{len(checks.raw_findings)} finding(s)"
                ),
                finding_count=len(checks.raw_findings),
                decision_count=len(checks.focused_review_decisions),
            )
        else:
            log_context.log(
                stage="focused_review",
                outcome="skipped",
                reason="no_conflicting_findings",
                message=(
                    f"chapter {chapter_num}: focused source review skipped because no "
                    f"conflicting findings were detected"
                ),
            )
        current_targets = list(target_paragraphs)
        current_alignment = alignment
        current_memory = memory
        advisory_reviews: list[AdvisoryReviewItem] = []
        advisory_conflicts: list[AdvisoryConflictItem] = []
        if checks.confirmed_defects:
            set_stage("repair")
            log_context.log(
                stage="repair",
                outcome="started",
                message=(
                    f"chapter {chapter_num}: running alignment-gated targeted repair for "
                    f"{len(checks.confirmed_defects)} confirmed defect(s)"
                ),
                confirmed_defect_count=len(checks.confirmed_defects),
            )
            repair_outcome = repair.run_targeted_repair(
                client=client,
                editor_model=editor_model,
                cheap_model=cheap_model,
                chapter_num=chapter_num,
                target_lang=target_lang,
                source_paragraphs=source_paragraphs,
                target_paragraphs=target_paragraphs,
                alignment=alignment,
                confirmed_defects=checks.confirmed_defects,
                memory=memory,
                evidence=evidence,
                repair_input_budget=repair_input_budget,
                alignment_input_budget=alignment_input_budget,
            )
            current_targets = list(repair_outcome.target_paragraphs)
            current_alignment = repair_outcome.alignment
            advisory_reviews.extend(repair_outcome.advisory_reviews)
            advisory_conflicts.extend(repair_outcome.advisory_conflicts)
            log_context.log(
                stage="repair",
                outcome="completed",
                message=(
                    f"chapter {chapter_num}: targeted repair made "
                    f"{repair_outcome.repair_calls_made} call(s), accepted "
                    f"{repair_outcome.accepted_replacements} replacement(s), "
                    f"{len(repair_outcome.advisory_reviews)} advisory item(s)"
                ),
                repair_calls_made=repair_outcome.repair_calls_made,
                accepted_replacements=repair_outcome.accepted_replacements,
                advisory_review_count=len(repair_outcome.advisory_reviews),
                advisory_conflict_count=len(repair_outcome.advisory_conflicts),
                needs_memory_refresh=repair_outcome.needs_memory_refresh,
            )
            if repair_outcome.needs_memory_refresh:
                set_stage("memory")
                log_context.log(
                    stage="memory",
                    outcome="refresh_started",
                    message=(
                        f"chapter {chapter_num}: refreshing chapter memory after accepted "
                        f"repair replacement(s)"
                    ),
                    accepted_replacements=repair_outcome.accepted_replacements,
                )
                # Repairs can change the target paragraph count, so map the live
                # source sections onto the repaired alignment.
                section_slices = _memory_section_slices_after_repair(
                    source_sections=source_sections,
                    target_paragraphs=current_targets,
                    alignment=current_alignment,
                )
                current_memory = extract_chapter_memory(
                    client=client,
                    model_selector=cheap_model,
                    chapter_num=chapter_num,
                    target_lang=target_lang,
                    source_paragraphs=source_paragraphs,
                    target_paragraphs=current_targets,
                    existing_terms=existing_terms,
                    existing_aliases=existing_aliases,
                    section_slices=section_slices,
                    input_budget=memory_input_budget,
                    on_overflow_fallback=on_memory_fallback,
                )
                log_context.log(
                    stage="memory",
                    outcome="refreshed",
                    message=(
                        f"chapter {chapter_num}: refreshed chapter memory from "
                        f"{len(current_targets)} repaired target paragraph(s)"
                    ),
                    paragraph_count=len(current_targets),
                )
        else:
            log_context.log(
                stage="repair",
                outcome="skipped",
                reason="no_confirmed_defects",
                message=(
                    f"chapter {chapter_num}: targeted repair skipped because no defects "
                    f"were confirmed"
                ),
            )
        return _PostMemoryResult(
            target_paragraphs=tuple(current_targets),
            alignment=current_alignment,
            memory=current_memory,
            advisory_reviews=tuple(advisory_reviews),
            advisory_conflicts=tuple(advisory_conflicts),
        )
    except WorkerError as exc:
        error_stage = exc.stage or stage
        if error_stage in ("align", "alignment") and stage == "repair":
            error_stage = "repair"
        _halt_chapter(log_context, paths, stage=error_stage, exc=exc)
        raise RunnerHaltError(
            str(exc),
            stage=error_stage,
            log_path=exc.log_path,
        ) from exc


def _finalize_chapter_commit(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    source_texts: Sequence[str],
    target_texts: Sequence[str],
    prose_json: str,
    alignment_json: str,
    memory: MemoryOut,
    translated_heading: str | None = None,
    proofread_completed: bool = False,
    advisory_reviews: Sequence[AdvisoryReviewItem] = (),
    advisory_conflicts: Sequence[AdvisoryConflictItem] = (),
) -> tuple[CharRatioDiagnostic | None, int]:
    first_publication = conn.execute(
        "SELECT final_prose IS NULL FROM chapters WHERE chapter_num = ?",
        (chapter_num,),
    ).fetchone()[0]
    # Char-ratio diagnostics apply to final_prose commits only (never Tx 1 drafts).
    diagnostic = evaluate_char_ratio_diagnostic(
        conn,
        chapter_num=chapter_num,
        source_texts=source_texts,
        target_texts=target_texts,
    )
    if proofread_completed:
        conn.execute(
            "UPDATE chapters SET final_prose = ?, final_alignment = ?, translated_heading = ?, "
            "proofread_status = 'completed' WHERE chapter_num = ?",
            (prose_json, alignment_json, translated_heading, chapter_num),
        )
    else:
        conn.execute(
            "UPDATE chapters SET final_prose = ?, final_alignment = ? WHERE chapter_num = ?",
            (prose_json, alignment_json, chapter_num),
        )
    glossary.apply_chapter_memory_replacement(
        conn,
        chapter_num=chapter_num,
        memory=memory,
    )
    for review_item in advisory_reviews:
        conn.execute(
            "INSERT INTO review_queue (chapter_num, para_seq, issue_type, severity, "
            "source_stage, reason, status) "
            "VALUES (?, ?, ?, 'advisory', ?, ?, 'open')",
            (
                chapter_num,
                review_item.para_seq,
                review_item.issue_type,
                review_item.source_stage,
                review_item.reason,
            ),
        )
    existing_conflicts = {
        (str(source_term), str(expected_target), str(observed_target))
        for source_term, expected_target, observed_target in conn.execute(
            "SELECT source_term, expected_target, observed_target FROM glossary_conflicts "
            "WHERE chapter_num = ?",
            (chapter_num,),
        )
    }
    for conflict in advisory_conflicts:
        conflict_key = (
            conflict.source_term,
            conflict.expected_target,
            conflict.observed_target,
        )
        if conflict_key in existing_conflicts:
            continue
        existing_conflicts.add(conflict_key)
        conn.execute(
            "INSERT INTO glossary_conflicts (chapter_num, entity_id, source_term, "
            "expected_target, observed_target, reason, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'open')",
            (
                chapter_num,
                conflict.entity_id,
                conflict.source_term,
                conflict.expected_target,
                conflict.observed_target,
                conflict.reason,
            ),
        )
    if diagnostic is not None:
        conn.execute(
            "INSERT INTO review_queue (chapter_num, para_seq, issue_type, severity, "
            "source_stage, reason, status) "
            "VALUES (?, NULL, 'char_ratio_outlier', 'advisory', 'diagnostic', ?, 'open')",
            (chapter_num, diagnostic.reason),
        )
    conn.execute(
        "UPDATE book_meta SET content_version = content_version + 1, "
        "chapters_since_backup = chapters_since_backup + ?, "
        "last_error_stage = NULL, last_error_message = NULL, "
        "last_error_log_path = NULL WHERE id = 1",
        (int(first_publication),),
    )
    content_version = conn.execute("SELECT content_version FROM book_meta WHERE id = 1").fetchone()[
        0
    ]
    return diagnostic, content_version


def translate_chapter(
    paths: store.WorkspacePaths,
    *,
    chapter_num: int,
    client: OmpClient,
    translation_model: str,
    cheap_model: str,
    target_lang: str,
    no_review: bool,
    editor_model: str | None = None,
    editor_input_budget: int | None = None,
    sections: Sequence[Sequence[SourceParagraph]] | None = None,
    edit_sectioner: (
        Callable[[Sequence[SourceParagraph]], Sequence[Sequence[SourceParagraph]]] | None
    ) = None,
    output_budget: int | None = None,
    alignment_input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    memory_input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    repair_input_budget: int = REPAIR_MODEL_INPUT_BUDGET_TOKENS,
    on_stage: Callable[[str], None] | None = None,
    pause_check: Callable[[], None] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    publish: bool = True,
) -> ChapterRunResult:
    if output_budget is not None and output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if editor_input_budget is not None and editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    if memory_input_budget <= 0:
        raise ValueError("memory_input_budget must be greater than zero")
    if repair_input_budget <= 0:
        raise ValueError("repair_input_budget must be greater than zero")
    editor_model = editor_model or translation_model
    try:
        overlays = glossary.load_user_overlays(paths)
    except export.OverridesValidationError as exc:
        log_override_pause(paths, chapter_num=chapter_num, exc=exc)
        raise
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        row = conn.execute(
            "SELECT original_heading, translation_status, needs_regen, proofread_status, "
            "draft_prose, draft_alignment, translated_heading, origin FROM chapters "
            "WHERE chapter_num = ?",
            (chapter_num,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Chapter {chapter_num} does not exist")
        if row[7] == "seed":
            raise ValueError(
                f"Chapter {chapter_num} is seeded and exempt from translation or proofreading"
            )
        source = load_source_paragraphs(conn, chapter_num)
        meta_row = conn.execute(
            "SELECT active_range, output_budget, editor_input_budget FROM book_meta WHERE id = 1"
        ).fetchone()
        active_range = meta_row[0] if meta_row is not None else None
        if output_budget is None:
            stored_budget = meta_row[1] if meta_row is not None else None
            output_budget = (
                stored_budget if stored_budget is not None else DEFAULT_OUTPUT_BUDGET_TOKENS
            )
        if editor_input_budget is None:
            stored_editor_budget = meta_row[2] if meta_row is not None else None
            editor_input_budget = (
                stored_editor_budget
                if stored_editor_budget is not None
                else EDITOR_INPUT_BUDGET_TOKENS
            )
        samples = (
            store.load_calibration_samples(
                conn,
                model_id=translation_model,
                role="draft",
                limit=CALIBRATION_WINDOW_SAMPLES,
            )
            if sections is None
            else None
        )
        edit_samples = store.load_calibration_samples(
            conn,
            model_id=editor_model,
            role="edit",
            limit=CALIBRATION_WINDOW_SAMPLES,
        )
        chapter_context = context.build_chapter_context(
            conn,
            chapter_num=chapter_num,
            source_text="\n\n".join(paragraph.text for paragraph in source),
            overrides=overlays.overrides,
            style_text=overlays.style_text,
        )
        prompt_term_keys, prompt_dialogue_pairs = _prompt_evidence_keys(chapter_context)
        existing_terms, existing_aliases = load_memory_glossary_hints(conn, chapter_num=chapter_num)
    if output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    log_context = ChapterLogContext(paths, chapter_num, active_range, now_fn or default_now)
    stage = "draft"
    last_status_stage = ""

    def notify_status(next_status: str) -> None:
        nonlocal last_status_stage
        if on_stage is not None and next_status != last_status_stage:
            last_status_stage = next_status
            on_stage(next_status)

    def update_stage(next_stage: str) -> None:
        nonlocal stage
        stage = next_stage
        notify_status(next_stage)

    def log_alignment_fallback(fallback: OverflowFallbackResult[AlignmentOut]) -> None:
        log_context.log(
            stage="alignment",
            outcome="section_level_fallback",
            reason=fallback.fallback_reason or "unknown",
            message=(
                f"chapter {chapter_num}: alignment overflow fallback "
                f"(reason={fallback.fallback_reason}) to section-level alignment "
                f"across {fallback.section_count} sections"
            ),
            section_count=fallback.section_count,
            estimated_input_tokens=fallback.estimated_input_tokens,
        )

    def log_memory_fallback(fallback: OverflowFallbackResult[MemoryOut]) -> None:
        log_context.log(
            stage="memory",
            outcome="section_level_fallback",
            reason=fallback.fallback_reason or "unknown",
            message=(
                f"chapter {chapter_num}: memory overflow fallback "
                f"(reason={fallback.fallback_reason}) to section-level memory extraction "
                f"across {fallback.section_count} sections"
            ),
            section_count=fallback.section_count,
            estimated_input_tokens=fallback.estimated_input_tokens,
        )

    post_repair_context = _PostMemoryRepairContext(
        paths=paths,
        log_context=log_context,
        client=client,
        cheap_model=cheap_model,
        editor_model=editor_model,
        chapter_num=chapter_num,
        target_lang=target_lang,
        source_paragraphs=source,
        existing_terms=existing_terms,
        existing_aliases=existing_aliases,
        alignment_input_budget=alignment_input_budget,
        memory_input_budget=memory_input_budget,
        repair_input_budget=repair_input_budget,
        on_memory_fallback=log_memory_fallback,
    )

    skip_draft = (
        not no_review and row[1] == "translated" and not bool(row[2]) and row[4] is not None
    )
    heading: str | None = row[6]
    draft_paragraphs: list[str] = []
    draft_alignment: AlignmentOut | None = None
    diagnostic: CharRatioDiagnostic | None = None
    if skip_draft:
        draft_paragraphs = decode_prose_paragraphs(str(row[4]))
        if row[5]:
            draft_alignment = AlignmentOut.model_validate_json(str(row[5]))
        log_context.log(
            stage="draft",
            outcome="skipped",
            reason="stored_draft",
            message=(
                f"chapter {chapter_num}: skipping draft; using stored draft_prose "
                f"({len(draft_paragraphs)} paragraph(s))"
            ),
            paragraph_count=len(draft_paragraphs),
        )
    else:
        notify_status("draft")
        decision = None
        if sections is not None:
            parts = [list(part) for part in sections]
        else:
            decision = compute_section_cap(samples or [], output_budget)
            parts = plan_sections(source, decision.cap_units)
        if (
            not parts
            or any(not part for part in parts)
            or [p for part in parts for p in part] != source
        ):
            raise ValueError("Sections must partition the chapter source in order")
        if decision is None:
            log_context.log(
                stage="sectioning",
                outcome="planned",
                reason="explicit_sections",
                message=f"chapter {chapter_num}: using {len(parts)} explicit section(s)",
                section_count=len(parts),
            )
        else:
            cap_detail = (
                f"calibration cap adjusted "
                f"{DEFAULT_SECTION_TARGET_UNITS} -> {decision.cap_units} units"
                if decision.adjusted
                else f"calibration cap {decision.cap_units} units"
            )
            sample_detail = (
                "cold start"
                if decision.median_ratio is None
                else f"median ratio {decision.median_ratio:.2f}"
            )
            log_context.log(
                stage="sectioning",
                outcome="planned",
                reason=(
                    "calibration_adjusted"
                    if decision.adjusted
                    else (
                        "cold_start" if decision.median_ratio is None else "calibration_unchanged"
                    )
                ),
                message=(
                    f"chapter {chapter_num}: planned {len(parts)} section(s); {cap_detail} "
                    f"(samples={decision.sample_count}, {sample_detail})"
                ),
                section_count=len(parts),
                cap_units=decision.cap_units,
                default_cap_units=DEFAULT_SECTION_TARGET_UNITS,
                sample_count=decision.sample_count,
                median_ratio=decision.median_ratio,
                adjusted=decision.adjusted,
            )
        live_sections = [_LiveSection(part) for part in parts]
        heading = None
        stage = "draft"
        assembled: list[str] = []
        extracted_memory: MemoryOut | None = None
        try:
            while True:
                assembled = []
                index = 0
                while index < len(live_sections):
                    section = live_sections[index]
                    if section.draft is None:
                        stage = "draft"
                        notify_status("draft")
                        try:
                            drafted = _draft_section_with_retries(
                                log_context=log_context,
                                client=client,
                                translation_model=translation_model,
                                target_lang=target_lang,
                                section=section,
                                original_heading=row[0] if index == 0 else None,
                                is_first_section=index == 0,
                                preceding_draft_paragraphs=assembled[-DRAFT_PRECEDING_PARAGRAPHS:],
                                chapter_context=chapter_context,
                            )
                        except WorkerTruncationError:
                            if len(section.part) <= 1:
                                raise
                            left, right = split_section_in_half(section.part)
                            log_context.log(
                                stage="draft",
                                outcome="halved",
                                reason="length",
                                attempt=section.attempts,
                                message=(
                                    f"chapter {chapter_num}: length truncation on section "
                                    f"{index + 1}; halving {len(section.part)} paragraphs at "
                                    f"paragraph boundary {len(left)}"
                                ),
                                section_index=index + 1,
                                paragraph_count=len(section.part),
                                left_paragraphs=len(left),
                                right_paragraphs=len(right),
                            )
                            live_sections[index : index + 1] = [
                                _LiveSection(left),
                                _LiveSection(right),
                            ]
                            continue
                        section.draft = drafted.paragraphs
                        section.output_tokens = drafted.output_tokens
                        if index == 0:
                            heading = drafted.translated_heading
                    assembled.extend(section.draft)
                    index += 1
                stage = "alignment"
                notify_status("draft_alignment")
                log_context.log(
                    stage="alignment",
                    outcome="started",
                    message=(
                        f"chapter {chapter_num}: aligning {len(assembled)} paragraph(s) "
                        f"across {len(live_sections)} section(s)"
                    ),
                    section_count=len(live_sections),
                    paragraph_count=len(assembled),
                )
                try:
                    alignment = align_chapter(
                        client=client,
                        model_selector=cheap_model,
                        source_paragraphs=source,
                        target_paragraphs=assembled,
                        section_slices=[
                            SectionAlignmentSlice(
                                tuple(section.part),
                                tuple(section.draft or ()),
                            )
                            for section in live_sections
                        ],
                        input_budget=alignment_input_budget,
                        on_overflow_fallback=log_alignment_fallback,
                    )
                except AlignmentInvariantError as exc:
                    if not _retry_alignment_failure(
                        live_sections,
                        exc,
                        log_context=log_context,
                        proofread=False,
                    ):
                        raise
                else:
                    break
            if no_review:
                stage = "memory"
                notify_status("memory")
                log_context.log(
                    stage="memory",
                    outcome="started",
                    message=(
                        f"chapter {chapter_num}: extracting chapter memory from "
                        f"{len(source)} source paragraph(s) and "
                        f"{len(assembled)} target paragraph(s)"
                    ),
                    section_count=len(live_sections),
                    paragraph_count=len(assembled),
                )
                extracted_memory = extract_chapter_memory(
                    client=client,
                    model_selector=cheap_model,
                    chapter_num=chapter_num,
                    target_lang=target_lang,
                    source_paragraphs=source,
                    target_paragraphs=assembled,
                    existing_terms=existing_terms,
                    existing_aliases=existing_aliases,
                    section_slices=[
                        SectionMemorySlice(tuple(section.part), tuple(section.draft or ()))
                        for section in live_sections
                    ],
                    input_budget=memory_input_budget,
                    on_overflow_fallback=log_memory_fallback,
                )
        except (WorkerError, AlignmentInvariantError, DraftFormatError) as exc:
            _halt_chapter(
                log_context,
                paths,
                stage=stage,
                exc=exc,
                attempts=_structural_attempts((s.attempts for s in live_sections), exc),
            )
            raise RunnerHaltError(
                str(exc),
                stage=stage,
                log_path=exc.log_path if isinstance(exc, WorkerError) else None,
            ) from exc
        prose_json = json.dumps(assembled, ensure_ascii=False)
        alignment_json = alignment.model_dump_json()
        if no_review:
            assert extracted_memory is not None
            post_repair = _run_post_memory_continuity_and_repair(
                post_repair_context,
                target_paragraphs=assembled,
                alignment=alignment,
                memory=extracted_memory,
                source_sections=[section.part for section in live_sections],
                prompt_term_keys=prompt_term_keys,
                prompt_dialogue_pairs=prompt_dialogue_pairs,
                on_stage_change=update_stage,
            )
            final_paragraphs = list(post_repair.target_paragraphs)
            final_prose_json = json.dumps(final_paragraphs, ensure_ascii=False)
            final_alignment_json = post_repair.alignment.model_dump_json()
            notify_status("tx2_commit")
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                _write_draft_checkpoint(
                    conn,
                    chapter_num=chapter_num,
                    prose_json=prose_json,
                    alignment_json=alignment_json,
                    heading=heading,
                    translation_model=translation_model,
                    live_sections=live_sections,
                )
                diagnostic, content_version = _finalize_chapter_commit(
                    conn,
                    chapter_num=chapter_num,
                    source_texts=[paragraph.text for paragraph in source],
                    target_texts=final_paragraphs,
                    prose_json=final_prose_json,
                    alignment_json=final_alignment_json,
                    memory=post_repair.memory,
                    advisory_reviews=post_repair.advisory_reviews,
                    advisory_conflicts=post_repair.advisory_conflicts,
                )
            log_context.log(
                stage="commit",
                outcome="committed",
                message=(
                    f"chapter {chapter_num}: committed draft ({len(final_paragraphs)} "
                    f"paragraph(s), content_version={content_version})"
                ),
                section_count=len(live_sections),
                paragraph_count=len(final_paragraphs),
                content_version=content_version,
            )
            published = False
            if publish:
                notify_status("publish")
                published = publish_chapter(
                    paths,
                    log_context=log_context,
                    target_lang=target_lang,
                    content_version=content_version,
                )
            return ChapterRunResult(
                chapter_num, heading, len(final_paragraphs), published, diagnostic
            )
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
            _write_draft_checkpoint(
                conn,
                chapter_num=chapter_num,
                prose_json=prose_json,
                alignment_json=alignment_json,
                heading=heading,
                translation_model=translation_model,
                live_sections=live_sections,
            )
            conn.execute(
                "UPDATE book_meta SET last_error_stage = NULL, last_error_message = NULL, "
                "last_error_log_path = NULL WHERE id = 1"
            )
            content_version = conn.execute(
                "SELECT content_version FROM book_meta WHERE id = 1"
            ).fetchone()[0]
        log_context.log(
            stage="commit",
            outcome="committed",
            message=(
                f"chapter {chapter_num}: committed draft Tx 1 ({len(assembled)} paragraph(s), "
                f"content_version={content_version})"
            ),
            section_count=len(live_sections),
            paragraph_count=len(assembled),
            content_version=content_version,
        )
        notify_status("tx1_commit")
        if pause_check is not None:
            pause_check()
        draft_paragraphs = list(assembled)
        draft_alignment = alignment

    notify_status("proofread")
    if skip_draft and pause_check is not None:
        pause_check()
    edit_decision = None
    if edit_sectioner is not None:
        edit_parts = [list(part) for part in edit_sectioner(source)]
    else:
        edit_decision = compute_section_cap(edit_samples, output_budget)
        edit_parts = [
            list(section)
            for section in plan_edit_sections(
                source,
                target_units=edit_decision.cap_units,
                draft_alignment=draft_alignment,
            )
        ]
    if (
        not edit_parts
        or any(not part for part in edit_parts)
        or [p for part in edit_parts for p in part] != source
    ):
        raise ValueError("Edit sections must partition the chapter source in order")
    if edit_decision is None:
        log_context.log(
            stage="proofread_sectioning",
            outcome="planned",
            reason="explicit_sections",
            message=f"chapter {chapter_num}: using {len(edit_parts)} explicit edit section(s)",
            section_count=len(edit_parts),
        )
    else:
        edit_cap_detail = (
            f"calibration cap adjusted "
            f"{DEFAULT_SECTION_TARGET_UNITS} -> {edit_decision.cap_units} units"
            if edit_decision.adjusted
            else f"calibration cap {edit_decision.cap_units} units"
        )
        edit_sample_detail = (
            "cold start"
            if edit_decision.median_ratio is None
            else f"median ratio {edit_decision.median_ratio:.2f}"
        )
        log_context.log(
            stage="proofread_sectioning",
            outcome="planned",
            reason=(
                "calibration_adjusted"
                if edit_decision.adjusted
                else (
                    "cold_start" if edit_decision.median_ratio is None else "calibration_unchanged"
                )
            ),
            message=(
                f"chapter {chapter_num}: planned {len(edit_parts)} edit section(s); "
                f"{edit_cap_detail} (samples={edit_decision.sample_count}, "
                f"{edit_sample_detail})"
            ),
            section_count=len(edit_parts),
            cap_units=edit_decision.cap_units,
            default_cap_units=DEFAULT_SECTION_TARGET_UNITS,
            sample_count=edit_decision.sample_count,
            median_ratio=edit_decision.median_ratio,
            adjusted=edit_decision.adjusted,
        )

    edit_sections = [_EditSection(part) for part in edit_parts]
    revised_heading = heading
    stage = "proofread"
    assembled_revised: list[str] = []
    revised_alignment: AlignmentOut | None = None
    extracted_memory = None
    try:
        while True:
            assembled_revised = []
            index = 0
            while index < len(edit_sections):
                edit_section = edit_sections[index]
                if edit_section.prose is None:
                    stage = "proofread"
                    notify_status("proofread")
                    edit_section.attempts += 1
                    try:
                        proofread = proofread_section(
                            client=client,
                            editor_model=editor_model,
                            request=ProofreadRequest(
                                source_paragraphs=source,
                                draft_paragraphs=draft_paragraphs,
                                target_source_seqs=[
                                    paragraph.seq for paragraph in edit_section.part
                                ],
                                target_lang=target_lang,
                                section_index=index + 1,
                                original_heading=row[0] if index == 0 else None,
                                draft_heading=heading if index == 0 else None,
                                draft_alignment=draft_alignment,
                                chapter_context=chapter_context,
                                editor_input_budget=editor_input_budget,
                            ),
                        )
                    except WorkerTruncationError as trunc_exc:
                        try:
                            left, right = split_edit_section_in_half(
                                edit_section.part, draft_alignment=draft_alignment
                            )
                        except ValueError as exc:
                            raise WorkerTruncationError(
                                str(exc),
                                log_path=trunc_exc.log_path,
                                stage=trunc_exc.stage,
                                attempts=trunc_exc.attempts,
                            ) from exc
                        log_context.log(
                            stage="proofread",
                            outcome="halved",
                            reason="length",
                            attempt=edit_section.attempts,
                            message=(
                                f"chapter {chapter_num}: length truncation on edit section "
                                f"{index + 1}; halving {len(edit_section.part)} paragraphs at "
                                f"paragraph boundary {len(left)}"
                            ),
                            section_index=index + 1,
                            paragraph_count=len(edit_section.part),
                            left_paragraphs=len(left),
                            right_paragraphs=len(right),
                        )
                        edit_sections[index : index + 1] = [
                            _EditSection(left),
                            _EditSection(right),
                        ]
                        continue
                    except ProofreadFormatError as exc:
                        if edit_section.attempts >= MAX_STRUCTURAL_ATTEMPTS:
                            raise
                        log_context.log(
                            stage="proofread",
                            outcome="retry",
                            reason=str(exc),
                            attempt=edit_section.attempts,
                            message=(
                                f"chapter {chapter_num}: proofread format failure on edit "
                                f"section {index + 1} attempt {edit_section.attempts}; "
                                "retrying section"
                            ),
                            section_index=index + 1,
                        )
                        continue
                    edit_section.prose = list(proofread.paragraphs)
                    edit_section.output_tokens = proofread.reported_output_tokens
                    if proofread.used_windowed_fallback:
                        advisory_message = (
                            proofread.advisory_notice
                            if proofread.advisory_notice is not None
                            else "editor input overflow; using windowed context"
                        )
                        logger.warning("chapter %s: %s", chapter_num, advisory_message)
                        log_context.log(
                            stage="proofread",
                            outcome="advisory",
                            reason="editor_input_budget",
                            attempt=edit_section.attempts,
                            message=f"chapter {chapter_num}: {advisory_message}",
                            section_index=index + 1,
                            advisory_notice=proofread.advisory_notice,
                            used_windowed_fallback=True,
                        )
                    if index == 0 and proofread.heading is not None:
                        revised_heading = proofread.heading
                assembled_revised.extend(edit_section.prose)
                index += 1
            stage = "alignment"
            notify_status("revision_alignment")
            log_context.log(
                stage="alignment",
                outcome="started",
                message=(
                    f"chapter {chapter_num}: aligning proofread revision "
                    f"({len(assembled_revised)} paragraph(s) across "
                    f"{len(edit_sections)} edit section(s))"
                ),
                section_count=len(edit_sections),
                paragraph_count=len(assembled_revised),
            )
            try:
                revised_alignment = align_chapter(
                    client=client,
                    model_selector=cheap_model,
                    source_paragraphs=source,
                    target_paragraphs=assembled_revised,
                    section_slices=[
                        SectionAlignmentSlice(
                            tuple(edit_section.part),
                            tuple(edit_section.prose or ()),
                        )
                        for edit_section in edit_sections
                    ],
                    input_budget=alignment_input_budget,
                    on_overflow_fallback=log_alignment_fallback,
                )
            except AlignmentInvariantError as exc:
                if not _retry_alignment_failure(
                    edit_sections,
                    exc,
                    log_context=log_context,
                    proofread=True,
                ):
                    raise
            else:
                break
        stage = "memory"
        notify_status("memory")
        log_context.log(
            stage="memory",
            outcome="started",
            message=(
                f"chapter {chapter_num}: extracting chapter memory from "
                f"{len(source)} source paragraph(s) and "
                f"{len(assembled_revised)} target paragraph(s)"
            ),
            section_count=len(edit_sections),
            paragraph_count=len(assembled_revised),
        )
        extracted_memory = extract_chapter_memory(
            client=client,
            model_selector=cheap_model,
            chapter_num=chapter_num,
            target_lang=target_lang,
            source_paragraphs=source,
            target_paragraphs=assembled_revised,
            existing_terms=existing_terms,
            existing_aliases=existing_aliases,
            section_slices=[
                SectionMemorySlice(tuple(edit_section.part), tuple(edit_section.prose or ()))
                for edit_section in edit_sections
            ],
            input_budget=memory_input_budget,
            on_overflow_fallback=log_memory_fallback,
        )
    except (WorkerError, AlignmentInvariantError, ProofreadFormatError) as exc:
        _halt_chapter(
            log_context,
            paths,
            stage=stage,
            exc=exc,
            attempts=_structural_attempts((s.attempts for s in edit_sections), exc),
        )
        raise RunnerHaltError(
            str(exc),
            stage=stage,
            log_path=exc.log_path if isinstance(exc, WorkerError) else None,
        ) from exc
    assert revised_alignment is not None
    assert extracted_memory is not None
    post_repair = _run_post_memory_continuity_and_repair(
        post_repair_context,
        target_paragraphs=assembled_revised,
        alignment=revised_alignment,
        memory=extracted_memory,
        source_sections=[edit_section.part for edit_section in edit_sections],
        prompt_term_keys=prompt_term_keys,
        prompt_dialogue_pairs=prompt_dialogue_pairs,
        on_stage_change=update_stage,
    )
    final_paragraphs = list(post_repair.target_paragraphs)
    revised_prose_json = json.dumps(final_paragraphs, ensure_ascii=False)
    revised_alignment_json = post_repair.alignment.model_dump_json()
    notify_status("tx2_commit")
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        diagnostic, content_version = _finalize_chapter_commit(
            conn,
            chapter_num=chapter_num,
            source_texts=[paragraph.text for paragraph in source],
            target_texts=final_paragraphs,
            prose_json=revised_prose_json,
            alignment_json=revised_alignment_json,
            memory=post_repair.memory,
            translated_heading=revised_heading,
            proofread_completed=True,
            advisory_reviews=post_repair.advisory_reviews,
            advisory_conflicts=post_repair.advisory_conflicts,
        )
        for edit_section in edit_sections:
            source_units = estimate_paragraphs_units(edit_section.part)
            if (
                source_units <= 0
                or edit_section.output_tokens is None
                or edit_section.output_tokens <= 0
            ):
                continue
            store.record_calibration_sample(
                conn,
                model_id=editor_model,
                role="edit",
                source_units=source_units,
                reported_output_tokens=edit_section.output_tokens,
            )
    log_context.log(
        stage="commit",
        outcome="committed",
        message=(
            f"chapter {chapter_num}: committed proofread revision "
            f"({len(final_paragraphs)} paragraph(s), content_version={content_version})"
        ),
        section_count=len(edit_sections),
        paragraph_count=len(final_paragraphs),
        content_version=content_version,
    )
    published = False
    if publish:
        notify_status("publish")
        published = publish_chapter(
            paths,
            log_context=log_context,
            target_lang=target_lang,
            content_version=content_version,
        )
    return ChapterRunResult(
        chapter_num, revised_heading, len(final_paragraphs), published, diagnostic
    )


def run_sample_chapters_in_db(
    paths: store.WorkspacePaths,
    sample_db_path: Path,
    chapter_nums: Sequence[int],
    *,
    worker_runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
    client: OmpClient | None = None,
    now_fn: Callable[[], datetime] | None = None,
    run_lifecycle: _RunLifecycle | None = None,
) -> None:
    sample_db_path = Path(sample_db_path)
    if not sample_db_path.is_file():
        raise FileNotFoundError(f"Sample database not found: {sample_db_path}")
    with closing(store.open_readonly(sample_db_path)) as conn, store.read_transaction(conn):
        meta = conn.execute(
            "SELECT translation_model, editor_model, cheap_model, target_lang, "
            "no_review, output_budget, editor_input_budget, active_range "
            "FROM book_meta WHERE id = 1"
        ).fetchone()
    if meta is None:
        raise ValueError("Book metadata row is missing; sample database is not prepared")
    translation_model = meta[0]
    if not translation_model:
        raise ValueError("Sample translation requires a translation model in book_meta")
    editor_model = meta[1] or translation_model
    cheap_model = meta[2] or editor_model
    target_lang = meta[3] or "ru"
    no_review = bool(meta[4])
    output_budget = (
        int(meta[5]) if meta[5] is not None else DEFAULT_OUTPUT_BUDGET_TOKENS
    )
    editor_input_budget = (
        int(meta[6]) if meta[6] is not None else EDITOR_INPUT_BUDGET_TOKENS
    )
    active_range = str(meta[7]) if meta[7] is not None else None
    execution_paths = paths.with_db_path(sample_db_path)
    effective_now = now_fn or default_now
    started_at = effective_now().isoformat()

    def heartbeat(stage: str, chapter_num: int | None) -> None:
        if run_lifecycle is not None:
            run_lifecycle.chapter_num = chapter_num
            run_lifecycle._write_status(stage)
            return
        lifecycle.write_runner_status(
            paths.status_path,
            lifecycle.RunnerStatus(
                pid=os.getpid(),
                service_name=lifecycle.service_name_for_book(paths.book_path),
                chapter_num=chapter_num,
                stage=stage,
                started_at=started_at,
                updated_at=effective_now().isoformat(),
            ),
        )

    def chapter_stage_callback(chapter_num: int) -> Callable[[str], None]:
        def on_stage(stage: str) -> None:
            heartbeat(stage, chapter_num)

        return on_stage

    heartbeat("sample", chapter_nums[0] if chapter_nums else None)
    omp_kwargs: dict[str, Any] = {}
    if worker_runner is not None:
        omp_kwargs["subprocess_runner"] = worker_runner
    owned_client = (
        nullcontext(client)
        if client is not None
        else OmpClient(
            logs_dir=paths.logs_dir,
            omp_exe=shutil.which("omp") or "omp",
            **omp_kwargs,
        )
    )
    with owned_client as active_client:
        active_lifecycle_client: OmpClient = (
            cast(OmpClient, _LifecycleClient(active_client, run_lifecycle))
            if run_lifecycle is not None
            else active_client
        )
        for chapter_num in chapter_nums:
            if run_lifecycle is not None:
                run_lifecycle.chapter_num = chapter_num
                run_lifecycle.check_pause()
            log_context = ChapterLogContext(paths, chapter_num, active_range, effective_now)
            log_context.log(
                stage="sample",
                outcome="started",
                message=(
                    f"sample chapter {chapter_num}: translating inside {sample_db_path}"
                ),
                sample_db_path=str(sample_db_path),
            )
            heartbeat("sample", chapter_num)
            translate_chapter(
                execution_paths,
                chapter_num=chapter_num,
                client=active_lifecycle_client,
                translation_model=str(translation_model),
                editor_model=str(editor_model),
                cheap_model=str(cheap_model),
                target_lang=str(target_lang),
                no_review=no_review,
                output_budget=output_budget,
                editor_input_budget=editor_input_budget,
                on_stage=(
                    run_lifecycle.on_stage
                    if run_lifecycle is not None
                    else chapter_stage_callback(chapter_num)
                ),
                pause_check=run_lifecycle.check_pause if run_lifecycle is not None else None,
                now_fn=effective_now,
                publish=False,
            )
            log_context.log(
                stage="sample",
                outcome="completed",
                message=(
                    f"sample chapter {chapter_num}: completed inside {sample_db_path}"
                ),
                sample_db_path=str(sample_db_path),
            )
    heartbeat("sample_completed", None)


def _catch_up_publication(
    paths: store.WorkspacePaths,
    run_lifecycle: _RunLifecycle,
    *,
    target_lang: str,
) -> bool:
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        row = conn.execute(
            "SELECT content_version, published_version, overrides_sha256 "
            "FROM book_meta WHERE id = 1"
        ).fetchone()
    if row is None:
        return False
    content_version, published_version, overrides_sha256 = row
    disk_overrides_sha256 = store.compute_overrides_sha256(paths.overrides_path)
    txt_stale = content_version > 0 and published_version < content_version
    has_prior_export = published_version > 0 or overrides_sha256 is not None
    glossary_stale = has_prior_export and overrides_sha256 != disk_overrides_sha256
    if not txt_stale and not glossary_stale:
        return False
    run_lifecycle.transition("publish")
    log_context = ChapterLogContext(
        paths,
        run_lifecycle.chapter_num,
        run_lifecycle.active_range,
        run_lifecycle.now_fn,
    )
    return publish_chapter(
        paths,
        log_context=log_context,
        target_lang=target_lang,
        content_version=content_version,
    )


def _persist_run_settings(
    paths: store.WorkspacePaths,
    *,
    translation_model: str,
    editor_model: str,
    cheap_model: str,
    target_lang: str,
    no_review: bool,
    input_budget: int,
    output_budget: int,
    editor_input_budget: int,
    active_range: str | None,
    run_state: str | None = None,
    clear_quota_reset: bool = False,
) -> None:
    assignments = [
        "translation_model = ?",
        "editor_model = ?",
        "cheap_model = ?",
        "target_lang = ?",
        "no_review = ?",
        "active_range = ?",
    ]
    params: list[object] = [
        translation_model,
        editor_model,
        cheap_model,
        target_lang,
        int(no_review),
        active_range,
    ]
    if run_state is not None:
        assignments.append("run_state = ?")
        params.append(run_state)
    if clear_quota_reset:
        assignments.append("quota_reset_at = NULL")
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            f"UPDATE book_meta SET {', '.join(assignments)} WHERE id = 1",
            params,
        )
        store.update_book_budgets(
            conn,
            input_budget=input_budget,
            editor_input_budget=editor_input_budget,
            output_budget=output_budget,
        )


def _run_locked(
    paths: store.WorkspacePaths,
    *,
    translation_model: str | None,
    editor_model: str | None,
    cheap_model: str | None,
    target_lang: str | None,
    no_review: bool | None,
    client: OmpClient | None,
    sectioner: Callable[[Sequence[SourceParagraph]], Sequence[Sequence[SourceParagraph]]] | None,
    edit_sectioner: (
        Callable[[Sequence[SourceParagraph]], Sequence[Sequence[SourceParagraph]]] | None
    ),
    input_budget: int | None,
    output_budget: int | None,
    editor_input_budget: int | None,
    repair_input_budget: int,
    now_fn: Callable[[], datetime],
    sleep_fn: Callable[[float], None],
    pause_poll_interval: float,
    chapters_range: tuple[int, int] | None = None,
    backup_interval: int = BACKUP_INTERVAL_CHAPTERS,
    verify_backup_fn: Callable[[sqlite3.Connection], None] | None = None,
    regenerate: bool = False,
    auto: bool = False,
) -> RunSummary:
    lifecycle_obj: _RunLifecycle | None = None
    results: list[ChapterRunResult] = []
    published_catchup = False
    abrupt_status: lifecycle.RunnerStatus | None = None
    final_active_range: str | None = None
    warnings_list: list[str] = []
    try:
        try:
            glossary.load_user_overlays(paths)
        except export.OverridesValidationError as exc:
            log_override_pause(paths, chapter_num=None, exc=exc)
            raise
        if not paths.db_path.is_file():
            if not translation_model:
                raise ValueError("New books require --translation-model")
            lifecycle_obj = _RunLifecycle(
                paths,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                pause_poll_interval=pause_poll_interval,
                active_range=None,
            )
            lifecycle_obj._write_status("preparing")
            prepare_book(
                paths.book_path,
                translation_model=translation_model,
                editor_model=editor_model,
                cheap_model=cheap_model,
                target_lang=target_lang or "ru",
                no_review=bool(no_review),
                auto=auto,
                input_budget=(
                    input_budget if input_budget is not None else DEFAULT_INPUT_BUDGET_TOKENS
                ),
                output_budget=(
                    output_budget if output_budget is not None else DEFAULT_OUTPUT_BUDGET_TOKENS
                ),
                editor_input_budget=(
                    editor_input_budget
                    if editor_input_budget is not None
                    else EDITOR_INPUT_BUDGET_TOKENS
                ),
            )
        store.recover_hot_journal(paths.db_path)
        with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
            meta = conn.execute(
                "SELECT translation_model, cheap_model, target_lang, no_review, "
                "input_budget, output_budget, editor_model, editor_input_budget, "
                "active_range, run_state, quota_reset_at, content_version, "
                "published_version, overrides_sha256, sample_status "
                "FROM book_meta WHERE id = 1"
            ).fetchone()
            if meta is None:
                raise ValueError("Book metadata row is missing; book is not prepared")
            translation_model = translation_model or meta[0]
            editor_model = editor_model or meta[6] or translation_model
            cheap_model = cheap_model or meta[1] or editor_model
            target_lang = target_lang if target_lang is not None else (meta[2] or "ru")
            no_review = bool(meta[3]) if no_review is None else no_review
            input_budget = (
                input_budget
                if input_budget is not None
                else (meta[4] if meta[4] is not None else DEFAULT_INPUT_BUDGET_TOKENS)
            )
            output_budget = (
                output_budget
                if output_budget is not None
                else (meta[5] if meta[5] is not None else DEFAULT_OUTPUT_BUDGET_TOKENS)
            )
            editor_input_budget = (
                editor_input_budget
                if editor_input_budget is not None
                else (meta[7] if meta[7] is not None else EDITOR_INPUT_BUDGET_TOKENS)
            )
            saved_active_range = str(meta[8]) if meta[8] is not None else None
            prior_run_state = str(meta[9] or "idle")
            prior_quota_reset = meta[10]
            sample_status = str(meta[14] or "none")
            max_row = conn.execute("SELECT COALESCE(MAX(chapter_num), 0) FROM chapters").fetchone()
            max_chapter = int(max_row[0]) if max_row is not None else 0
            if chapters_range is not None:
                range_start, range_end = chapters_range
                if max_chapter < 1:
                    raise ValueError("Book has no chapters to translate")
                if range_end > max_chapter:
                    raise ValueError(
                        f"Chapter range {format_chapter_range(range_start, range_end)} "
                        f"exceeds book chapter count {max_chapter}"
                    )
            if no_review:
                unfinished = [
                    row[0]
                    for row in conn.execute(
                        "SELECT chapter_num FROM chapters WHERE origin != 'seed' "
                        "AND (translation_status = 'pending' OR needs_regen = 1) "
                        "ORDER BY chapter_num"
                    )
                ]
            else:
                unfinished = [
                    row[0]
                    for row in conn.execute(
                        "SELECT chapter_num FROM chapters WHERE origin != 'seed' "
                        "AND (translation_status = 'pending' OR needs_regen = 1 "
                        "OR (translation_status = 'translated' AND needs_regen = 0 "
                        "AND proofread_status = 'pending')) ORDER BY chapter_num"
                    )
                ]
            effective_range_start: int | None = None
            sample_range: tuple[int, int] | None = None
            if chapters_range is not None:
                range_start, range_end = chapters_range
                final_active_range = format_chapter_range(range_start, range_end)
                sample_range = chapters_range
                pending = [
                    chapter_num
                    for chapter_num in unfinished
                    if range_start <= chapter_num <= range_end
                ]
                effective_range_start = range_start
            elif saved_active_range is not None:
                try:
                    saved_start, saved_end = parse_chapter_range(saved_active_range)
                except ValueError:
                    saved_start = saved_end = 0
                if saved_start > 0 and saved_end > 0:
                    inside = [
                        chapter_num
                        for chapter_num in unfinished
                        if saved_start <= chapter_num <= saved_end
                    ]
                    if inside:
                        pending = inside
                        final_active_range = saved_active_range
                        effective_range_start = saved_start
                        sample_range = (saved_start, saved_end)
                    else:
                        pending = unfinished
                        final_active_range = None
                else:
                    pending = unfinished
                    final_active_range = None
            else:
                pending = unfinished
                final_active_range = None
            if effective_range_start is not None and effective_range_start > 1:
                prior_memory = conn.execute(
                    "SELECT COUNT(*) FROM chapters WHERE chapter_num < ? "
                    "AND (origin = 'seed' OR translation_status IN ('translated', 'seeded'))",
                    (effective_range_start,),
                ).fetchone()[0]
                if prior_memory == 0:
                    warnings_list.append(
                        f"Starting at chapter {effective_range_start} without prior committed "
                        "or seeded chapters; earlier story memory may be missing"
                    )
        if not translation_model:
            raise ValueError("Translation requires --translation-model")
        prior_status = (
            None if lifecycle_obj is not None else lifecycle.read_runner_status(paths.status_path)
        )
        if lifecycle_obj is None:
            lifecycle_obj = _RunLifecycle(
                paths,
                now_fn=now_fn,
                sleep_fn=sleep_fn,
                pause_poll_interval=pause_poll_interval,
                active_range=final_active_range,
            )
        else:
            lifecycle_obj.active_range = final_active_range
        lifecycle_obj.chapter_num = pending[0] if pending else None
        for warning_text in warnings_list:
            lifecycle_obj.log(
                stage="startup",
                outcome="advisory",
                reason=warning_text,
                message=warning_text,
            )

        def awaiting_sample_summary(presentation: sample.SamplePresentation) -> RunSummary:
            return RunSummary(
                paths.book_path,
                0,
                False,
                None,
                None,
                0,
                run_state="idle",
                active_range=final_active_range,
                warnings=tuple(warnings_list),
                awaiting_sample_approval=True,
                sample_presentation=presentation,
            )

        if auto:
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                conn.execute(
                    "UPDATE book_meta SET sample_status = 'approved', "
                    "sample_export_complete = 0, auto_approve = 1 WHERE id = 1"
                )
            removed_sample_files = sample.cleanup_sample_dbs(paths)
            lifecycle_obj.log(
                stage="sample",
                outcome="auto_bypass",
                reason="--auto supplied",
                message="--auto bypassed Sample approval and removed sample databases",
                removed_count=len(removed_sample_files),
            )
        elif sample_status != "approved":
            sample.cleanup_sample_build_db(paths)
            _persist_run_settings(
                paths,
                translation_model=translation_model,
                editor_model=editor_model,
                cheap_model=cheap_model,
                target_lang=target_lang,
                no_review=no_review,
                input_budget=input_budget,
                output_budget=output_budget,
                editor_input_budget=editor_input_budget,
                active_range=final_active_range,
            )
            if sample_status == "pending":
                with closing(store.open_writer(paths.db_path)) as conn:
                    sample_presentation = sample.ensure_sample_export(paths, conn)
                    with store.write_transaction(conn):
                        conn.execute(
                            "UPDATE book_meta SET run_state = 'idle', "
                            "quota_reset_at = NULL WHERE id = 1"
                        )
                lifecycle_obj.log(
                    stage="sample",
                    outcome="awaiting_approval",
                    message=(
                        "sample chapters "
                        f"{', '.join(str(num) for num in sample_presentation.sample_chapters)} "
                        "pending Sample approval; presented existing sample preview"
                    ),
                    chapter_num=None,
                )
                lifecycle_obj._write_status("idle")
                return awaiting_sample_summary(sample_presentation)
            requested_chapters = (
                None
                if sample_range is None
                else list(range(sample_range[0], sample_range[1] + 1))
            )
            with (
                closing(store.open_readonly(paths.db_path)) as conn,
                store.read_transaction(conn),
            ):
                selected_sample_chapters = sample.select_sample_chapters(
                    conn, chapter_nums=requested_chapters
                )
            if selected_sample_chapters:

                def run_sample_worker(
                    workspace_paths: store.WorkspacePaths, selected: list[int]
                ) -> None:
                    run_sample_chapters_in_db(
                        workspace_paths,
                        workspace_paths.sample_build_db,
                        selected,
                        client=client,
                        now_fn=now_fn,
                        run_lifecycle=lifecycle_obj,
                    )

                try:
                    with closing(store.open_writer(paths.db_path)) as conn:
                        sample_presentation = sample.generate_sample_locked(
                            paths,
                            conn,
                            chapter_nums=selected_sample_chapters,
                            run_sample_chapters_fn=run_sample_worker,
                        )
                        with store.write_transaction(conn):
                            conn.execute(
                                "UPDATE book_meta SET run_state = 'idle', "
                                "quota_reset_at = NULL WHERE id = 1"
                            )
                except _PauseRequested:
                    sample.cleanup_sample_build_db(paths)
                    return _build_run_summary(
                        paths,
                        results=results,
                        published_catchup=published_catchup,
                        target_lang=target_lang,
                        run_state="paused",
                        abrupt_stop_status=abrupt_status,
                        active_range=final_active_range,
                        warnings=warnings_list,
                    )
                lifecycle_obj.log(
                    stage="sample",
                    outcome="awaiting_approval",
                    message=(
                        "sample chapters "
                        f"{', '.join(str(num) for num in selected_sample_chapters)} "
                        "generated; awaiting Sample approval"
                    ),
                    chapter_num=None,
                )
                lifecycle_obj._write_status("idle")
                return awaiting_sample_summary(sample_presentation)
        if prior_run_state == "running":
            abrupt_status = prior_status
            abrupt_chapter = (
                prior_status.chapter_num
                if prior_status is not None and prior_status.chapter_num is not None
                else lifecycle_obj.chapter_num
            )
            lifecycle_obj.log(
                stage="starting",
                outcome="abrupt_stop_detected",
                reason="run_state was running while runner.lock was unlocked",
                message="detected abrupt stop of a previous runner",
                chapter_num=abrupt_chapter,
                prior_pid=prior_status.pid if prior_status is not None else None,
                prior_chapter_num=prior_status.chapter_num if prior_status is not None else None,
                prior_stage=prior_status.stage if prior_status is not None else None,
            )
        try:
            lifecycle_obj.transition("starting")
            if prior_run_state == "waiting_quota":
                persisted_reset = _parse_quota_timestamp(
                    str(prior_quota_reset) if prior_quota_reset is not None else None
                )
                if persisted_reset is not None and persisted_reset > store.as_utc(now_fn()):
                    lifecycle_obj.wait_for_quota(
                        persisted_reset,
                        reason="persisted quota cooldown",
                        quota_stage=lifecycle_obj.stage,
                        commit_waiting=False,
                        commit_resume=True,
                    )
            _persist_run_settings(
                paths,
                translation_model=translation_model,
                editor_model=editor_model,
                cheap_model=cheap_model,
                target_lang=target_lang,
                no_review=no_review,
                input_budget=input_budget,
                output_budget=output_budget,
                editor_input_budget=editor_input_budget,
                active_range=final_active_range,
                run_state="running",
                clear_quota_reset=True,
            )
            lifecycle_obj.check_pause()
            if regenerate:
                assert chapters_range is not None
                range_start, range_end = chapters_range
                run_verified_backup(
                    paths,
                    log_fn=lifecycle_obj.log,
                    on_start=lambda: lifecycle_obj.transition("backup"),
                    chapter_num=lifecycle_obj.chapter_num,
                    active_range=lifecycle_obj.active_range,
                    now_fn=now_fn,
                    verify_backup_fn=verify_backup_fn,
                    reset_counter=False,
                )
                with (
                    closing(store.open_writer(paths.db_path)) as conn,
                    store.write_transaction(conn),
                ):
                    marked = conn.execute(
                        "UPDATE chapters SET needs_regen = 1 "
                        "WHERE chapter_num BETWEEN ? AND ? AND origin != 'seed'",
                        (range_start, range_end),
                    ).rowcount
                    pending = [
                        int(row[0])
                        for row in conn.execute(
                            "SELECT chapter_num FROM chapters "
                            "WHERE chapter_num BETWEEN ? AND ? AND origin != 'seed' "
                            "ORDER BY chapter_num",
                            (range_start, range_end),
                        )
                    ]
                    skipped_row = conn.execute(
                        "SELECT COUNT(*) FROM chapters "
                        "WHERE chapter_num BETWEEN ? AND ? AND origin = 'seed'",
                        (range_start, range_end),
                    ).fetchone()
                skipped = int(skipped_row[0]) if skipped_row is not None else 0
                lifecycle_obj.log(
                    stage="regenerate",
                    outcome="marked",
                    message=(
                        f"marked {marked} generated chapter(s) for regeneration in range "
                        f"{format_chapter_range(range_start, range_end)}; "
                        f"skipped {skipped} seeded chapter(s)"
                    ),
                    marked_count=marked,
                    skipped_seed_count=skipped,
                )
                lifecycle_obj.chapter_num = pending[0] if pending else None
            else:
                _maybe_run_scheduled_backup(
                    paths,
                    lifecycle_obj,
                    backup_interval=backup_interval,
                    now_fn=now_fn,
                    verify_backup_fn=verify_backup_fn,
                )
            published_catchup = _catch_up_publication(paths, lifecycle_obj, target_lang=target_lang)
            owned_client = (
                OmpClient(logs_dir=paths.logs_dir, omp_exe=shutil.which("omp") or "omp")
                if client is None
                else nullcontext(client)
            )
            with owned_client as active_client:
                lifecycle_client = cast(OmpClient, _LifecycleClient(active_client, lifecycle_obj))
                for chapter_num in pending:
                    lifecycle_obj.chapter_num = chapter_num
                    lifecycle_obj.check_pause()
                    sections = None
                    if sectioner is not None:
                        with (
                            closing(store.open_readonly(paths.db_path)) as conn,
                            store.read_transaction(conn),
                        ):
                            source = load_source_paragraphs(conn, chapter_num)
                        sections = sectioner(source)
                    results.append(
                        translate_chapter(
                            paths,
                            chapter_num=chapter_num,
                            client=lifecycle_client,
                            translation_model=translation_model,
                            editor_model=editor_model,
                            cheap_model=cheap_model,
                            target_lang=target_lang,
                            no_review=no_review,
                            sections=sections,
                            edit_sectioner=edit_sectioner,
                            output_budget=output_budget,
                            editor_input_budget=editor_input_budget,
                            repair_input_budget=repair_input_budget,
                            on_stage=lifecycle_obj.on_stage,
                            pause_check=lifecycle_obj.check_pause,
                            now_fn=now_fn,
                        )
                    )
                    _maybe_run_scheduled_backup(
                        paths,
                        lifecycle_obj,
                        backup_interval=backup_interval,
                        now_fn=now_fn,
                        verify_backup_fn=verify_backup_fn,
                    )
                    lifecycle_obj.check_pause()
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                conn.execute(
                    "UPDATE book_meta SET run_state = 'idle', quota_reset_at = NULL WHERE id = 1"
                )
            lifecycle_obj.transition("idle")
            return _build_run_summary(
                paths,
                results=results,
                published_catchup=published_catchup,
                target_lang=target_lang,
                run_state="idle",
                abrupt_stop_status=abrupt_status,
                active_range=final_active_range,
                warnings=warnings_list,
            )
        except _PauseRequested:
            return _build_run_summary(
                paths,
                results=results,
                published_catchup=published_catchup,
                target_lang=target_lang,
                run_state="paused",
                abrupt_stop_status=abrupt_status,
                active_range=final_active_range,
                warnings=warnings_list,
            )
        except RunnerHaltError:
            lifecycle_obj._write_status("halted")
            raise
    except sqlite3.Error as exc:
        if lifecycle_obj is not None:
            try:
                lifecycle_obj._write_status("halted")
            except OSError:
                pass
        _report_sqlite_failure(
            paths,
            exc,
            chapter_num=lifecycle_obj.chapter_num if lifecycle_obj is not None else None,
            active_range=lifecycle_obj.active_range if lifecycle_obj is not None else None,
            stage=lifecycle_obj.stage if lifecycle_obj is not None else "startup",
            attempt_halt=True,
        )
        raise


def run_translation(
    book_path: Path | str,
    *,
    translation_model: str | None = None,
    editor_model: str | None = None,
    cheap_model: str | None = None,
    target_lang: str | None = None,
    no_review: bool | None = None,
    client: OmpClient | None = None,
    sectioner: Callable[[Sequence[SourceParagraph]], Sequence[Sequence[SourceParagraph]]]
    | None = None,
    edit_sectioner: Callable[[Sequence[SourceParagraph]], Sequence[Sequence[SourceParagraph]]]
    | None = None,
    input_budget: int | None = None,
    output_budget: int | None = None,
    editor_input_budget: int | None = None,
    repair_input_budget: int = REPAIR_MODEL_INPUT_BUDGET_TOKENS,
    now_fn: Callable[[], datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    pause_poll_interval: float = PAUSE_POLL_INTERVAL_SECONDS,
    chapters_range: str | None = None,
    backup_interval: int = BACKUP_INTERVAL_CHAPTERS,
    verify_backup_fn: Callable[[sqlite3.Connection], None] | None = None,
    regenerate: bool = False,
    auto: bool = False,
) -> RunSummary:
    if input_budget is not None and input_budget <= 0:
        raise ValueError("input_budget must be greater than zero")
    if output_budget is not None and output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if editor_input_budget is not None and editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    if repair_input_budget <= 0:
        raise ValueError("repair_input_budget must be greater than zero")
    if isinstance(backup_interval, bool) or backup_interval <= 0:
        raise ValueError("backup_interval must be greater than zero")
    if regenerate and chapters_range is None:
        raise ValueError("--regenerate requires --chapters <range>")
    parsed_chapters_range = (
        parse_chapter_range(chapters_range) if chapters_range is not None else None
    )
    paths = store.WorkspacePaths.for_book(book_path)
    if regenerate and not paths.db_path.is_file():
        raise ValueError("Cannot regenerate an unprepared book; prepare it first")
    if not paths.db_path.is_file() and not translation_model:
        raise ValueError("New books require --translation-model")
    effective_now = now_fn or default_now
    effective_sleep = sleep_fn or time.sleep
    with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
        return _run_locked(
            paths,
            translation_model=translation_model,
            editor_model=editor_model,
            cheap_model=cheap_model,
            target_lang=target_lang,
            no_review=no_review,
            client=client,
            sectioner=sectioner,
            edit_sectioner=edit_sectioner,
            input_budget=input_budget,
            output_budget=output_budget,
            editor_input_budget=editor_input_budget,
            repair_input_budget=repair_input_budget,
            now_fn=effective_now,
            sleep_fn=effective_sleep,
            pause_poll_interval=pause_poll_interval,
            chapters_range=parsed_chapters_range,
            backup_interval=backup_interval,
            verify_backup_fn=verify_backup_fn,
            regenerate=regenerate,
            auto=auto,
        )
