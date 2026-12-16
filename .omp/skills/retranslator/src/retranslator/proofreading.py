from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import as_file
from importlib.resources.abc import Traversable
from xml.etree import ElementTree

from retranslator import get_package_resource
from retranslator.constants import (
    EDITOR_INPUT_BUDGET_TOKENS,
    EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS,
)
from retranslator.context import ChapterContext
from retranslator.contracts import AlignmentOut
from retranslator.omp_client import OmpClient
from retranslator.sectioning import estimate_tokens, plan_sections
from retranslator.translation import (
    SourceParagraph,
    add_text_element,
    append_book_element,
    append_glossary,
    is_russian_target,
    parse_unmarked_prose,
)


@dataclass(frozen=True, slots=True)
class ProofreadPrompt:
    system_prompt: str
    user_prompt: str
    estimated_tokens: int
    used_windowed_fallback: bool
    advisory_notice: str | None


@dataclass(frozen=True, slots=True)
class ProofreadResult:
    heading: str | None
    paragraphs: tuple[str, ...]
    reported_output_tokens: int
    used_windowed_fallback: bool
    advisory_notice: str | None


class ProofreadFormatError(ValueError):
    pass


def get_proofread_prompt_resource() -> Traversable:
    return get_package_resource("prompts", "proofread.md")


def resolve_draft_slice(
    target_source_seqs: Sequence[int],
    draft_paragraphs: Sequence[str],
    draft_alignment: AlignmentOut | None,
) -> tuple[int, int]:
    count = len(draft_paragraphs)
    if count == 0:
        return (0, 0)
    if not target_source_seqs or draft_alignment is None:
        return (0, count)
    wanted = set(target_source_seqs)
    minimum_source_seq = min(wanted)
    target_indices: list[int] = []
    earlier_owned: set[int] = set()
    for row in draft_alignment.alignments:
        if row.source_seq in wanted:
            target_indices.extend(row.target_seqs)
        if row.source_seq < minimum_source_seq:
            earlier_owned.update(row.target_seqs)
    if not target_indices:
        return (0, count)
    shared_earlier = {index for index in target_indices if index in earlier_owned}
    if shared_earlier:
        boundary = max(shared_earlier)
        if any(index > boundary for index in target_indices):
            target_indices = [index for index in target_indices if index not in shared_earlier]
    start = max(0, min(min(target_indices) - 1, count - 1))
    end = max(start + 1, min(max(target_indices), count))
    return (start, end)


def plan_edit_sections(
    source_paragraphs: Sequence[SourceParagraph],
    *,
    target_units: int,
    draft_alignment: AlignmentOut | None = None,
) -> list[tuple[SourceParagraph, ...]]:
    planned = plan_sections(source_paragraphs, target_units)
    if not planned:
        return []
    if draft_alignment is None:
        return [tuple(section) for section in planned]
    paragraphs = list(source_paragraphs)
    count = len(paragraphs)
    positions_by_seq = {paragraph.seq: index for index, paragraph in enumerate(paragraphs)}
    target_positions: dict[int, list[int]] = {}
    for row in draft_alignment.alignments:
        position = positions_by_seq.get(row.source_seq)
        if position is None:
            continue
        for target_seq in row.target_seqs:
            target_positions.setdefault(target_seq, []).append(position)
    blocked = [False] * (count + 1)
    for positions in target_positions.values():
        first, last = min(positions), max(positions)
        for boundary in range(first + 1, last + 1):
            blocked[boundary] = True
    allowed = [boundary for boundary in range(1, count) if not blocked[boundary]]
    planned_cuts: list[int] = []
    offset = 0
    for section in planned[:-1]:
        offset += len(section)
        planned_cuts.append(offset)
    cuts = [0]
    previous = 0
    for planned_cut in planned_cuts:
        candidates = [boundary for boundary in allowed if boundary > previous]
        if not candidates:
            break
        snapped = min(candidates, key=lambda boundary: (abs(boundary - planned_cut), boundary))
        cuts.append(snapped)
        previous = snapped
    cuts.append(count)
    return [tuple(paragraphs[cuts[index] : cuts[index + 1]]) for index in range(len(cuts) - 1)]


def _append_paragraph_group(
    parent: ElementTree.Element,
    tag: str,
    paragraphs: Sequence[str],
    *,
    reference_only: bool = False,
) -> None:
    if not paragraphs:
        return
    attributes = {"usage": "reference-only"} if reference_only else {}
    node = ElementTree.SubElement(parent, tag, attributes)
    for paragraph in paragraphs:
        ElementTree.SubElement(node, "paragraph").text = paragraph


