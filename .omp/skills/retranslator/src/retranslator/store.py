import hashlib
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from retranslator.constants import (
    BACKUP_RETENTION_COUNT,
    CALIBRATION_ROLES,
    CALIBRATION_WINDOW_SAMPLES,
    CHAPTER_ORIGINS,
    CONFLICT_STATUSES,
    DIALOGUE_REGISTERS,
    ENTITY_TYPES,
    GLOSSARY_ORIGINS,
    PROOFREAD_STATUSES,
    REVIEW_SEVERITIES,
    REVIEW_STAGES,
    REVIEW_STATUSES,
    RUN_STATES,
    SAMPLE_STATUSES,
    SECTION_KINDS,
    SQLITE_BUSY_TIMEOUT_MS,
    TRANSLATION_STATUSES,
)
from retranslator.sectioning import CalibrationSample


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class BackupResult:
    backup_path: Path
    pruned_paths: tuple[Path, ...]
    created_at: str


@dataclass(frozen=True, slots=True)
class WorkspacePaths:
    book_path: Path
    workspace_dir: Path
    db_path_override: Path | None = None

    @classmethod
    def for_book(cls, book_path: Path | str) -> "WorkspacePaths":
        resolved = Path(book_path).resolve()
        return cls(resolved, resolved.with_suffix(".retranslator"))

    def with_db_path(self, db_path: Path) -> "WorkspacePaths":
        return WorkspacePaths(self.book_path, self.workspace_dir, db_path)

    @property
    def db_path(self) -> Path:
        if self.db_path_override is not None:
            return self.db_path_override
        return self.workspace_dir / "book.db"

    @property
    def sample_dir(self) -> Path:
        return self.workspace_dir / "sample"

    @property
    def sample_build_db(self) -> Path:
        return self.sample_dir / "build.db"

    @property
    def sample_db(self) -> Path:
        return self.sample_dir / "sample.db"

    @property
    def sample_original_path(self) -> Path:
        return self.sample_dir / "original.txt"

    @property
    def sample_translation_path(self) -> Path:
        return self.sample_dir / "translation.txt"

    @property
    def sample_glossary_path(self) -> Path:
        return self.sample_dir / "glossary.tsv"

    @property
    def backups_dir(self) -> Path:
        return self.workspace_dir / "backups"

    @property
    def style_path(self) -> Path:
        return self.workspace_dir / "style.md"

    @property
    def overrides_path(self) -> Path:
        return self.workspace_dir / "glossary-overrides.tsv"

    @property
    def prepare_script_path(self) -> Path:
        return self.workspace_dir / "prepare.py"

    @property
    def glossary_path(self) -> Path:
        return self.workspace_dir / "glossary.tsv"

    @property
    def logs_dir(self) -> Path:
        return self.workspace_dir / "logs"

    @property
    def lock_path(self) -> Path:
        return self.workspace_dir / "runner.lock"

    @property
    def status_path(self) -> Path:
        return self.workspace_dir / "runner.status.json"

    @property
    def pause_request_path(self) -> Path:
        return self.workspace_dir / "pause.request"

    def output_txt_path(self, target_lang: str) -> Path:
        return self.book_path.with_suffix(f".{target_lang}.txt")

    def ensure_workspace_dir(self) -> None:
        self.workspace_dir.mkdir(parents=True, exist_ok=True)


def open_writer(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, autocommit=True)
    try:
        mode = conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        assert mode.lower() == "delete", "journal_mode must be DELETE"
        conn.execute("PRAGMA synchronous=EXTRA")
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 3, "synchronous must be EXTRA"
        conn.execute("PRAGMA foreign_keys=ON")
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, "foreign_keys must be ON"
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == SQLITE_BUSY_TIMEOUT_MS, (
            "busy_timeout must match SQLITE_BUSY_TIMEOUT_MS"
        )
    except BaseException:
        conn.close()
        raise
    return conn


