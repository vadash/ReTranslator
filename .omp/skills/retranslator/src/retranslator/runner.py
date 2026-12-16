import json
import logging
import shutil
import sqlite3
import statistics
from collections.abc import Callable, Sequence
from contextlib import closing, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from retranslator import context, export, glossary, store
from retranslator.alignment import (
    AlignmentInvariantError,
    SectionAlignmentSlice,
    align_chapter,
)
from retranslator.constants import (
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
)
from retranslator.contracts import AlignmentOut, MemoryOut
from retranslator.memory import (
    SectionMemorySlice,
    extract_chapter_memory,
)
from retranslator.omp_client import OmpClient, WorkerError, WorkerTruncationError
from retranslator.prepare import prepare_book
from retranslator.proofreading import (
    ProofreadFormatError,
    plan_edit_sections,
    proofread_section,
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

    def format_summary(self) -> str:
        lines = [
            f"Translated {self.chapters_translated} chapters: {self.book_path}",
            f"Advisory diagnostics: {self.diagnostics_logged}",
        ]
        if self.published:
            lines.extend([f"Published: {self.txt_path}", f"Glossary: {self.glossary_path}"])
        else:
            lines.append("Not published; committed work remains in book.db.")
        return "\n".join(lines)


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


def _load_source_paragraphs(conn: sqlite3.Connection, chapter_num: int) -> list[SourceParagraph]:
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


@dataclass(frozen=True, slots=True)
class _ChapterLogContext:
    paths: store.WorkspacePaths
    chapter_num: int | None
    active_range: str | None

    def log(
        self,
        *,
        stage: str,
        outcome: str,
        message: str,
        reason: str | None = None,
        attempt: int | None = None,
        **details: object,
    ) -> None:
        record = {
            "timestamp": datetime.now(UTC).isoformat(),
            "book_slug": self.paths.book_path.stem,
            "active_range": self.active_range,
            "chapter_num": self.chapter_num,
            "stage": stage,
            "outcome": outcome,
            "attempt": attempt,
            "reason": reason,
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


def _log_override_pause(
    paths: store.WorkspacePaths,
    *,
    chapter_num: int | None,
    exc: export.OverridesValidationError,
) -> None:
    prefix = f"chapter {chapter_num}" if chapter_num is not None else "run"
    _ChapterLogContext(paths, chapter_num, None).log(
        stage="overrides",
        outcome="paused",
        reason=str(exc),
        message=f"{prefix}: paused on invalid overrides/style: {exc}",
        error_path=str(exc.path),
        error_line=exc.line_num,
    )


def _halt_chapter(
    log_context: _ChapterLogContext,
    paths: store.WorkspacePaths,
    *,
    stage: str,
    exc: BaseException,
) -> None:
    log_path = exc.log_path if isinstance(exc, WorkerError) else None
    log_context.log(
        stage=stage,
        outcome="halted",
        reason=str(exc),
        message=f"chapter {log_context.chapter_num}: halted at stage {stage}: {exc}",
        error_log_path=str(log_path) if log_path is not None else None,
    )
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET run_state = 'halted', last_error_stage = ?, "
            "last_error_message = ?, last_error_log_path = ? WHERE id = 1",
            (stage, str(exc), str(log_path) if log_path is not None else None),
        )


def _publish_chapter(
    paths: store.WorkspacePaths,
    *,
    log_context: _ChapterLogContext,
    target_lang: str,
    content_version: int,
) -> bool:
    overrides_hash = store.compute_overrides_sha256(paths.overrides_path)
    try:
        export.export_book(paths.book_path)
    except OSError as exc:
        logger.warning(
            "Export skipped for locked or unwritable output %s (stale published_version): %s",
            paths.output_txt_path(target_lang),
            exc,
        )
        log_context.log(
            stage="export",
            outcome="stale_output",
            reason=str(exc),
            message=(
                f"chapter {log_context.chapter_num}: export skipped for locked or unwritable output"
            ),
        )
        return False
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET published_version = ?, overrides_sha256 = ? WHERE id = 1",
            (content_version, overrides_hash),
        )
    log_context.log(
        stage="export",
        outcome="published",
        message=(
            f"chapter {log_context.chapter_num}: published output "
            f"(published_version={content_version})"
        ),
        published_version=content_version,
    )
    return True