def _locate_target_source_section(
    source_paragraphs: Sequence[SourceParagraph],
    target_source_seqs: Sequence[int],
) -> tuple[int, int]:
    if not target_source_seqs:
        raise ValueError("target_source_seqs must not be empty")
    wanted = set(target_source_seqs)
    positions = [
        index for index, paragraph in enumerate(source_paragraphs) if paragraph.seq in wanted
    ]
    if len(positions) != len(wanted):
        raise ValueError("Target source section references missing source paragraphs")
    start, last = positions[0], positions[-1]
    if any(source_paragraphs[index].seq not in wanted for index in range(start, last + 1)):
        raise ValueError("Target source section must be contiguous")
    return (start, last + 1)


def _language_guidance(resolved_target: str) -> str:
    if is_russian_target(resolved_target):
        return (
            "Target language is Russian (ru). Apply the full Russian editorial checklist: "
            "natural Russian rhythm, dialogue naturalness, distinct speaker voice, register "
            "consistency, removal of calques and bureaucratic phrasing, correction of "
            "unmotivated synonym drift, Russian dialogue typography with long em dashes, "
            "«…» quotes, nested „…“, Rosenthal §49 punctuation, consistent ё, Palladius "
            "transcription for Chinese names, plausible Western spellings for Western "
            "fantasy names, and grammatical declension of canonical glossary lemmas."
        )
    language_name = resolved_target or "the requested target language"
    return (
        f"Target language is {language_name}. Apply general literary defaults: fidelity "
        "to source facts and imagery, natural idiomatic prose, distinct speaker voice, "
        "register consistency, target-language dialogue and punctuation conventions, "
        "preservation of cultural setting, and natural grammatical inflection of "
        "canonical glossary lemmas."
    )


def _build_proofread_user_payload(
    *,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    draft_paragraphs: Sequence[str],
    target_source_seqs: Sequence[int],
    section_index: int,
    original_heading: str | None,
    draft_heading: str | None,
    draft_alignment: AlignmentOut | None,
    chapter_context: ChapterContext | None,
    windowed: bool,
) -> str:
    source_start, source_end = _locate_target_source_section(source_paragraphs, target_source_seqs)
    draft_start, draft_end = resolve_draft_slice(
        target_source_seqs, draft_paragraphs, draft_alignment
    )
    context_count = EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS
    if windowed:
        source_before = source_paragraphs[max(0, source_start - context_count) : source_start]
        source_target = source_paragraphs[source_start:source_end]
        source_after = source_paragraphs[source_end : source_end + context_count]
        draft_before = draft_paragraphs[max(0, draft_start - context_count) : draft_start]
        draft_target = draft_paragraphs[draft_start:draft_end]
        draft_after = draft_paragraphs[draft_end : draft_end + context_count]
    else:
        source_before = source_paragraphs[:source_start]
        source_target = source_paragraphs[source_start:source_end]
        source_after = source_paragraphs[source_end:]
        draft_before = draft_paragraphs[:draft_start]
        draft_target = draft_paragraphs[draft_start:draft_end]
        draft_after = draft_paragraphs[draft_end:]

    root = ElementTree.Element("proofreading_request")
    resolved_target = append_book_element(
        root,
        target_lang=target_lang,
        chapter_context=chapter_context,
    )
    ElementTree.SubElement(root, "language_guidance").text = _language_guidance(resolved_target)

    if chapter_context is not None:
        add_text_element(root, "style", chapter_context.style_text)
        append_glossary(root, chapter_context)

    include_headings = section_index == 1 and bool((original_heading or "").strip())
    source_chapter = ElementTree.SubElement(root, "source_chapter")
    if include_headings:
        add_text_element(source_chapter, "chapter_heading", original_heading)
    _append_paragraph_group(
        source_chapter,
        "source_before",
        [paragraph.text for paragraph in source_before],
        reference_only=True,
    )
    _append_paragraph_group(
        source_chapter,
        "target_source",
        [paragraph.text for paragraph in source_target],
    )
    _append_paragraph_group(
        source_chapter,
        "source_after",
        [paragraph.text for paragraph in source_after],
        reference_only=True,
    )

    draft_chapter = ElementTree.SubElement(root, "draft_chapter")
    if include_headings:
        add_text_element(draft_chapter, "draft_heading", draft_heading)
    _append_paragraph_group(draft_chapter, "draft_before", draft_before, reference_only=True)
    _append_paragraph_group(draft_chapter, "target_draft", draft_target)
    _append_paragraph_group(draft_chapter, "draft_after", draft_after, reference_only=True)

    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="unicode")