def recover_hot_journal(db_path: Path) -> bool:
    journal_path = db_path.with_name(db_path.name + "-journal")
    if not journal_path.exists():
        return False
    with closing(open_writer(db_path)):
        pass
    return True


def open_readonly(db_path: Path) -> sqlite3.Connection:
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, autocommit=True)
    try:
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == SQLITE_BUSY_TIMEOUT_MS, (
            "busy_timeout must match SQLITE_BUSY_TIMEOUT_MS"
        )
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def _ambient_write_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    if conn.in_transaction:
        yield conn
        return
    with write_transaction(conn):
        yield conn


@contextmanager
def read_transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN DEFERRED")
    try:
        yield conn
    finally:
        conn.execute("ROLLBACK")


def verify_sqlite_backup(conn: sqlite3.Connection) -> None:
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchall()
        if [tuple(row) for row in integrity] != [("ok",)]:
            raise BackupError(f"backup integrity_check failed: {integrity!r}")
        foreign_keys = conn.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_keys:
            raise BackupError(f"backup foreign_key_check failed: {foreign_keys!r}")
    except sqlite3.Error as exc:
        raise BackupError(f"backup verification failed: {exc}") from exc


def as_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _unique_backup_path(backups_dir: Path, timestamp: datetime) -> tuple[Path, str]:
    current = timestamp
    while True:
        stamp = current.strftime("%Y%m%dT%H%M%S%fZ")
        candidate = backups_dir / f"book-{stamp}.db"
        if not candidate.exists():
            return candidate, current.isoformat()
        # Same-microsecond backups must stay sortable and must not overwrite each other.
        current += timedelta(microseconds=1)


def _prune_backups(backups_dir: Path, retention_count: int) -> list[Path]:
    snapshots = sorted(path for path in backups_dir.glob("book-*.db") if path.is_file())
    excess = len(snapshots) - retention_count
    if excess <= 0:
        return []
    pruned: list[Path] = []
    for path in snapshots[:excess]:
        path.unlink()
        pruned.append(path)
    return pruned


def create_verified_backup(
    paths: WorkspacePaths,
    *,
    retention_count: int = BACKUP_RETENTION_COUNT,
    now_fn: Callable[[], datetime] | None = None,
    verify_fn: Callable[[sqlite3.Connection], None] | None = None,
) -> BackupResult:
    if isinstance(retention_count, bool) or retention_count < 1:
        raise ValueError("retention_count must be at least 1")
    if not paths.db_path.is_file():
        raise BackupError(f"database file does not exist: {paths.db_path}")
    verifier = verify_fn or verify_sqlite_backup
    timestamp = as_utc((now_fn or (lambda: datetime.now(UTC)))())
    temp_path: Path | None = None
    published = False
    try:
        paths.backups_dir.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{paths.db_path.stem}-backup-",
            suffix=".tmp",
            dir=paths.backups_dir,
        )
        os.close(fd)
        temp_path = Path(temp_name)
        source_conn = open_readonly(paths.db_path)
        try:
            destination_conn = sqlite3.connect(temp_path, autocommit=True)
            try:
                source_conn.backup(destination_conn)
                verifier(destination_conn)
            finally:
                destination_conn.close()
        finally:
            source_conn.close()
        final_path, created_at = _unique_backup_path(paths.backups_dir, timestamp)
        os.replace(temp_path, final_path)
        published = True
        pruned = _prune_backups(paths.backups_dir, retention_count)
        return BackupResult(final_path, tuple(pruned), created_at)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError(f"backup failed: {exc}") from exc
    finally:
        if temp_path is not None and not published:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def reset_backup_counter(conn: sqlite3.Connection) -> None:
    with _ambient_write_transaction(conn):
        conn.execute("UPDATE book_meta SET chapters_since_backup = 0 WHERE id = 1")


def compute_overrides_sha256(overrides_path: Path) -> str:
    try:
        with overrides_path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return hashlib.sha256(b"").hexdigest()


