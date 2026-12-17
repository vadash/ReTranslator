import json
import os
import re
import sqlite3
import subprocess
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from retranslator import export, glossary, lifecycle, store
from retranslator.constants import SECTION_KINDS

SAMPLE_MAX_CHAPTERS = 3

_SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
_NON_STORY_HEADING = re.compile(
    r"^(?:内容简介|內容簡介|synopsis|аннотация|目录|目錄|table of contents|contents|"
    r"оглавление|содержание|ps\s*[:：]|作者有话说|作者有話說|译者注|譯者注|"
    r"author['’]s note|t/n\s*[:：]|примечание переводчика|"
    r"上一章|下一章|返回目录|返回目錄|previous chapter|next chapter|back to contents|"
    r"请收藏本站|請收藏本站|最新章节|最新章節|求收藏|求推荐|求推薦|"
    r"vip\s*(?:章节|章節|chapter|下载)|(?:免费|免費)?(?:下载|下載)(?:本书|本書|全本)|"
    r"(?:subscribe|buy|download)\s+(?:vip|the full (?:book|novel))|"
    r"本书由|本書由|downloaded from\b|скачано с\b|https?://|www\.)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SampleBundleResult:
    sample_chapters: tuple[int, ...]
    original_path: Path
    translation_path: Path
    glossary_path: Path
    glossary_entry_count: int


@dataclass(frozen=True, slots=True)
class SamplePresentation:
    sample_chapters: tuple[int, ...]
    original_path: Path
    translation_path: Path
    glossary_path: Path
    target_lang: str
    excerpt: str
    key_terms: tuple[tuple[str, str], ...]
    usage_summary: str
    evaluation_prompt: str
    rebuilt_export: bool = False

    def format_presentation(self) -> str:
        chapters = ", ".join(str(num) for num in self.sample_chapters) or "(none)"
        terms = (
            "\n".join(f"  {source} -> {target}" for source, target in self.key_terms)
            or "  (none)"
        )
        lines = [
            f"Sample chapters: {chapters}",
            f"Original: {self.original_path}",
            f"Translation: {self.translation_path}",
            f"Glossary: {self.glossary_path}",
            f"Target language: {self.target_lang}",
            "",
            "Excerpt:",
            self.excerpt or "(empty)",
            "",
            "Key terms:",
            terms,
            "",
            f"Usage summary: {self.usage_summary}",
        ]
        if self.rebuilt_export:
            lines.append("Bundle export: rebuilt from sample/sample.db")
        lines.extend(["", "Evaluation prompt:", self.evaluation_prompt])
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_chapters": list(self.sample_chapters),
            "original_path": str(self.original_path),
            "translation_path": str(self.translation_path),
            "glossary_path": str(self.glossary_path),
            "target_lang": self.target_lang,
            "excerpt": self.excerpt,
            "key_terms": [[source, target] for source, target in self.key_terms],
            "usage_summary": self.usage_summary,
            "evaluation_prompt": self.evaluation_prompt,
            "rebuilt_export": self.rebuilt_export,
        }


@dataclass(frozen=True, slots=True)
class SampleApprovalResult:
    book_path: Path
    sample_status: str
    deleted_files: tuple[Path, ...]

    def format_summary(self) -> str:
        deleted = "\n".join(f"  {path}" for path in self.deleted_files) or "  (none)"
        return "\n".join(
            [
                f"Book: {self.book_path}",
                f"Sample status: {self.sample_status}",
                "Deleted sample files:",
                deleted,
            ]
        )


def _remove_sqlite_files(db_path: Path) -> list[Path]:
    candidates = [
        db_path,
        *(db_path.with_name(db_path.name + suffix) for suffix in _SQLITE_SIDECAR_SUFFIXES),
    ]
    removed: list[Path] = []
    for candidate in candidates:
        try:
            candidate.unlink()
        except FileNotFoundError:
            continue
        removed.append(candidate)
    return removed


def cleanup_sample_build_db(paths: store.WorkspacePaths) -> bool:
    return bool(_remove_sqlite_files(paths.sample_build_db))


def cleanup_sample_dbs(paths: store.WorkspacePaths) -> tuple[Path, ...]:
    removed = _remove_sqlite_files(paths.sample_db)
    removed.extend(_remove_sqlite_files(paths.sample_build_db))
    return tuple(removed)


