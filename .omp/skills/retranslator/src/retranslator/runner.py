import json
import logging
import shutil
import statistics
from collections.abc import Callable, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path

from retranslator import export, store
from retranslator.alignment import AlignmentInvariantError, align_chapter
from retranslator.constants import (
    CHAR_RATIO_MIN_CHAPTERS,
    CHAR_RATIO_WARN_HIGH,
    CHAR_RATIO_WARN_LOW,
    CHAR_RATIO_WINDOW_CHAPTERS,
    DEFAULT_INPUT_BUDGET_TOKENS,
    DEFAULT_OUTPUT_BUDGET_TOKENS,
    DRAFT_PRECEDING_PARAGRAPHS,
    MAX_STRUCTURAL_ATTEMPTS,
)
from retranslator.omp_client import OmpClient, WorkerError
from retranslator.prepare import prepare_book
from retranslator.translation import (
    DraftFormatError,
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

    def format_summary(self) -> str:
        lines = [f"Translated {self.chapters_translated} chapters: {self.book_path}",
                 f"Advisory diagnostics: {self.diagnostics_logged}"]
        if self.published:
            lines.extend([f"Published: {self.txt_path}", f"Glossary: {self.glossary_path}"])
        else:
            lines.append("Not published; committed work remains in book.db.")
        return "\n".join(lines)


def compute_char_ratio(
    source_texts: Sequence[str], target_texts: Sequence[str],
) -> float | None:
    source_chars = sum(len("".join(text.split())) for text in source_texts)
    if source_chars == 0:
        return None
    target_chars = sum(len("".join(text.split())) for text in target_texts)
    return target_chars / source_chars


def evaluate_char_ratio_diagnostic(
    conn, *, chapter_num: int, source_texts: Sequence[str],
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
        source = [text for (text,) in conn.execute(
            "SELECT text FROM source_paragraphs WHERE chapter_num = ? ORDER BY seq",
            (other_num,))]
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


def _load_source_paragraphs(conn, chapter_num: int) -> list[SourceParagraph]:
    return [
        SourceParagraph(seq, text, bool(scene))
        for seq, text, scene in conn.execute(
            "SELECT seq, text, is_scene_break FROM source_paragraphs "
            "WHERE chapter_num = ? ORDER BY seq",
            (chapter_num,),
        )
    ]


def translate_chapter(
    paths: store.WorkspacePaths, *, chapter_num: int, client: OmpClient,
    translation_model: str, cheap_model: str, target_lang: str, no_review: bool,
    sections: Sequence[Sequence[SourceParagraph]] | None = None,
) -> ChapterRunResult:
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        row = conn.execute("SELECT original_heading FROM chapters WHERE chapter_num = ?",
                           (chapter_num,)).fetchone()
        if row is None:
            raise ValueError(f"Chapter {chapter_num} does not exist")
        source = _load_source_paragraphs(conn, chapter_num)
    parts = list(sections) if sections is not None else [source]
    if not parts or any(not part for part in parts) or [p for part in parts for p in part] != source:
        raise ValueError("Sections must partition the chapter source in order")
    drafts: list[list[str]] = [[] for _ in parts]
    attempts = [0] * len(parts)
    heading = None
    retry_sections = set(range(len(parts)))
    stage = "draft"
    try:
        while True:
            assembled: list[str] = []
            for index, part in enumerate(parts):
                if index in retry_sections:
                    stage = "draft"
                    while True:
                        attempts[index] += 1
                        try:
                            drafted = draft_section(
                                client=client, model_selector=translation_model,
                                target_lang=target_lang, source_paragraphs=part,
                                original_heading=row[0] if index == 0 else None,
                                is_first_section=index == 0,
                                preceding_draft_paragraphs=assembled[-DRAFT_PRECEDING_PARAGRAPHS:],
                            )
                        except DraftFormatError:
                            if attempts[index] >= MAX_STRUCTURAL_ATTEMPTS:
                                raise
                        else:
                            break
                    drafts[index] = drafted.paragraphs
                    if index == 0:
                        heading = drafted.translated_heading
                assembled.extend(drafts[index])
            stage = "alignment"
            try:
                alignment = align_chapter(
                    client=client, model_selector=cheap_model,
                    source_paragraphs=source, target_paragraphs=assembled,
                )
            except AlignmentInvariantError as exc:
                offending = set(exc.offending_source_seqs)
                retry_sections = {index for index, part in enumerate(parts)
                                  if any(p.seq in offending for p in part)}
                if not retry_sections or any(
                        attempts[index] >= MAX_STRUCTURAL_ATTEMPTS for index in retry_sections):
                    raise
            else:
                break
    except (WorkerError, AlignmentInvariantError, DraftFormatError) as exc:
        log_path = exc.log_path if isinstance(exc, WorkerError) else None
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
            conn.execute(
                "UPDATE book_meta SET run_state = 'halted', last_error_stage = ?, "
                "last_error_message = ?, last_error_log_path = ? WHERE id = 1",
                (stage, str(exc), str(log_path) if log_path is not None else None),
            )
        raise RunnerHaltError(str(exc), stage=stage, log_path=log_path) from exc
    prose_json = json.dumps(assembled, ensure_ascii=False)
    alignment_json = alignment.model_dump_json()
    diagnostic: CharRatioDiagnostic | None = None
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE chapters SET draft_prose = ?, draft_alignment = ?, translated_heading = ?, "
            "translation_status = 'translated', proofread_status = 'pending', needs_regen = 0 "
            "WHERE chapter_num = ?", (prose_json, alignment_json, heading, chapter_num))
        if no_review:
            # Char-ratio diagnostics apply to final_prose commits only (never Tx 1 drafts).
            diagnostic = evaluate_char_ratio_diagnostic(
                conn, chapter_num=chapter_num,
                source_texts=[paragraph.text for paragraph in source],
                target_texts=assembled,
            )
            first_publication = conn.execute(
                "SELECT final_prose IS NULL FROM chapters WHERE chapter_num = ?",
                (chapter_num,)).fetchone()[0]
            conn.execute("UPDATE chapters SET final_prose = ?, final_alignment = ? "
                         "WHERE chapter_num = ?", (prose_json, alignment_json, chapter_num))
            conn.execute("DELETE FROM review_queue WHERE chapter_num = ?", (chapter_num,))
            if diagnostic is not None:
                conn.execute(
                    "INSERT INTO review_queue (chapter_num, para_seq, issue_type, severity, "
                    "source_stage, reason, status) "
                    "VALUES (?, NULL, 'char_ratio_outlier', 'advisory', 'diagnostic', ?, 'open')",
                    (chapter_num, diagnostic.reason),
                )
            conn.execute("UPDATE book_meta SET content_version = content_version + 1, "
                         "chapters_since_backup = chapters_since_backup + ? WHERE id = 1",
                         (first_publication,))
        conn.execute("UPDATE book_meta SET last_error_stage = NULL, last_error_message = NULL, "
                     "last_error_log_path = NULL WHERE id = 1")
        content_version = conn.execute(
            "SELECT content_version FROM book_meta WHERE id = 1").fetchone()[0]
    published = False
    if no_review:
        overrides_hash = store.compute_overrides_sha256(paths.overrides_path)
        try:
            export.export_book(paths.book_path)
        except OSError as exc:
            logger.warning(
                "Export skipped for locked or unwritable output %s (stale published_version): %s",
                paths.output_txt_path(target_lang), exc,
            )
        else:
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                conn.execute("UPDATE book_meta SET published_version = ?, overrides_sha256 = ? "
                             "WHERE id = 1", (content_version, overrides_hash))
            published = True
    return ChapterRunResult(chapter_num, heading, len(assembled), published, diagnostic)


def run_translation(
    book_path: Path | str, *, translation_model: str | None = None,
    cheap_model: str | None = None, target_lang: str | None = None,
    no_review: bool | None = None, client: OmpClient | None = None,
    sectioner: Callable[[Sequence[SourceParagraph]], Sequence[Sequence[SourceParagraph]]] | None = None,
    input_budget: int | None = None, output_budget: int | None = None,
) -> RunSummary:
    if input_budget is not None and input_budget <= 0:
        raise ValueError("input_budget must be greater than zero")
    if output_budget is not None and output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    paths = store.WorkspacePaths.for_book(book_path)
    if not paths.db_path.is_file():
        if not translation_model:
            raise ValueError("New books require --translation-model")
        prepare_book(paths.book_path, translation_model=translation_model,
                     cheap_model=cheap_model or translation_model, target_lang=target_lang or "ru",
                     no_review=bool(no_review),
                     input_budget=(
                         input_budget if input_budget is not None else DEFAULT_INPUT_BUDGET_TOKENS
                     ),
                     output_budget=(
                         output_budget if output_budget is not None else DEFAULT_OUTPUT_BUDGET_TOKENS
                     ))
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        meta = conn.execute("SELECT translation_model, cheap_model, target_lang, no_review, "
                            "input_budget, output_budget FROM book_meta WHERE id = 1").fetchone()
        if meta is None:
            raise ValueError("Book metadata row is missing; book is not prepared")
        translation_model = translation_model or meta[0]
        cheap_model = cheap_model or meta[1] or translation_model
        target_lang = target_lang if target_lang is not None else (meta[2] or "ru")
        no_review = bool(meta[3]) if no_review is None else no_review
        input_budget = input_budget if input_budget is not None else (
            meta[4] if meta[4] is not None else DEFAULT_INPUT_BUDGET_TOKENS
        )
        output_budget = output_budget if output_budget is not None else (
            meta[5] if meta[5] is not None else DEFAULT_OUTPUT_BUDGET_TOKENS
        )
        pending = [row[0] for row in conn.execute(
            "SELECT chapter_num FROM chapters WHERE origin != 'seed' "
            "AND (translation_status = 'pending' OR needs_regen = 1) ORDER BY chapter_num")]
    if not translation_model:
        raise ValueError("Translation requires --translation-model")
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute("UPDATE book_meta SET translation_model = ?, cheap_model = ?, target_lang = ?, "
                     "no_review = ?, input_budget = ?, output_budget = ?, "
                     "run_state = 'running' WHERE id = 1",
                     (translation_model, cheap_model, target_lang, int(no_review),
                      input_budget, output_budget))
    results: list[ChapterRunResult] = []
    owned_client = (OmpClient(logs_dir=paths.logs_dir, omp_exe=shutil.which("omp") or "omp")
                    if client is None else nullcontext(client))
    with owned_client as active_client:
        for chapter_num in pending:
            sections = None
            if sectioner is not None:
                with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
                    source = _load_source_paragraphs(conn, chapter_num)
                sections = sectioner(source)
            results.append(translate_chapter(
                paths, chapter_num=chapter_num, client=active_client,
                translation_model=translation_model, cheap_model=cheap_model,
                target_lang=target_lang, no_review=no_review, sections=sections))
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute("UPDATE book_meta SET run_state = 'idle' WHERE id = 1")
    published = bool(results) and results[-1].published
    return RunSummary(paths.book_path, len(results), published,
                      paths.output_txt_path(target_lang) if published else None,
                      paths.glossary_path if published else None,
                      sum(result.diagnostic is not None for result in results))
