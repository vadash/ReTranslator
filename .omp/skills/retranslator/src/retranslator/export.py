import json
import sqlite3
import unicodedata
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, fields
from pathlib import Path

from retranslator import lifecycle, store
from retranslator.constants import ENTITY_TYPES
from retranslator.translation import parse_prose_json_list


class OverridesValidationError(ValueError):
    def __init__(self, path: Path, line_num: int, reason: str) -> None:
        self.path = Path(path)
        self.line_num = line_num
        self.reason = reason
        super().__init__(f"{self.path}: line {line_num}: {reason}")


@dataclass(frozen=True, slots=True)
class GlossaryRow:
    source: str
    target: str
    entity_type: str = "other"
    notes: str = ""


@dataclass(frozen=True, slots=True)
class BookStatus:
    book_path: Path
    workspace_dir: Path
    db_path: Path
    run_state: str
    target_lang: str
    total_chapters: int
    translated_chapters: int
    seeded_chapters: int
    completed_translation_chapters: int
    pending_translation_chapters: int
    proofread_completed: int
    proofread_pending: int
    proofread_exempt: int
    translation_model: str | None
    editor_model: str | None
    cheap_model: str | None
    content_version: int
    published_version: int
    overrides_sha256_db: str | None
    overrides_sha256_disk: str
    txt_stale: bool
    glossary_stale: bool
    export_stale: bool
    open_review_advisories: int
    open_review_blocking: int
    open_glossary_conflicts: int
    open_advisory_count: int
    quota_reset_at: str | None
    last_error_stage: str | None
    last_error_message: str | None
    last_error_log_path: str | None
    active_range: str | None = None
    service_name: str = ""
    runner_lock_held: bool = False
    runner_status: lifecycle.RunnerStatus | None = None
    abrupt_stop_detected: bool = False
    sample_status: str = "none"
    sample_chapters: tuple[int, ...] = ()
    sample_export_complete: bool = False
    sample_bundle_paths: tuple[Path, Path, Path] | None = None

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {}
        for field in fields(self):
            value = getattr(self, field.name)
            if isinstance(value, Path):
                result[field.name] = str(value)
            elif isinstance(value, lifecycle.RunnerStatus):
                result[field.name] = value.to_dict()
            elif isinstance(value, tuple):
                result[field.name] = [
                    str(item) if isinstance(item, Path) else item for item in value
                ]
            else:
                result[field.name] = value
        return result

    def format_status(self) -> str:
        txt_stale = "yes" if self.txt_stale else "no"
        glossary_stale = "yes" if self.glossary_stale else "no"
        export_stale = "yes" if self.export_stale else "no"
        lines = [
            f"Book: {self.book_path}",
            f"Workspace: {self.workspace_dir}",
            f"Database: {self.db_path}",
            f"Run state: {self.run_state}",
            f"Active range: {self.active_range or '(all)'}",
            (
                f"Sample status: {self.sample_status}; "
                f"Sample export complete: {'yes' if self.sample_export_complete else 'no'}"
            ),
            (
                "Sample chapters: "
                + (", ".join(str(num) for num in self.sample_chapters) or "(none)")
            ),
            (
                "Sample bundle: "
                + (
                    "; ".join(str(path) for path in self.sample_bundle_paths)
                    if self.sample_bundle_paths is not None
                    else "(none)"
                )
            ),
            f"Target language: {self.target_lang}",
            (
                "Translation: "
                f"completed={self.completed_translation_chapters}, "
                f"translated={self.translated_chapters}, "
                f"seeded={self.seeded_chapters}, "
                f"pending={self.pending_translation_chapters}, "
                f"total chapters={self.total_chapters}"
            ),
            (
                "Proofreading: "
                f"completed={self.proofread_completed}, "
                f"pending={self.proofread_pending}, "
                f"exempt={self.proofread_exempt}"
            ),
            f"Translation model: {self.translation_model or '(unset)'}",
            f"Editor model: {self.editor_model or '(unset)'}",
            f"Cheap model: {self.cheap_model or '(unset)'}",
            (
                f"Content version: {self.content_version}; "
                f"published version: {self.published_version}"
            ),
            (
                f"Export stale: {export_stale} "
                f"(TXT stale={txt_stale}, glossary stale={glossary_stale})"
            ),
            (
                f"Overrides SHA-256: database={self.overrides_sha256_db or '(none)'}; "
                f"disk={self.overrides_sha256_disk}"
            ),
            (
                f"Open advisories: {self.open_advisory_count} "
                f"(review queue advisory={self.open_review_advisories}, "
                f"review queue blocking={self.open_review_blocking}, "
                f"glossary conflicts={self.open_glossary_conflicts})"
            ),
            f"Quota reset at: {self.quota_reset_at or '(none)'}",
            (
                "Last error: "
                f"stage={self.last_error_stage or '(none)'}; "
                f"message={self.last_error_message or '(none)'}; "
                f"log={self.last_error_log_path or '(none)'}"
            ),
        ]
        if self.runner_lock_held:
            if self.runner_status is not None:
                live = self.runner_status
                lines.append(
                    f"Active runner: pid={live.pid} stage={live.stage} "
                    f"chapter={live.chapter_num} service={live.service_name}"
                )
            else:
                lines.append("Active runner: runner lock held (status unavailable)")
        if self.abrupt_stop_detected:
            if self.runner_status is not None:
                last = self.runner_status
                lines.append(
                    "Abrupt stop detected: dead runner (runner lock not held); "
                    f"last status pid={last.pid} stage={last.stage} chapter={last.chapter_num}"
                )
            else:
                lines.append(
                    "Abrupt stop detected: dead runner (run_state=running, runner lock not held)"
                )
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ExportResult:
    txt_path: Path
    glossary_path: Path
    chapter_count: int
    glossary_entry_count: int