def select_sample_chapters(
    conn: sqlite3.Connection,
    *,
    chapter_nums: Sequence[int] | None = None,
    limit: int = SAMPLE_MAX_CHAPTERS,
) -> list[int]:
    if isinstance(limit, bool) or limit <= 0:
        return []
    allowed = set(chapter_nums) if chapter_nums is not None else None
    rows = conn.execute(
        "SELECT chapter_num, section_kind, original_heading FROM chapters "
        "WHERE origin != 'seed' AND translation_status = 'pending' AND final_prose IS NULL "
        "ORDER BY chapter_num"
    ).fetchall()
    selected: list[int] = []
    for chapter_num, section_kind, heading in rows:
        number = int(chapter_num)
        if allowed is not None and number not in allowed:
            continue
        if str(section_kind) not in SECTION_KINDS:
            continue
        if heading is not None and _NON_STORY_HEADING.match(str(heading).strip()):
            continue
        selected.append(number)
        if len(selected) >= limit:
            break
    return selected


def _chapter_list_from_json(raw: str | None) -> list[int]:
    if raw is None:
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("sample_chapters_json is not valid JSON") from exc
    if not isinstance(parsed, list):
        raise TypeError("sample_chapters_json must contain a JSON list")
    chapters: list[int] = []
    for item in parsed:
        if isinstance(item, bool) or not isinstance(item, int):
            raise TypeError("sample_chapters_json must contain integer chapter numbers")
        if item < 1:
            raise ValueError("sample_chapters_json chapter numbers must be positive")
        if item not in chapters:
            chapters.append(item)
    return chapters


def _render_chapter_blocks(blocks: Sequence[tuple[str | None, str]]) -> str:
    chunks: list[str] = []
    for heading, body in blocks:
        parts: list[str] = []
        if heading:
            parts.append(heading)
        if body:
            parts.append(body)
        chunks.append("\n\n".join(parts))
    if not chunks:
        return ""
    return "\n\n".join(chunks) + "\n"