def build_proofread_prompt(
    *,
    source_paragraphs: Sequence[SourceParagraph],
    draft_paragraphs: Sequence[str],
    target_source_seqs: Sequence[int],
    target_lang: str = "ru",
    section_index: int = 1,
    original_heading: str | None = None,
    draft_heading: str | None = None,
    draft_alignment: AlignmentOut | None = None,
    chapter_context: ChapterContext | None = None,
    editor_input_budget: int = EDITOR_INPUT_BUDGET_TOKENS,
) -> ProofreadPrompt:
    if section_index < 1:
        raise ValueError("section_index must be at least 1")
    if editor_input_budget <= 0:
        raise ValueError("editor_input_budget must be greater than zero")
    system_prompt = get_proofread_prompt_resource().read_text(encoding="utf-8")
    full_prompt = _build_proofread_user_payload(
        target_lang=target_lang,
        source_paragraphs=source_paragraphs,
        draft_paragraphs=draft_paragraphs,
        target_source_seqs=target_source_seqs,
        section_index=section_index,
        original_heading=original_heading,
        draft_heading=draft_heading,
        draft_alignment=draft_alignment,
        chapter_context=chapter_context,
        windowed=False,
    )
    full_estimate = estimate_tokens(f"{system_prompt}\n\n{full_prompt}")
    if full_estimate <= editor_input_budget:
        return ProofreadPrompt(
            system_prompt=system_prompt,
            user_prompt=full_prompt,
            estimated_tokens=full_estimate,
            used_windowed_fallback=False,
            advisory_notice=None,
        )
    windowed_prompt = _build_proofread_user_payload(
        target_lang=target_lang,
        source_paragraphs=source_paragraphs,
        draft_paragraphs=draft_paragraphs,
        target_source_seqs=target_source_seqs,
        section_index=section_index,
        original_heading=original_heading,
        draft_heading=draft_heading,
        draft_alignment=draft_alignment,
        chapter_context=chapter_context,
        windowed=True,
    )
    windowed_estimate = estimate_tokens(f"{system_prompt}\n\n{windowed_prompt}")
    advisory_notice = (
        f"Full-chapter editor prompt estimated at {full_estimate} tokens exceeds "
        f"editor_input_budget {editor_input_budget}; using windowed context with "
        f"{EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS} surrounding paragraphs per side."
    )
    return ProofreadPrompt(
        system_prompt=system_prompt,
        user_prompt=windowed_prompt,
        estimated_tokens=windowed_estimate,
        used_windowed_fallback=True,
        advisory_notice=advisory_notice,
    )


def _parse_proofread_output(
    raw_text: str,
    *,
    expect_heading: bool,
) -> tuple[str | None, tuple[str, ...]]:
    heading, paragraphs = parse_unmarked_prose(
        raw_text,
        expect_heading=expect_heading,
        error_type=ProofreadFormatError,
        paragraph_ids_message=("Proofread output contains paragraph IDs instead of unmarked prose"),
        empty_body_message="Proofread output is empty",
        empty_heading_message="Revised heading is empty",
        body_after_heading_message="Proofread body is empty after revised heading",
    )
    return heading, tuple(paragraphs)


def proofread_section(
    *,
    client: OmpClient,
    editor_model: str,
    source_paragraphs: Sequence[SourceParagraph],
    draft_paragraphs: Sequence[str],
    target_source_seqs: Sequence[int],
    target_lang: str = "ru",
    section_index: int = 1,
    original_heading: str | None = None,
    draft_heading: str | None = None,
    draft_alignment: AlignmentOut | None = None,
    chapter_context: ChapterContext | None = None,
    editor_input_budget: int = EDITOR_INPUT_BUDGET_TOKENS,
) -> ProofreadResult:
    prompt = build_proofread_prompt(
        source_paragraphs=source_paragraphs,
        draft_paragraphs=draft_paragraphs,
        target_source_seqs=target_source_seqs,
        target_lang=target_lang,
        section_index=section_index,
        original_heading=original_heading,
        draft_heading=draft_heading,
        draft_alignment=draft_alignment,
        chapter_context=chapter_context,
        editor_input_budget=editor_input_budget,
    )
    with as_file(get_proofread_prompt_resource()) as prompt_path:
        result = client.call_prose(
            model_selector=editor_model,
            system_prompt_path=prompt_path,
            user_prompt=prompt.user_prompt,
            stage="proofread",
        )
    expect_heading = section_index == 1 and bool((original_heading or "").strip())
    heading, paragraphs = _parse_proofread_output(result.text, expect_heading=expect_heading)
    return ProofreadResult(
        heading=heading,
        paragraphs=paragraphs,
        reported_output_tokens=0 if result.output_tokens is None else result.output_tokens,
        used_windowed_fallback=prompt.used_windowed_fallback,
        advisory_notice=prompt.advisory_notice,
    )
