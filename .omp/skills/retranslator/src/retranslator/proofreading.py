from __future__ import annotations

import re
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
from retranslator.context import ChapterContext, GlossaryContextEntry
from retranslator.contracts import AlignmentOut
from retranslator.omp_client import OmpClient
from retranslator.sectioning import estimate_tokens
from retranslator.translation import (
    SourceParagraph,
    is_russian_target,
    split_unmarked_paragraphs,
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
    target_indices: list[int] = []
    for row in draft_alignment.alignments:
        if row.source_seq in wanted:
            target_indices.extend(row.target_seqs)
    if not target_indices:
        return (0, count)
    start = max(0, min(min(target_indices) - 1, count - 1))
    end = max(start + 1, min(max(target_indices), count))
    return (start, end)


def _add_text_element(parent: ElementTree.Element, tag: str, value: str | None) -> None:
    if value is None or not value.strip():
        return
    ElementTree.SubElement(parent, tag).text = value.strip()


def _append_glossary_entry(parent: ElementTree.Element, entry: GlossaryContextEntry) -> None:
    node = ElementTree.SubElement(parent, "entry")
    ElementTree.SubElement(node, "source").text = entry.source
    ElementTree.SubElement(node, "target").text = entry.target
    ElementTree.SubElement(node, "type").text = entry.entity_type
    for tag, value in (
        ("canonical_source", entry.canonical_source),
        ("canonical_target", entry.canonical_target),
        ("gender", entry.gender),
        ("speech", entry.speech),
        ("address_rules", entry.address_rules),
        ("notes", entry.notes),
    ):
        _add_text_element(node, tag, value)
    if entry.facts:
        facts = ElementTree.SubElement(node, "facts")
        for fact in entry.facts:
            ElementTree.SubElement(facts, "fact").text = fact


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
    positions = [index for index, paragraph in enumerate(source_paragraphs) if paragraph.seq in wanted]
    if len(positions) != len(wanted):
        raise ValueError("Target source section references missing source paragraphs")
    start, last = positions[0], positions[-1]
    if any(source_paragraphs[index].seq not in wanted for index in range(start, last + 1)):
        raise ValueError("Target source section must be contiguous")
    return (start, last + 1)


def _resolved_target_lang(target_lang: str, chapter_context: ChapterContext | None) -> str:
    context_target = chapter_context.book.target_lang.strip() if chapter_context is not None else ""
    return context_target or target_lang.strip()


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
    book = ElementTree.SubElement(root, "book")
    resolved_target = _resolved_target_lang(target_lang, chapter_context)
    if chapter_context is not None:
        book_context = chapter_context.book
        _add_text_element(book, "title", book_context.title)
        _add_text_element(book, "author", book_context.author)
        _add_text_element(book, "source_language", book_context.source_lang)
    ElementTree.SubElement(book, "target_language").text = resolved_target
    if chapter_context is not None and chapter_context.book.chapter_num is not None:
        ElementTree.SubElement(book, "chapter_number").text = str(chapter_context.book.chapter_num)
    ElementTree.SubElement(root, "language_guidance").text = _language_guidance(resolved_target)

    if chapter_context is not None:
        _add_text_element(root, "style", chapter_context.style_text)
        if chapter_context.glossary_entries:
            glossary = ElementTree.SubElement(root, "glossary")
            for entry in chapter_context.glossary_entries:
                _append_glossary_entry(glossary, entry)

    include_headings = section_index == 1 and bool((original_heading or "").strip())
    source_chapter = ElementTree.SubElement(root, "source_chapter")
    if include_headings:
        _add_text_element(source_chapter, "chapter_heading", original_heading)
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
        _add_text_element(draft_chapter, "draft_heading", draft_heading)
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
    if re.search(r"\[C\d+_P\d+\]", raw_text):
        raise ProofreadFormatError("Proofread output contains paragraph IDs instead of unmarked prose")
    paragraphs = split_unmarked_paragraphs(raw_text)
    if not paragraphs:
        raise ProofreadFormatError("Proofread output is empty")
    heading: str | None = None
    if expect_heading:
        heading = paragraphs.pop(0)
        if heading.startswith("<chapter_heading>") and heading.endswith("</chapter_heading>"):
            heading = heading[len("<chapter_heading>") : -len("</chapter_heading>")].strip()
        if not heading:
            raise ProofreadFormatError("Revised heading is empty")
        if not paragraphs:
            raise ProofreadFormatError("Proofread body is empty after revised heading")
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