def atomic_write_text(dest: Path, content: str) -> None:
    lifecycle.atomic_write_bytes(Path(dest), content.encode("utf-8"))


def normalize_source_key(source: str) -> str:
    return " ".join(unicodedata.normalize("NFC", source).split()).casefold()


def _looks_like_header(cells: list[str]) -> bool:
    if not 2 <= len(cells) <= 4:
        return False
    names = [cell.strip().casefold() for cell in cells]
    if names[:2] != ["source", "target"]:
        return False
    if len(names) == 2:
        return True
    if names[2] not in ("type", "entity_type"):
        return False
    return len(names) == 3 or names[3] == "notes"


def parse_glossary_tsv(path: Path | str, *, missing_ok: bool = False) -> list[GlossaryRow]:
    path = Path(path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        if missing_ok:
            return []
        raise
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line_num = raw[: exc.start].count(b"\n") + 1
        raise OverridesValidationError(
            path, line_num, f"invalid UTF-8 encoding: {exc.reason}"
        ) from exc

    rows: list[GlossaryRow] = []
    seen: dict[str, tuple[int, GlossaryRow]] = {}
    first_content_line = True
    for line_num, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        cells = line.split("\t")
        if first_content_line:
            first_content_line = False
            if _looks_like_header(cells):
                continue
        if not 2 <= len(cells) <= 4:
            raise OverridesValidationError(
                path,
                line_num,
                "expected 2 to 4 tab-separated columns "
                "(source, target, optional type, optional notes); "
                f"got {len(cells)}",
            )
        source = cells[0].strip()
        target = cells[1].strip()
        entity_type = cells[2].strip() if len(cells) >= 3 else ""
        notes = cells[3].strip() if len(cells) == 4 else ""
        if not source:
            raise OverridesValidationError(path, line_num, "source column must not be empty")
        if not target:
            raise OverridesValidationError(path, line_num, "target column must not be empty")
        if not entity_type:
            entity_type = "other"
        if entity_type not in ENTITY_TYPES:
            raise OverridesValidationError(
                path,
                line_num,
                f"unknown entity type {entity_type!r}; expected one of {', '.join(ENTITY_TYPES)}",
            )
        row = GlossaryRow(source, target, entity_type, notes)
        key = normalize_source_key(source)
        previous = seen.get(key)
        if previous is not None:
            previous_line, previous_row = previous
            if (
                previous_row.target,
                previous_row.entity_type,
                previous_row.notes,
            ) != (row.target, row.entity_type, row.notes):
                raise OverridesValidationError(
                    path,
                    line_num,
                    f"conflicting duplicate normalized source key {key!r} "
                    f"(first defined on line {previous_line})",
                )
            continue
        seen[key] = (line_num, row)
        rows.append(row)
    return rows


def load_glossary_overrides(overrides_path: Path) -> list[GlossaryRow]:
    return parse_glossary_tsv(overrides_path, missing_ok=True)


def load_style_guide(style_path: Path) -> str:
    path = Path(style_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return ""
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        line_num = raw[: exc.start].count(b"\n") + 1
        raise OverridesValidationError(
            path, line_num, f"invalid UTF-8 encoding: {exc.reason}"
        ) from exc


def _connect_and_check(paths: store.WorkspacePaths) -> None:
    if not paths.db_path.is_file():
        raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
    journal_path = paths.db_path.with_name(paths.db_path.name + "-journal")
    if journal_path.exists() and not lifecycle.is_lock_held(paths.lock_path):
        # A read-only SQLite connection cannot roll back a hot rollback journal.
        # Opening a writer connection recovers the dead transaction before the read.
        with closing(store.open_writer(paths.db_path)) as conn:
            conn.execute("SELECT 1 FROM book_meta WHERE id = 1").fetchone()


def _read_effective_glossary(
    conn: sqlite3.Connection, overrides: Sequence[GlossaryRow]
) -> list[GlossaryRow]:

    entries: dict[str, GlossaryRow] = {}
    for source, target, entity_type, notes in conn.execute(
        "SELECT source, target, type, COALESCE(notes, '') FROM glossary ORDER BY entity_id"
    ):
        key = normalize_source_key(source)
        entries.setdefault(key, GlossaryRow(source, target, entity_type, notes or ""))
    for source, target, entity_type in conn.execute(
        "SELECT ga.source_alias, ga.target_alias, COALESCE(g.type, 'other') "
        "FROM glossary_aliases ga "
        "LEFT JOIN glossary g ON g.entity_id = ga.entity_id "
        "ORDER BY ga.alias_id"
    ):
        key = normalize_source_key(source)
        entries.setdefault(key, GlossaryRow(source, target, entity_type or "other", ""))
    for row in overrides:
        entries[normalize_source_key(row.source)] = row
    return sorted(
        entries.values(),
        key=lambda row: (normalize_source_key(row.source), row.source),
    )


def sanitize_tsv_cell(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ")


def render_glossary_tsv(
    rows: Sequence[GlossaryRow], *, include_header: bool = False
) -> str:
    lines = ["source\ttarget\ttype\tnotes"] if include_header else []
    lines.extend(
        "\t".join(
            sanitize_tsv_cell(cell)
            for cell in (row.source, row.target, row.entity_type, row.notes)
        )
        for row in rows
    )
    return "\n".join(lines) + ("\n" if lines else "")


def export_glossary(
    paths: store.WorkspacePaths,
    *,
    overrides: Sequence[GlossaryRow] | None = None,
) -> tuple[Path, int]:
    _connect_and_check(paths)
    if overrides is None:
        overrides = load_glossary_overrides(paths.overrides_path)
    with (
        closing(store.open_readonly(paths.db_path)) as conn,
        store.read_transaction(conn),
    ):
        rows = _read_effective_glossary(conn, overrides)
    atomic_write_text(paths.glossary_path, render_glossary_tsv(rows))
    return paths.glossary_path, len(rows)


def decode_prose(raw: str) -> str:
    parsed = parse_prose_json_list(raw)
    if parsed is not None:
        return "\n\n".join(parsed)
    return raw


def _render_book_text(chapters: Sequence[tuple[str | None, str]]) -> str:
    chunks: list[str] = []
    for heading, raw_prose in chapters:
        parts: list[str] = []
        if heading:
            parts.append(heading)
        parts.append(decode_prose(raw_prose))
        chunks.append("\n\n".join(parts))
    if not chunks:
        return ""
    return "\n\n".join(chunks) + "\n"


def _parse_sample_chapters(raw: str | None) -> tuple[int, ...]:
    if raw is None:
        return ()
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(
        item
        for item in parsed
        if isinstance(item, int) and not isinstance(item, bool) and item > 0
    )


def get_status(book_path: Path | str) -> BookStatus:
    paths = store.WorkspacePaths.for_book(book_path)
    _connect_and_check(paths)
    with (
        closing(store.open_readonly(paths.db_path)) as conn,
        store.read_transaction(conn),
    ):
        meta = conn.execute(
            "SELECT run_state, target_lang, translation_model, editor_model, "
            "cheap_model, content_version, published_version, overrides_sha256, "
            "quota_reset_at, last_error_stage, last_error_message, "
            "last_error_log_path, active_range, sample_status, sample_chapters_json, "
            "sample_export_complete FROM book_meta WHERE id = 1"
        ).fetchone()
        if meta is None:
            raise ValueError("Book metadata row is missing; book is not prepared")
        counts = conn.execute(
            "SELECT COUNT(*), "
            "COALESCE(SUM(CASE WHEN translation_status = 'translated' "
            "THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN translation_status = 'seeded' "
            "THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN translation_status = 'pending' "
            "THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN proofread_status = 'completed' "
            "THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN proofread_status = 'pending' "
            "THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN proofread_status = 'exempt' "
            "THEN 1 ELSE 0 END), 0) "
            "FROM chapters"
        ).fetchone()
        review_counts = conn.execute(
            "SELECT "
            "COALESCE(SUM(CASE WHEN status = 'open' AND severity = 'advisory' "
            "THEN 1 ELSE 0 END), 0), "
            "COALESCE(SUM(CASE WHEN status = 'open' AND severity = 'blocking' "
            "THEN 1 ELSE 0 END), 0) "
            "FROM review_queue"
        ).fetchone()
        open_conflicts = conn.execute(
            "SELECT COUNT(*) FROM glossary_conflicts WHERE status = 'open'"
        ).fetchone()[0]
        disk_hash = store.compute_overrides_sha256(paths.overrides_path)

    (
        run_state,
        raw_target_lang,
        translation_model,
        editor_model,
        cheap_model,
        content_version,
        published_version,
        overrides_sha256_db,
        quota_reset_at,
        last_error_stage,
        last_error_message,
        last_error_log_path,
        raw_active_range,
        raw_sample_status,
        raw_sample_chapters,
        raw_sample_export_complete,
    ) = meta
    active_range = str(raw_active_range) if raw_active_range is not None else None
    sample_status = str(raw_sample_status or "none")
    sample_chapters = _parse_sample_chapters(
        str(raw_sample_chapters) if raw_sample_chapters is not None else None
    )
    sample_export_complete = bool(raw_sample_export_complete)
    sample_bundle_paths = (
        (
            paths.sample_original_path,
            paths.sample_translation_path,
            paths.sample_glossary_path,
        )
        if sample_status == "pending"
        else None
    )
    (
        total_chapters,
        translated_chapters,
        seeded_chapters,
        pending_translation_chapters,
        proofread_completed,
        proofread_pending,
        proofread_exempt,
    ) = counts
    open_review_advisories, open_review_blocking = review_counts
    txt_stale = published_version < content_version
    glossary_stale = txt_stale or overrides_sha256_db != disk_hash
    runner_lock_held = lifecycle.is_lock_held(paths.lock_path)
    runner_status = lifecycle.read_runner_status(paths.status_path)
    abrupt_stop_detected = run_state == "running" and not runner_lock_held
    return BookStatus(
        book_path=paths.book_path,
        workspace_dir=paths.workspace_dir,
        db_path=paths.db_path,
        run_state=run_state,
        target_lang=raw_target_lang or "ru",
        total_chapters=total_chapters,
        translated_chapters=translated_chapters,
        seeded_chapters=seeded_chapters,
        completed_translation_chapters=translated_chapters + seeded_chapters,
        pending_translation_chapters=pending_translation_chapters,
        proofread_completed=proofread_completed,
        proofread_pending=proofread_pending,
        proofread_exempt=proofread_exempt,
        translation_model=translation_model,
        editor_model=editor_model,
        cheap_model=cheap_model,
        content_version=content_version,
        published_version=published_version,
        overrides_sha256_db=overrides_sha256_db,
        overrides_sha256_disk=disk_hash,
        txt_stale=txt_stale,
        glossary_stale=glossary_stale,
        export_stale=txt_stale or glossary_stale,
        open_review_advisories=open_review_advisories,
        open_review_blocking=open_review_blocking,
        open_glossary_conflicts=open_conflicts,
        open_advisory_count=open_review_advisories + open_conflicts,
        quota_reset_at=quota_reset_at,
        last_error_stage=last_error_stage,
        last_error_message=last_error_message,
        last_error_log_path=last_error_log_path,
        active_range=active_range,
        service_name=lifecycle.service_name_for_book(paths.book_path),
        runner_lock_held=runner_lock_held,
        runner_status=runner_status,
        abrupt_stop_detected=abrupt_stop_detected,
        sample_status=sample_status,
        sample_chapters=sample_chapters,
        sample_export_complete=sample_export_complete,
        sample_bundle_paths=sample_bundle_paths,
    )


def export_book(book_path: Path | str) -> ExportResult:
    paths = store.WorkspacePaths.for_book(book_path)
    _connect_and_check(paths)
    load_style_guide(paths.style_path)
    with (
        closing(store.open_readonly(paths.db_path)) as conn,
        store.read_transaction(conn),
    ):
        meta = conn.execute("SELECT target_lang FROM book_meta WHERE id = 1").fetchone()
        if meta is None:
            raise ValueError("Book metadata row is missing; book is not prepared")
        target_lang = meta[0] or "ru"
        chapters = conn.execute(
            "SELECT translated_heading, final_prose FROM chapters "
            "WHERE final_prose IS NOT NULL ORDER BY chapter_num"
        ).fetchall()
        overrides = load_glossary_overrides(paths.overrides_path)
        glossary_rows = _read_effective_glossary(conn, overrides)

    txt_path = paths.output_txt_path(target_lang)
    atomic_write_text(txt_path, _render_book_text(chapters))
    atomic_write_text(paths.glossary_path, render_glossary_tsv(glossary_rows))
    return ExportResult(
        txt_path=txt_path,
        glossary_path=paths.glossary_path,
        chapter_count=len(chapters),
        glossary_entry_count=len(glossary_rows),
    )