def _load_memory_glossary_hints(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
) -> tuple[list[tuple[str, str, str]], list[tuple[str, str]]]:
    terms = [
        (str(source), str(target), str(entity_type))
        for source, target, entity_type in conn.execute(
            "SELECT source, target, type FROM glossary "
            "WHERE origin = 'seed' OR origin_chapter_num IS NULL OR origin_chapter_num < ? "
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
    log_context: _ChapterLogContext,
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
    sections: Sequence[_LiveSection],
    offending_source_seqs: set[int],
) -> set[int]:
    indices: set[int] = set()
    offset = 0
    for index, section in enumerate(sections):
        end = offset + len(section.part)
        if not offending_source_seqs.isdisjoint(range(offset + 1, end + 1)):
            indices.add(index)
        offset = end
    return indices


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
) -> ChapterRunResult:
    if output_budget is not None and output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if editor_input_budget is not None and editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    if memory_input_budget <= 0:
        raise ValueError("memory_input_budget must be greater than zero")
    editor_model = editor_model or translation_model
    try:
        overlays = glossary.load_user_overlays(paths)
    except export.OverridesValidationError as exc:
        _log_override_pause(paths, chapter_num=chapter_num, exc=exc)
        raise
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        row = conn.execute(
            "SELECT original_heading, translation_status, needs_regen, proofread_status, "
            "draft_prose, draft_alignment, translated_heading FROM chapters "
            "WHERE chapter_num = ?",
            (chapter_num,),
        ).fetchone()
        if row is None:
            raise ValueError(f"Chapter {chapter_num} does not exist")
        source = _load_source_paragraphs(conn, chapter_num)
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
        existing_terms, existing_aliases = _load_memory_glossary_hints(
            conn, chapter_num=chapter_num
        )
    if output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    log_context = _ChapterLogContext(paths, chapter_num, active_range)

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
                    offending = set(exc.offending_source_seqs)
                    retry_indices = _offending_section_indices(live_sections, offending)
                    if not retry_indices or any(
                        live_sections[index].attempts >= MAX_STRUCTURAL_ATTEMPTS
                        for index in retry_indices
                    ):
                        raise
                    for index in retry_indices:
                        live_sections[index].draft = None
                        live_sections[index].output_tokens = None
                    log_context.log(
                        stage="alignment",
                        outcome="retry",
                        reason=str(exc),
                        attempt=live_sections[min(retry_indices)].attempts,
                        message=(
                            f"chapter {chapter_num}: alignment invariant failure; retrying "
                            f"{len(retry_indices)} offending section(s)"
                        ),
                        retry_section_count=len(retry_indices),
                    )
                else:
                    break
            if no_review:
                stage = "memory"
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
            _halt_chapter(log_context, paths, stage=stage, exc=exc)
            raise RunnerHaltError(
                str(exc),
                stage=stage,
                log_path=exc.log_path if isinstance(exc, WorkerError) else None,
            ) from exc
        prose_json = json.dumps(assembled, ensure_ascii=False)
        alignment_json = alignment.model_dump_json()
        if no_review:
            diagnostic = None
            with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
                conn.execute(
                    "UPDATE chapters SET draft_prose = ?, draft_alignment = ?, "
                    "translated_heading = ?, translation_status = 'translated', "
                    "proofread_status = 'pending', needs_regen = 0 WHERE chapter_num = ?",
                    (prose_json, alignment_json, heading, chapter_num),
                )
                for section in live_sections:
                    source_units = estimate_paragraphs_units(section.part)
                    if (
                        source_units <= 0
                        or section.output_tokens is None
                        or section.output_tokens <= 0
                    ):
                        continue
                    store.record_calibration_sample(
                        conn,
                        model_id=translation_model,
                        role="draft",
                        source_units=source_units,
                        reported_output_tokens=section.output_tokens,
                    )
                # Char-ratio diagnostics apply to final_prose commits only (never Tx 1 drafts).
                diagnostic = evaluate_char_ratio_diagnostic(
                    conn,
                    chapter_num=chapter_num,
                    source_texts=[paragraph.text for paragraph in source],
                    target_texts=assembled,
                )
                first_publication = conn.execute(
                    "SELECT final_prose IS NULL FROM chapters WHERE chapter_num = ?",
                    (chapter_num,),
                ).fetchone()[0]
                conn.execute(
                    "UPDATE chapters SET final_prose = ?, final_alignment = ? "
                    "WHERE chapter_num = ?",
                    (prose_json, alignment_json, chapter_num),
                )
                assert extracted_memory is not None
                glossary.apply_chapter_memory_replacement(
                    conn,
                    chapter_num=chapter_num,
                    memory=extracted_memory,
                )
                if diagnostic is not None:
                    conn.execute(
                        "INSERT INTO review_queue (chapter_num, para_seq, issue_type, severity, "
                        "source_stage, reason, status) "
                        "VALUES (?, NULL, 'char_ratio_outlier', 'advisory', 'diagnostic', ?, "
                        "'open')",
                        (chapter_num, diagnostic.reason),
                    )
                conn.execute(
                    "UPDATE book_meta SET content_version = content_version + 1, "
                    "chapters_since_backup = chapters_since_backup + ?, "
                    "last_error_stage = NULL, last_error_message = NULL, "
                    "last_error_log_path = NULL WHERE id = 1",
                    (first_publication,),
                )
                content_version = conn.execute(
                    "SELECT content_version FROM book_meta WHERE id = 1"
                ).fetchone()[0]
            log_context.log(
                stage="commit",
                outcome="committed",
                message=(
                    f"chapter {chapter_num}: committed draft ({len(assembled)} paragraph(s), "
                    f"content_version={content_version})"
                ),
                section_count=len(live_sections),
                paragraph_count=len(assembled),
                content_version=content_version,
            )
            published = _publish_chapter(
                paths,
                log_context=log_context,
                target_lang=target_lang,
                content_version=content_version,
            )
            return ChapterRunResult(chapter_num, heading, len(assembled), published, diagnostic)
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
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
        draft_paragraphs = list(assembled)
        draft_alignment = alignment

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
                    edit_section.attempts += 1
                    try:
                        proofread = proofread_section(
                            client=client,
                            editor_model=editor_model,
                            source_paragraphs=source,
                            draft_paragraphs=draft_paragraphs,
                            target_source_seqs=[paragraph.seq for paragraph in edit_section.part],
                            target_lang=target_lang,
                            section_index=index + 1,
                            original_heading=row[0] if index == 0 else None,
                            draft_heading=heading if index == 0 else None,
                            draft_alignment=draft_alignment,
                            chapter_context=chapter_context,
                            editor_input_budget=editor_input_budget,
                        )
                    except WorkerTruncationError:
                        if len(edit_section.part) <= 1:
                            raise
                        left, right = split_section_in_half(edit_section.part)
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
                offending = set(exc.offending_source_seqs)
                retry_indices = {
                    section_index
                    for section_index, edit_section in enumerate(edit_sections)
                    if any(paragraph.seq in offending for paragraph in edit_section.part)
                }
                if not retry_indices:
                    retry_indices = set(range(len(edit_sections)))
                if not retry_indices or any(
                    edit_sections[section_index].attempts >= MAX_STRUCTURAL_ATTEMPTS
                    for section_index in retry_indices
                ):
                    raise
                for section_index in retry_indices:
                    edit_sections[section_index].prose = None
                    edit_sections[section_index].output_tokens = None
                log_context.log(
                    stage="proofread",
                    outcome="retry",
                    reason=str(exc),
                    attempt=edit_sections[min(retry_indices)].attempts,
                    message=(
                        f"chapter {chapter_num}: proofread alignment invariant failure; "
                        f"retrying {len(retry_indices)} offending edit section(s)"
                    ),
                    retry_section_count=len(retry_indices),
                )
            else:
                break
        stage = "memory"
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
        _halt_chapter(log_context, paths, stage=stage, exc=exc)
        raise RunnerHaltError(
            str(exc),
            stage=stage,
            log_path=exc.log_path if isinstance(exc, WorkerError) else None,
        ) from exc
    assert revised_alignment is not None
    assert extracted_memory is not None
    revised_prose_json = json.dumps(assembled_revised, ensure_ascii=False)
    revised_alignment_json = revised_alignment.model_dump_json()
    diagnostic = None
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        prior_final_null = conn.execute(
            "SELECT final_prose IS NULL FROM chapters WHERE chapter_num = ?",
            (chapter_num,),
        ).fetchone()[0]
        diagnostic = evaluate_char_ratio_diagnostic(
            conn,
            chapter_num=chapter_num,
            source_texts=[paragraph.text for paragraph in source],
            target_texts=assembled_revised,
        )
        conn.execute(
            "UPDATE chapters SET final_prose = ?, final_alignment = ?, translated_heading = ?, "
            "proofread_status = 'completed' WHERE chapter_num = ?",
            (revised_prose_json, revised_alignment_json, revised_heading, chapter_num),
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
        glossary.apply_chapter_memory_replacement(
            conn,
            chapter_num=chapter_num,
            memory=extracted_memory,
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
            (int(prior_final_null),),
        )
        content_version = conn.execute(
            "SELECT content_version FROM book_meta WHERE id = 1"
        ).fetchone()[0]
    log_context.log(
        stage="commit",
        outcome="committed",
        message=(
            f"chapter {chapter_num}: committed proofread revision "
            f"({len(assembled_revised)} paragraph(s), content_version={content_version})"
        ),
        section_count=len(edit_sections),
        paragraph_count=len(assembled_revised),
        content_version=content_version,
    )
    published = _publish_chapter(
        paths,
        log_context=log_context,
        target_lang=target_lang,
        content_version=content_version,
    )
    return ChapterRunResult(
        chapter_num, revised_heading, len(assembled_revised), published, diagnostic
    )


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
) -> RunSummary:
    if input_budget is not None and input_budget <= 0:
        raise ValueError("input_budget must be greater than zero")
    if output_budget is not None and output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if editor_input_budget is not None and editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    paths = store.WorkspacePaths.for_book(book_path)
    try:
        glossary.load_user_overlays(paths)
    except export.OverridesValidationError as exc:
        _log_override_pause(paths, chapter_num=None, exc=exc)
        raise
    if not paths.db_path.is_file():
        if not translation_model:
            raise ValueError("New books require --translation-model")
        prepare_book(
            paths.book_path,
            translation_model=translation_model,
            editor_model=editor_model,
            cheap_model=cheap_model,
            target_lang=target_lang or "ru",
            no_review=bool(no_review),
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
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        meta = conn.execute(
            "SELECT translation_model, cheap_model, target_lang, no_review, "
            "input_budget, output_budget, editor_model, editor_input_budget "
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
        if no_review:
            pending = [
                row[0]
                for row in conn.execute(
                    "SELECT chapter_num FROM chapters WHERE origin != 'seed' "
                    "AND (translation_status = 'pending' OR needs_regen = 1) "
                    "ORDER BY chapter_num"
                )
            ]
        else:
            pending = [
                row[0]
                for row in conn.execute(
                    "SELECT chapter_num FROM chapters WHERE origin != 'seed' "
                    "AND (translation_status = 'pending' OR needs_regen = 1 "
                    "OR (translation_status = 'translated' AND needs_regen = 0 "
                    "AND proofread_status = 'pending')) ORDER BY chapter_num"
                )
            ]
    if not translation_model:
        raise ValueError("Translation requires --translation-model")
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET translation_model = ?, editor_model = ?, cheap_model = ?, "
            "target_lang = ?, no_review = ?, run_state = 'running' WHERE id = 1",
            (
                translation_model,
                editor_model,
                cheap_model,
                target_lang,
                int(no_review),
            ),
        )
        store.update_book_budgets(
            conn,
            input_budget=input_budget,
            editor_input_budget=editor_input_budget,
            output_budget=output_budget,
        )
    results: list[ChapterRunResult] = []
    owned_client = (
        OmpClient(logs_dir=paths.logs_dir, omp_exe=shutil.which("omp") or "omp")
        if client is None
        else nullcontext(client)
    )
    with owned_client as active_client:
        for chapter_num in pending:
            sections = None
            if sectioner is not None:
                with (
                    closing(store.open_readonly(paths.db_path)) as conn,
                    store.read_transaction(conn),
                ):
                    source = _load_source_paragraphs(conn, chapter_num)
                sections = sectioner(source)
            results.append(
                translate_chapter(
                    paths,
                    chapter_num=chapter_num,
                    client=active_client,
                    translation_model=translation_model,
                    editor_model=editor_model,
                    cheap_model=cheap_model,
                    target_lang=target_lang,
                    no_review=no_review,
                    sections=sections,
                    edit_sectioner=edit_sectioner,
                    output_budget=output_budget,
                    editor_input_budget=editor_input_budget,
                )
            )
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute("UPDATE book_meta SET run_state = 'idle' WHERE id = 1")
    published = bool(results) and results[-1].published
    return RunSummary(
        paths.book_path,
        len(results),
        published,
        paths.output_txt_path(target_lang) if published else None,
        paths.glossary_path if published else None,
        sum(result.diagnostic is not None for result in results),
    )
