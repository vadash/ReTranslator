import json
import os
import tempfile
import unicodedata
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass, fields
from pathlib import Path

from retranslator import store
from retranslator.constants import ENTITY_TYPES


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

    def to_dict(self) -> dict[str, object]:
        result: dict[str, object] = {}
        for field in fields(self):
            value = getattr(self, field.name)
            result[field.name] = str(value) if isinstance(value, Path) else value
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
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ExportResult:
    txt_path: Path
    glossary_path: Path
    chapter_count: int
    glossary_entry_count: int


def atomic_write_text(dest: Path, content: str) -> None:
    destination = Path(dest)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent
    )
    temp_path = Path(temp_name)
    try:
        try:
            stream = os.fdopen(fd, "w", encoding="utf-8", newline="")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise


def _normalize_source_key(source: str) -> str:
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


def load_glossary_overrides(overrides_path: Path) -> list[GlossaryRow]:
    path = Path(overrides_path)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return []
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
            raise OverridesValidationError(
                path, line_num, "source column must not be empty"
            )
        if not target:
            raise OverridesValidationError(
                path, line_num, "target column must not be empty"
            )
        if not entity_type:
            entity_type = "other"
        if entity_type not in ENTITY_TYPES:
            raise OverridesValidationError(
                path,
                line_num,
                f"unknown entity type {entity_type!r}; "
                f"expected one of {', '.join(ENTITY_TYPES)}",
            )
        row = GlossaryRow(source, target, entity_type, notes)
        key = _normalize_source_key(source)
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


def _connect_and_check(paths: store.WorkspacePaths):
    if not paths.db_path.is_file():
        raise FileNotFoundError(
            f"Prepared workspace database not found: {paths.db_path}"
        )


def _read_effective_glossary(
    conn, overrides: Sequence[GlossaryRow]
) -> list[GlossaryRow]:
    entries: dict[str, GlossaryRow] = {}
    for source, target, entity_type, notes in conn.execute(
        "SELECT source, target, type, COALESCE(notes, '') "
        "FROM glossary ORDER BY entity_id"
    ):
        key = _normalize_source_key(source)
        entries.setdefault(key, GlossaryRow(source, target, entity_type, notes or ""))
    for source, target, entity_type in conn.execute(
        "SELECT ga.source_alias, ga.target_alias, COALESCE(g.type, 'other') "
        "FROM glossary_aliases ga "
        "LEFT JOIN glossary g ON g.entity_id = ga.entity_id "
        "ORDER BY ga.alias_id"
    ):
        key = _normalize_source_key(source)
        entries.setdefault(
            key, GlossaryRow(source, target, entity_type or "other", "")
        )
    for row in overrides:
        entries[_normalize_source_key(row.source)] = row
    return sorted(
        entries.values(),
        key=lambda row: (_normalize_source_key(row.source), row.source),
    )


def _sanitize_tsv_cell(value: str) -> str:
    return value.replace("\t", " ").replace("\r", " ").replace("\n", " ")


def _render_glossary_text(rows: Sequence[GlossaryRow]) -> str:
    lines = [
        "\t".join(
            _sanitize_tsv_cell(cell)
            for cell in (row.source, row.target, row.entity_type, row.notes)
        )
        for row in rows
    ]
    return "\n".join(lines) + ("\n" if lines else "")


def _parse_prose_json_list(raw: str) -> list[str] | None:
    stripped = raw.lstrip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            return parsed
    return None


def decode_prose_paragraphs(raw: str) -> list[str]:
    parsed = _parse_prose_json_list(raw)
    if parsed is not None:
        return parsed
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return [line.strip() for line in lines if line.strip()]


def _decode_prose(raw: str) -> str:
    parsed = _parse_prose_json_list(raw)
    if parsed is not None:
        return "\n\n".join(parsed)
    return raw


def _render_book_text(chapters: Sequence[tuple[str | None, str]]) -> str:
    chunks: list[str] = []
    for heading, raw_prose in chapters:
        parts: list[str] = []
        if heading:
            parts.append(heading)
        parts.append(_decode_prose(raw_prose))
        chunks.append("\n\n".join(parts))
    if not chunks:
        return ""
    return "\n\n".join(chunks) + "\n"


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
            "last_error_log_path FROM book_meta WHERE id = 1"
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
    ) = meta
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
    )


def export_book(book_path: Path | str) -> ExportResult:
    paths = store.WorkspacePaths.for_book(book_path)
    _connect_and_check(paths)
    with (
        closing(store.open_readonly(paths.db_path)) as conn,
        store.read_transaction(conn),
    ):
        meta = conn.execute(
            "SELECT target_lang FROM book_meta WHERE id = 1"
        ).fetchone()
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
    atomic_write_text(paths.glossary_path, _render_glossary_text(glossary_rows))
    return ExportResult(
        txt_path=txt_path,
        glossary_path=paths.glossary_path,
        chapter_count=len(chapters),
        glossary_entry_count=len(glossary_rows),
    )