def _enum_sql(values: tuple[str, ...]) -> str:
    return "(" + ", ".join(repr(value) for value in values) + ")"


_SCHEMA_STATEMENTS = (
    f"""
    CREATE TABLE IF NOT EXISTS book_meta (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        title TEXT,
        author TEXT,
        source_path TEXT,
        source_lang TEXT,
        target_lang TEXT,
        encoding_report_json TEXT,
        translation_model TEXT,
        editor_model TEXT,
        cheap_model TEXT,
        input_budget INTEGER,
        editor_input_budget INTEGER,
        output_budget INTEGER,
        active_range TEXT,
        no_review INTEGER NOT NULL DEFAULT 0 CHECK (no_review IN (0, 1)),
        auto_approve INTEGER NOT NULL DEFAULT 0 CHECK (auto_approve IN (0, 1)),
        sample_chapters_json TEXT,
        sample_status TEXT NOT NULL DEFAULT 'none'
            CHECK (sample_status IN {_enum_sql(SAMPLE_STATUSES)}),
        sample_export_complete INTEGER NOT NULL DEFAULT 0
            CHECK (sample_export_complete IN (0, 1)),
        run_state TEXT NOT NULL DEFAULT 'idle' CHECK (run_state IN {_enum_sql(RUN_STATES)}),
        quota_reset_at TEXT,
        last_error_stage TEXT,
        last_error_message TEXT,
        last_error_log_path TEXT,
        content_version INTEGER NOT NULL DEFAULT 0,
        published_version INTEGER NOT NULL DEFAULT 0,
        overrides_sha256 TEXT,
        chapters_since_backup INTEGER NOT NULL DEFAULT 0
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS chapters (
        chapter_num INTEGER PRIMARY KEY CHECK (chapter_num >= 1),
        original_heading TEXT NOT NULL,
        volume_heading TEXT,
        translated_heading TEXT,
        section_kind TEXT NOT NULL DEFAULT 'chapter'
            CHECK (section_kind IN {_enum_sql(SECTION_KINDS)}),
        origin TEXT NOT NULL DEFAULT 'generated' CHECK (origin IN {_enum_sql(CHAPTER_ORIGINS)}),
        translation_status TEXT NOT NULL DEFAULT 'pending'
            CHECK (translation_status IN {_enum_sql(TRANSLATION_STATUSES)}),
        proofread_status TEXT NOT NULL DEFAULT 'pending'
            CHECK (proofread_status IN {_enum_sql(PROOFREAD_STATUSES)}),
        needs_regen INTEGER NOT NULL DEFAULT 0 CHECK (needs_regen IN (0, 1)),
        draft_prose TEXT,
        draft_alignment TEXT,
        final_prose TEXT,
        final_alignment TEXT,
        summary_l0 TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_paragraphs (
        chapter_num INTEGER NOT NULL CHECK (chapter_num >= 1) REFERENCES chapters(chapter_num),
        seq INTEGER NOT NULL CHECK (seq >= 1),
        text TEXT NOT NULL CHECK (length(text) > 0),
        is_scene_break INTEGER NOT NULL DEFAULT 0 CHECK (is_scene_break IN (0, 1)),
        PRIMARY KEY (chapter_num, seq)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS glossary (
        entity_id INTEGER PRIMARY KEY,
        type TEXT NOT NULL CHECK (type IN {_enum_sql(ENTITY_TYPES)}),
        source TEXT NOT NULL UNIQUE,
        target TEXT NOT NULL,
        notes TEXT,
        gender TEXT,
        speech TEXT,
        address_rules TEXT,
        first_seen_chapter INTEGER,
        last_seen_chapter INTEGER,
        occurrences INTEGER NOT NULL DEFAULT 0,
        origin TEXT NOT NULL DEFAULT 'auto' CHECK (origin IN {_enum_sql(GLOSSARY_ORIGINS)}),
        origin_chapter_num INTEGER
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS glossary_aliases (
        alias_id INTEGER PRIMARY KEY,
        entity_id INTEGER REFERENCES glossary(entity_id),
        source_alias TEXT NOT NULL UNIQUE,
        target_alias TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT 'auto' CHECK (origin IN {_enum_sql(GLOSSARY_ORIGINS)}),
        origin_chapter_num INTEGER,
        link_chapter_num INTEGER
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS character_facts (
        fact_id INTEGER PRIMARY KEY,
        entity_id INTEGER NOT NULL REFERENCES glossary(entity_id),
        chapter_num INTEGER NOT NULL REFERENCES chapters(chapter_num),
        fact_text TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT 'auto' CHECK (origin IN {_enum_sql(GLOSSARY_ORIGINS)})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS dialogue_records (
        record_id INTEGER PRIMARY KEY,
        chapter_num INTEGER NOT NULL REFERENCES chapters(chapter_num),
        source_speaker_form TEXT NOT NULL,
        source_addressee_form TEXT NOT NULL,
        speaker_entity_id INTEGER REFERENCES glossary(entity_id),
        addressee_entity_id INTEGER REFERENCES glossary(entity_id),
        register TEXT NOT NULL DEFAULT 'unknown'
            CHECK (register IN {_enum_sql(DIALOGUE_REGISTERS)}),
        title_used TEXT,
        source_excerpt TEXT NOT NULL,
        russian_excerpt TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT 'auto' CHECK (origin IN {_enum_sql(GLOSSARY_ORIGINS)})
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chapter_entities (
        chapter_num INTEGER NOT NULL REFERENCES chapters(chapter_num),
        entity_id INTEGER NOT NULL REFERENCES glossary(entity_id),
        PRIMARY KEY (chapter_num, entity_id)
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS glossary_conflicts (
        conflict_id INTEGER PRIMARY KEY,
        chapter_num INTEGER NOT NULL REFERENCES chapters(chapter_num),
        entity_id INTEGER REFERENCES glossary(entity_id),
        source_term TEXT NOT NULL,
        expected_target TEXT NOT NULL,
        observed_target TEXT NOT NULL,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN {_enum_sql(CONFLICT_STATUSES)})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS review_queue (
        issue_id INTEGER PRIMARY KEY,
        chapter_num INTEGER NOT NULL REFERENCES chapters(chapter_num),
        para_seq INTEGER CHECK (para_seq IS NULL OR para_seq >= 1),
        issue_type TEXT NOT NULL,
        severity TEXT NOT NULL CHECK (severity IN {_enum_sql(REVIEW_SEVERITIES)}),
        source_stage TEXT NOT NULL CHECK (source_stage IN {_enum_sql(REVIEW_STAGES)}),
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open' CHECK (status IN {_enum_sql(REVIEW_STATUSES)})
    )
    """,
    f"""
    CREATE TABLE IF NOT EXISTS section_calibration (
        sample_id INTEGER PRIMARY KEY,
        model_id TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN {_enum_sql(CALIBRATION_ROLES)}),
        source_units REAL NOT NULL,
        reported_output_tokens INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    (
        "CREATE INDEX IF NOT EXISTS idx_character_facts_entity_chapter "
        "ON character_facts(entity_id, chapter_num)"
    ),
    "CREATE INDEX IF NOT EXISTS idx_dialogue_records_chapter ON dialogue_records(chapter_num)",
    (
        "CREATE INDEX IF NOT EXISTS idx_dialogue_records_forms "
        "ON dialogue_records(source_speaker_form, source_addressee_form)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS idx_section_calibration_model_role_sample "
        "ON section_calibration(model_id, role, sample_id DESC)"
    ),
)


def init_schema(conn: sqlite3.Connection) -> None:
    with write_transaction(conn):
        for statement in _SCHEMA_STATEMENTS:
            conn.execute(statement)


def record_calibration_sample(
    conn: sqlite3.Connection,
    *,
    model_id: str,
    role: str,
    source_units: float,
    reported_output_tokens: int,
) -> bool:
    if role not in CALIBRATION_ROLES:
        raise ValueError(f"Unknown calibration role: {role!r}")
    if source_units <= 0 or reported_output_tokens <= 0:
        return False
    with _ambient_write_transaction(conn):
        conn.execute(
            "INSERT INTO section_calibration "
            "(model_id, role, source_units, reported_output_tokens, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                model_id,
                role,
                float(source_units),
                int(reported_output_tokens),
                datetime.now(UTC).isoformat(),
            ),
        )
    return True


def load_calibration_samples(
    conn: sqlite3.Connection,
    *,
    model_id: str,
    role: str,
    limit: int = CALIBRATION_WINDOW_SAMPLES,
) -> list[CalibrationSample]:
    if role not in CALIBRATION_ROLES:
        raise ValueError(f"Unknown calibration role: {role!r}")
    if limit <= 0:
        return []
    rows = conn.execute(
        "SELECT source_units, reported_output_tokens FROM section_calibration "
        "WHERE model_id = ? AND role = ? AND source_units > 0 "
        "AND reported_output_tokens > 0 ORDER BY sample_id DESC LIMIT ?",
        (model_id, role, limit),
    ).fetchall()
    return [
        CalibrationSample(float(source_units), int(reported)) for source_units, reported in rows
    ]


def _budget_assignments(
    *,
    input_budget: int | None = None,
    editor_input_budget: int | None = None,
    output_budget: int | None = None,
) -> tuple[list[str], list[int]]:
    assignments: list[str] = []
    values: list[int] = []
    for column, value in (
        ("input_budget", input_budget),
        ("editor_input_budget", editor_input_budget),
        ("output_budget", output_budget),
    ):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{column} must be a positive integer")
        assignments.append(f"{column} = ?")
        values.append(value)
    return assignments, values


def update_book_budgets(
    conn: sqlite3.Connection,
    *,
    input_budget: int | None = None,
    editor_input_budget: int | None = None,
    output_budget: int | None = None,
) -> None:
    assignments, values = _budget_assignments(
        input_budget=input_budget,
        editor_input_budget=editor_input_budget,
        output_budget=output_budget,
    )
    if not assignments:
        return
    with _ambient_write_transaction(conn):
        conn.execute(
            f"UPDATE book_meta SET {', '.join(assignments)} WHERE id = 1",
            tuple(values),
        )


_UNSET = object()


def update_book_run_settings(
    conn: sqlite3.Connection,
    *,
    translation_model: str | None = None,
    editor_model: str | None = None,
    cheap_model: str | None = None,
    target_lang: str | None = None,
    no_review: bool | None = None,
    input_budget: int | None = None,
    output_budget: int | None = None,
    editor_input_budget: int | None = None,
    active_range: str | None | object = _UNSET,
    run_state: str | None = None,
    clear_quota_reset: bool = False,
) -> None:
    assignments: list[str] = []
    values: list[object] = []
    for column, value in (
        ("translation_model", translation_model),
        ("editor_model", editor_model),
        ("cheap_model", cheap_model),
        ("target_lang", target_lang),
    ):
        if value is not None:
            assignments.append(f"{column} = ?")
            values.append(value)
    if no_review is not None:
        assignments.append("no_review = ?")
        values.append(int(no_review))
    budget_assignments, budget_values = _budget_assignments(
        input_budget=input_budget,
        editor_input_budget=editor_input_budget,
        output_budget=output_budget,
    )
    assignments.extend(budget_assignments)
    values.extend(budget_values)
    if active_range is not _UNSET:
        assignments.append("active_range = ?")
        values.append(active_range)
    if run_state is not None:
        assignments.append("run_state = ?")
        values.append(run_state)
    if clear_quota_reset:
        assignments.append("quota_reset_at = NULL")
    if not assignments:
        return
    with _ambient_write_transaction(conn):
        conn.execute(
            f"UPDATE book_meta SET {', '.join(assignments)} WHERE id = 1",
            tuple(values),
        )