def _original_chapter_block(
    conn: sqlite3.Connection, chapter_num: int
) -> tuple[str | None, str]:
    row = conn.execute(
        "SELECT original_heading FROM chapters WHERE chapter_num = ?", (chapter_num,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Chapter {chapter_num} does not exist in sample database")
    paragraphs = [
        str(text)
        for (text,) in conn.execute(
            "SELECT text FROM source_paragraphs WHERE chapter_num = ? ORDER BY seq",
            (chapter_num,),
        )
    ]
    heading = str(row[0]) if row[0] not in (None, "") else None
    return heading, "\n\n".join(paragraphs)


def _translated_chapter_block(
    conn: sqlite3.Connection, chapter_num: int
) -> tuple[str | None, str]:
    row = conn.execute(
        "SELECT translated_heading, final_prose, draft_prose FROM chapters "
        "WHERE chapter_num = ?",
        (chapter_num,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Chapter {chapter_num} does not exist in sample database")
    prose = row[1] if row[1] is not None else row[2]
    if prose is None:
        raise ValueError(f"Chapter {chapter_num} has no translated prose in sample database")
    heading = str(row[0]) if row[0] not in (None, "") else None
    return heading, export._decode_prose(str(prose))


def _relevant_glossary_rows(
    conn: sqlite3.Connection,
    *,
    sample_chapters: Sequence[int],
    source_text: str,
    overrides: Sequence[export.GlossaryRow],
) -> list[export.GlossaryRow]:
    chapter_set = set(sample_chapters)
    glossary_rows = conn.execute(
        "SELECT entity_id, source, target, type, COALESCE(notes, ''), first_seen_chapter "
        "FROM glossary ORDER BY entity_id"
    ).fetchall()
    alias_rows = conn.execute(
        "SELECT ga.entity_id, ga.source_alias, ga.target_alias, COALESCE(g.type, 'other') "
        "FROM glossary_aliases ga "
        "LEFT JOIN glossary g ON g.entity_id = ga.entity_id "
        "ORDER BY ga.alias_id"
    ).fetchall()
    candidates = [str(row[1]) for row in glossary_rows]
    candidates.extend(str(row[1]) for row in alias_rows)
    candidates.extend(row.source for row in overrides)
    matched = set(glossary.match_terms_in_text(source_text, candidates))

    relevant_entities: set[int] = set()
    for entity_id, source, first_seen in (
        (row[0], str(row[1]), row[5]) for row in glossary_rows
    ):
        if first_seen in chapter_set or source.strip() in matched:
            relevant_entities.add(int(entity_id))
    for entity_id, source_alias in ((row[0], str(row[1])) for row in alias_rows):
        if entity_id is not None and source_alias.strip() in matched:
            relevant_entities.add(int(entity_id))

    entries: dict[str, tuple[export.GlossaryRow, bool]] = {}
    for entity_id, source, target, entity_type, notes in (
        (row[0], str(row[1]), str(row[2]), str(row[3]), str(row[4]))
        for row in glossary_rows
    ):
        row = export.GlossaryRow(source, target, entity_type, notes)
        key = export.normalize_source_key(source)
        entries.setdefault(key, (row, int(entity_id) in relevant_entities))
    for entity_id, source_alias, target_alias, entity_type in (
        (row[0], str(row[1]), str(row[2]), str(row[3])) for row in alias_rows
    ):
        row = export.GlossaryRow(source_alias, target_alias, entity_type, "")
        key = export.normalize_source_key(source_alias)
        relevant = (
            entity_id is not None and int(entity_id) in relevant_entities
        ) or source_alias.strip() in matched
        entries.setdefault(key, (row, relevant))
    for override in overrides:
        key = export.normalize_source_key(override.source)
        existing = entries.get(key)
        if (existing is not None and existing[1]) or override.source.strip() in matched:
            entries[key] = (override, True)
        elif existing is not None:
            entries[key] = (override, False)
    rows = [row for row, relevant in entries.values() if relevant]
    return sorted(rows, key=lambda row: (export.normalize_source_key(row.source), row.source))


def _render_sample_glossary(rows: Sequence[export.GlossaryRow]) -> str:
    lines = ["source\ttarget\ttype\tnotes"]
    lines.extend(
        "\t".join(
            export._sanitize_tsv_cell(cell)
            for cell in (row.source, row.target, row.entity_type, row.notes)
        )
        for row in rows
    )
    return "\n".join(lines) + "\n"


def export_sample_bundle(
    paths: store.WorkspacePaths,
    sample_chapters: Sequence[int],
) -> SampleBundleResult:
    if not paths.sample_db.is_file():
        raise FileNotFoundError(f"Sample database not found: {paths.sample_db}")
    chapters = [int(num) for num in sample_chapters]
    with (
        closing(store.open_readonly(paths.sample_db)) as conn,
        store.read_transaction(conn),
    ):
        original_blocks = [_original_chapter_block(conn, num) for num in chapters]
        translation_blocks = [_translated_chapter_block(conn, num) for num in chapters]
        source_text = "\n".join(
            text
            for heading, body in original_blocks
            for text in ([heading] if heading is not None else []) + [body]
        )
        overrides = export.load_glossary_overrides(paths.overrides_path)
        glossary_rows = _relevant_glossary_rows(
            conn,
            sample_chapters=chapters,
            source_text=source_text,
            overrides=overrides,
        )
    lifecycle.atomic_write_bytes(
        paths.sample_original_path,
        _render_chapter_blocks(original_blocks).encode("utf-8"),
    )
    lifecycle.atomic_write_bytes(
        paths.sample_translation_path,
        _render_chapter_blocks(translation_blocks).encode("utf-8"),
    )
    lifecycle.atomic_write_bytes(
        paths.sample_glossary_path,
        _render_sample_glossary(glossary_rows).encode("utf-8"),
    )
    return SampleBundleResult(
        sample_chapters=tuple(chapters),
        original_path=paths.sample_original_path,
        translation_path=paths.sample_translation_path,
        glossary_path=paths.sample_glossary_path,
        glossary_entry_count=len(glossary_rows),
    )


def build_q69_evaluation_prompt(
    target_lang: str,
    *,
    original_filename: str = "original.txt",
    translation_filename: str = "translation.txt",
    glossary_filename: str = "glossary.tsv",
) -> str:
    language = target_lang.strip().lower().replace("_", "-").split("-", 1)[0]
    if language == "ru":
        return (
            "Ты независимый рецензент литературного перевода. Оцени образец перевода.\n\n"
            "Файлы:\n"
            f"- Оригинал: {original_filename}\n"
            f"- Перевод: {translation_filename}\n"
            f"- Глоссарий (TSV: source, target, type, notes): {glossary_filename}\n\n"
            "Сравни оригинал и перевод по главам, одну главу за другой. Для каждого "
            "замечания цитируй исходный фрагмент и соответствующий фрагмент перевода "
            "дословно. Чётко разделяй фактические ошибки (искажение смысла, пропуски, "
            "добавления, ошибки в именах, терминах, формах обращения) и стилистические "
            "предпочтения (ритм, регистр, порядок слов, благозвучие). Не переписывай "
            "весь образец: давай только точечные замечания с цитатами.\n\n"
            "В конце выведи два готовых к повторному использованию блока обновлений:\n"
            "1. glossary-overrides.tsv — строки в формате "
            "`source\\ttarget\\ttype\\tnotes` для терминов и имён, которые нужно "
            "исправить или добавить.\n"
            "2. style.md — конкретные правила стиля для style.md, пригодные для "
            "следующих глав.\n"
        )
    language_line = (
        ""
        if language == "en"
        else f"Target language: {target_lang.strip()}. Write the entire evaluation and "
        f"style.md rules in {target_lang.strip()}.\n\n"
    )
    return (
        "You are an independent literary translation reviewer. Evaluate the translation "
        "sample.\n\n"
        f"{language_line}"
        "Files:\n"
        f"- Original: {original_filename}\n"
        f"- Translation: {translation_filename}\n"
        f"- Glossary (TSV: source, target, type, notes): {glossary_filename}\n\n"
        "Compare the original and translation chapter by chapter, one chapter at a time. "
        "For each finding, quote the original passage and the corresponding translated "
        "passage verbatim. Clearly separate factual/adequacy errors (meaning changes, "
        "omissions, additions, wrong names, terms, or forms of address) from stylistic "
        "preferences (rhythm, register, word order, readability). Do not rewrite the "
        "entire sample: provide targeted comments with quotes.\n\n"
        "Finish with two reusable update blocks:\n"
        "1. glossary-overrides.tsv — rows in `source\\ttarget\\ttype\\tnotes` format for "
        "terms and names that need corrections or additions.\n"
        "2. style.md — concrete style rules for style.md that apply to later chapters.\n"
    )


def _build_excerpt(translation_text: str, *, max_chars: int = 500) -> str:
    paragraphs = [part.strip() for part in translation_text.split("\n\n") if part.strip()]
    chosen: list[str] = []
    total = 0
    for paragraph in paragraphs:
        if chosen and total + len(paragraph) + 2 > max_chars:
            break
        chosen.append(paragraph)
        total += len(paragraph) + (2 if len(chosen) > 1 else 0)
    excerpt = "\n\n".join(chosen)
    if len(excerpt) > max_chars:
        excerpt = excerpt[:max_chars].rstrip() + "…"
    return excerpt


def _collect_sample_usage(
    paths: store.WorkspacePaths, sample_chapters: Sequence[int]
) -> tuple[str, str]:
    with (
        closing(store.open_readonly(paths.sample_db)) as conn,
        store.read_transaction(conn),
    ):
        meta = conn.execute(
            "SELECT target_lang, translation_model, editor_model FROM book_meta WHERE id = 1"
        ).fetchone()
        target_lang = str(meta[0]) if meta is not None and meta[0] else "ru"
        translation_model = str(meta[1]) if meta is not None and meta[1] else "(unset)"
        editor_model = str(meta[2]) if meta is not None and meta[2] else "(unset)"
        placeholders = ", ".join("?" for _ in sample_chapters)
        params = tuple(int(num) for num in sample_chapters)
        chapter_rows = conn.execute(
            "SELECT chapter_num, final_prose, draft_prose, proofread_status FROM chapters "
            f"WHERE chapter_num IN ({placeholders}) ORDER BY chapter_num",
            params,
        ).fetchall()
        translated = sum(1 for row in chapter_rows if row[1] is not None)
        proofread = sum(1 for row in chapter_rows if row[3] == "completed")
        target_chars = 0
        for row in chapter_rows:
            prose = row[1] if row[1] is not None else row[2]
            if prose is not None:
                target_chars += len(export._decode_prose(str(prose)))
        source_row = conn.execute(
            f"SELECT COALESCE(SUM(length(text)), 0) FROM source_paragraphs "
            f"WHERE chapter_num IN ({placeholders})",
            params,
        ).fetchone()
        source_chars = int(source_row[0]) if source_row is not None else 0
        calibration = {
            str(role): (int(count), int(tokens))
            for role, count, tokens in conn.execute(
                "SELECT role, COUNT(*), COALESCE(SUM(reported_output_tokens), 0) "
                "FROM section_calibration GROUP BY role"
            )
        }
    draft_samples, draft_tokens = calibration.get("draft", (0, 0))
    edit_samples, edit_tokens = calibration.get("edit", (0, 0))
    usage_summary = (
        f"sample_chapters={len(sample_chapters)}; translated={translated}; "
        f"proofread={proofread}; source_chars={source_chars}; target_chars={target_chars}; "
        f"draft_tokens={draft_tokens} (samples={draft_samples}); "
        f"edit_tokens={edit_tokens} (samples={edit_samples}); "
        f"translation_model={translation_model}; editor_model={editor_model}"
    )
    return target_lang, usage_summary


def _build_presentation(
    paths: store.WorkspacePaths,
    sample_chapters: Sequence[int],
    *,
    rebuilt_export: bool,
) -> SamplePresentation:
    chapters = tuple(int(num) for num in sample_chapters)
    target_lang, usage_summary = _collect_sample_usage(paths, chapters)
    translation_text = paths.sample_translation_path.read_text(encoding="utf-8")
    glossary_rows = export.parse_glossary_tsv(paths.sample_glossary_path)
    key_terms = tuple((row.source, row.target) for row in glossary_rows)
    return SamplePresentation(
        sample_chapters=chapters,
        original_path=paths.sample_original_path,
        translation_path=paths.sample_translation_path,
        glossary_path=paths.sample_glossary_path,
        target_lang=target_lang,
        excerpt=_build_excerpt(translation_text),
        key_terms=key_terms,
        usage_summary=usage_summary,
        evaluation_prompt=build_q69_evaluation_prompt(target_lang),
        rebuilt_export=rebuilt_export,
    )


def ensure_sample_export(
    paths: store.WorkspacePaths,
    conn: sqlite3.Connection,
) -> SamplePresentation:
    meta = conn.execute(
        "SELECT sample_status, sample_export_complete, sample_chapters_json "
        "FROM book_meta WHERE id = 1"
    ).fetchone()
    if meta is None:
        raise ValueError("Book metadata row is missing; book is not prepared")
    status = str(meta[0])
    export_complete = bool(meta[1])
    chapters = _chapter_list_from_json(meta[2])
    if status != "pending":
        raise ValueError(f"Sample status is {status!r}; expected 'pending'")
    if not chapters:
        raise ValueError("No sample chapters saved in book_meta")
    if not paths.sample_db.is_file():
        raise ValueError(f"Sample database not found: {paths.sample_db}")
    bundle_paths = (
        paths.sample_original_path,
        paths.sample_translation_path,
        paths.sample_glossary_path,
    )
    rebuilt = False
    if not export_complete or not all(path.is_file() for path in bundle_paths):
        export_sample_bundle(paths, chapters)
        with store.write_transaction(conn):
            conn.execute("UPDATE book_meta SET sample_export_complete = 1 WHERE id = 1")
        rebuilt = True
    return _build_presentation(paths, chapters, rebuilt_export=rebuilt)


def generate_sample_locked(
    paths: store.WorkspacePaths,
    conn: sqlite3.Connection,
    *,
    chapter_nums: Sequence[int],
    run_sample_chapters_fn: Callable[[store.WorkspacePaths, list[int]], None],
) -> SamplePresentation:
    chapters = _chapter_list_from_json(json.dumps([int(num) for num in chapter_nums]))
    if not chapters:
        raise ValueError("No sample chapters selected")
    with store.write_transaction(conn):
        exists = conn.execute("SELECT 1 FROM book_meta WHERE id = 1").fetchone()
        if exists is None:
            raise ValueError("Book metadata row is missing; book is not prepared")
        conn.execute(
            "UPDATE book_meta SET sample_chapters_json = ? WHERE id = 1",
            (json.dumps(chapters),),
        )
    cleanup_sample_build_db(paths)
    paths.sample_dir.mkdir(parents=True, exist_ok=True)
    destination = sqlite3.connect(paths.sample_build_db, autocommit=True)
    try:
        conn.backup(destination)
    finally:
        destination.close()
    run_sample_chapters_fn(paths, list(chapters))
    if not paths.sample_build_db.is_file():
        raise FileNotFoundError(f"Sample build database not found: {paths.sample_build_db}")
    # Clear export completeness before replacing an existing pending sample.db so a crash
    # between os.replace and the post-promotion commit still forces bundle rebuild on resume.
    with store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET sample_export_complete = 0 "
            "WHERE id = 1 AND sample_status = 'pending'"
        )
    os.replace(paths.sample_build_db, paths.sample_db)
    with store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET sample_status = 'pending', sample_export_complete = 0 "
            "WHERE id = 1"
        )
    export_sample_bundle(paths, chapters)
    with store.write_transaction(conn):
        conn.execute("UPDATE book_meta SET sample_export_complete = 1 WHERE id = 1")
    return _build_presentation(paths, chapters, rebuilt_export=False)


def _apply_setting_overrides(
    conn: sqlite3.Connection,
    *,
    translation_model: str | None,
    editor_model: str | None,
    cheap_model: str | None,
    target_lang: str | None,
    no_review: bool | None,
    input_budget: int | None,
    output_budget: int | None,
    editor_input_budget: int | None,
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
    for column, value in (
        ("input_budget", input_budget),
        ("output_budget", output_budget),
        ("editor_input_budget", editor_input_budget),
    ):
        if value is not None:
            if value <= 0:
                raise ValueError(f"{column} must be greater than zero")
            assignments.append(f"{column} = ?")
            values.append(value)
    if not assignments:
        return
    conn.execute(
        f"UPDATE book_meta SET {', '.join(assignments)} WHERE id = 1",
        tuple(values),
    )


def approve_sample(book_path: Path | str) -> SampleApprovalResult:
    paths = store.WorkspacePaths.for_book(book_path)
    if not paths.db_path.is_file():
        raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
    with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
        with (
            closing(store.open_writer(paths.db_path)) as conn,
            store.write_transaction(conn),
        ):
            cursor = conn.execute(
                "UPDATE book_meta SET sample_status = 'approved', "
                "sample_export_complete = 0 WHERE id = 1"
            )
            if cursor.rowcount != 1:
                raise ValueError("Book metadata row is missing; book is not prepared")
        deleted = cleanup_sample_dbs(paths)
    return SampleApprovalResult(
        book_path=paths.book_path,
        sample_status="approved",
        deleted_files=deleted,
    )


def reject_sample(
    book_path: Path | str,
    *,
    translation_model: str | None = None,
    editor_model: str | None = None,
    cheap_model: str | None = None,
    target_lang: str | None = None,
    no_review: bool | None = None,
    input_budget: int | None = None,
    output_budget: int | None = None,
    editor_input_budget: int | None = None,
    worker_runner: Callable[..., subprocess.CompletedProcess[bytes]] | None = None,
) -> SamplePresentation:
    paths = store.WorkspacePaths.for_book(book_path)
    if not paths.db_path.is_file():
        raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
    with (
        lifecycle.RunnerLock(paths.lock_path, paths.status_path),
        closing(store.open_writer(paths.db_path)) as conn,
    ):
        row = conn.execute(
            "SELECT sample_chapters_json, sample_status FROM book_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            raise ValueError("Book metadata row is missing; book is not prepared")
        status = str(row[1])
        if status == "approved":
            raise ValueError("Sample is already approved; cannot reject an approved sample")
        chapters = _chapter_list_from_json(row[0])
        if not chapters:
            raise ValueError(
                "No sample chapters saved in book_meta; generate a sample before rejection"
            )
        if status != "pending":
            raise ValueError(f"Sample status is {status!r}; expected 'pending'")
        if (
            translation_model is not None
            or editor_model is not None
            or cheap_model is not None
            or target_lang is not None
            or no_review is not None
            or input_budget is not None
            or output_budget is not None
            or editor_input_budget is not None
        ):
            with store.write_transaction(conn):
                _apply_setting_overrides(
                    conn,
                    translation_model=translation_model,
                    editor_model=editor_model,
                    cheap_model=cheap_model,
                    target_lang=target_lang,
                    no_review=no_review,
                    input_budget=input_budget,
                    output_budget=output_budget,
                    editor_input_budget=editor_input_budget,
                )

        def run_sample(workspace_paths: store.WorkspacePaths, selected: list[int]) -> None:
            from retranslator import runner

            runner.run_sample_chapters_in_db(
                workspace_paths,
                workspace_paths.sample_build_db,
                selected,
                worker_runner=worker_runner,
            )

        return generate_sample_locked(
            paths,
            conn,
            chapter_nums=chapters,
            run_sample_chapters_fn=run_sample,
        )


def show_sample(book_path: Path | str) -> SamplePresentation:
    paths = store.WorkspacePaths.for_book(book_path)
    if not paths.db_path.is_file():
        raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
    with (
        lifecycle.RunnerLock(paths.lock_path, paths.status_path),
        closing(store.open_writer(paths.db_path)) as conn,
    ):
        cleanup_sample_build_db(paths)
        return ensure_sample_export(paths, conn)
