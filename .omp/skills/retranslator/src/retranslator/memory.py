from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.resources import as_file
from pathlib import Path
from xml.etree import ElementTree

from retranslator import get_package_resource
from retranslator.constants import CHEAP_MODEL_INPUT_BUDGET_TOKENS
from retranslator.contracts import (
    ContinuityCheckOut,
    MemoryAlias,
    MemoryCharacterFact,
    MemoryDialogueRecord,
    MemoryOut,
    MemoryTerm,
    SurfaceDefect,
)
from retranslator.export import normalize_source_key
from retranslator.omp_client import OmpClient
from retranslator.sectioning import (
    OverflowFallbackResult,
    run_with_section_overflow_fallback,
)
from retranslator.translation import SourceParagraph


@dataclass(frozen=True, slots=True)
class SectionMemorySlice:
    source_paragraphs: tuple[SourceParagraph, ...]
    target_paragraphs: tuple[str, ...]


def build_memory_user_payload(
    *,
    chapter_num: int,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    existing_terms: Sequence[tuple[str, str, str]] = (),
    existing_aliases: Sequence[tuple[str, str]] = (),
) -> str:
    root = ElementTree.Element("memory_request")
    ElementTree.SubElement(root, "chapter_number").text = str(chapter_num)
    ElementTree.SubElement(root, "target_language").text = target_lang.strip()
    if existing_terms or existing_aliases:
        existing = ElementTree.SubElement(root, "existing_glossary")
        for source, target, entity_type in existing_terms:
            term = ElementTree.SubElement(existing, "term")
            ElementTree.SubElement(term, "source").text = source
            ElementTree.SubElement(term, "target").text = target
            ElementTree.SubElement(term, "type").text = entity_type
        for source_alias, target_alias in existing_aliases:
            alias = ElementTree.SubElement(existing, "alias")
            ElementTree.SubElement(alias, "source").text = source_alias
            ElementTree.SubElement(alias, "target").text = target_alias
    source_node = ElementTree.SubElement(root, "source_paragraphs")
    for seq, source_paragraph in enumerate(source_paragraphs, 1):
        ElementTree.SubElement(
            source_node,
            "paragraph",
            {"seq": str(seq)},
        ).text = source_paragraph.text
    target_node = ElementTree.SubElement(root, "target_paragraphs")
    for seq, target_paragraph in enumerate(target_paragraphs, 1):
        ElementTree.SubElement(
            target_node,
            "paragraph",
            {"seq": str(seq)},
        ).text = target_paragraph

    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="unicode")


def _missing(value: str | None) -> bool:
    return value is None or not value.strip()


def _filled(earlier: str | None, later: str | None) -> str | None:
    if not _missing(earlier):
        return earlier
    if _missing(later):
        return earlier
    return later


def merge_section_memories(
    results: Sequence[MemoryOut],
    *,
    section_target_paragraph_counts: Sequence[int] | None = None,
) -> MemoryOut:
    if section_target_paragraph_counts is not None and len(section_target_paragraph_counts) != len(
        results
    ):
        raise ValueError("Section target paragraph counts must match the result count")
    merged_terms: list[MemoryTerm] = []
    term_indices: dict[str, int] = {}
    merged_aliases: list[MemoryAlias] = []
    alias_indices: dict[str, int] = {}
    merged_facts: list[MemoryCharacterFact] = []
    fact_keys: set[tuple[str, str]] = set()
    merged_dialogue: list[MemoryDialogueRecord] = []
    dialogue_keys: set[tuple[str, str, str, str, str, str]] = set()
    merged_entities: list[str] = []
    entity_keys: set[str] = set()
    merged_defects: list[SurfaceDefect] = []
    defect_keys: set[tuple[int, str, str, str]] = set()
    summaries: list[str] = []

    target_offset = 0
    for result_index, result in enumerate(results):
        for defect in result.continuity_check.surface_defects:
            adjusted = defect.model_copy(update={"para_seq": defect.para_seq + target_offset})
            defect_key = (
                adjusted.para_seq,
                adjusted.defect_type,
                " ".join(adjusted.excerpt.split()),
                " ".join(adjusted.reason.split()),
            )
            if defect_key in defect_keys:
                continue
            defect_keys.add(defect_key)
            merged_defects.append(adjusted)
        if section_target_paragraph_counts is not None:
            target_offset += section_target_paragraph_counts[result_index]
        for term in result.terms:
            term_key = normalize_source_key(term.source)
            if not term_key:
                continue
            existing_term_index = term_indices.get(term_key)
            if existing_term_index is None:
                term_indices[term_key] = len(merged_terms)
                merged_terms.append(term)
                continue
            current_term = merged_terms[existing_term_index]
            merged_terms[existing_term_index] = current_term.model_copy(
                update={
                    "notes": _filled(current_term.notes, term.notes),
                    "gender": _filled(current_term.gender, term.gender),
                    "speech": _filled(current_term.speech, term.speech),
                    "address_rules": _filled(current_term.address_rules, term.address_rules),
                }
            )
        for alias in result.aliases:
            alias_key = normalize_source_key(alias.source_alias)
            if not alias_key:
                continue
            existing_alias_index = alias_indices.get(alias_key)
            if existing_alias_index is None:
                alias_indices[alias_key] = len(merged_aliases)
                merged_aliases.append(alias)
                continue
            current_alias = merged_aliases[existing_alias_index]
            if current_alias.canonical_source is None and alias.canonical_source is not None:
                merged_aliases[existing_alias_index] = current_alias.model_copy(
                    update={"canonical_source": alias.canonical_source}
                )
        for fact in result.character_facts:
            fact_key = (
                normalize_source_key(fact.character_source),
                " ".join(fact.fact_text.split()).casefold(),
            )
            if fact_key in fact_keys:
                continue
            fact_keys.add(fact_key)
            merged_facts.append(fact)
        for record in result.dialogue_records:
            dialogue_key = (
                normalize_source_key(record.source_speaker_form),
                normalize_source_key(record.source_addressee_form),
                record.register,
                (record.title_used or "").strip().casefold(),
                " ".join(record.source_excerpt.split()),
                " ".join(record.russian_excerpt.split()),
            )
            if dialogue_key in dialogue_keys:
                continue
            dialogue_keys.add(dialogue_key)
            merged_dialogue.append(record)
        for name in result.chapter_entities:
            entity_key = normalize_source_key(name)
            if not entity_key or entity_key in entity_keys:
                continue
            entity_keys.add(entity_key)
            merged_entities.append(name)
        summary = result.summary_l0.strip()
        if summary and (not summaries or summaries[-1] != summary):
            summaries.append(summary)

    return MemoryOut(
        terms=merged_terms,
        aliases=merged_aliases,
        character_facts=merged_facts,
        dialogue_records=merged_dialogue,
        chapter_entities=merged_entities,
        summary_l0=" ".join(summaries),
        continuity_check=ContinuityCheckOut(surface_defects=merged_defects),
    )


def _normalize_section_slices(
    section_slices: Sequence[SectionMemorySlice] | None,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
) -> tuple[SectionMemorySlice, ...]:
    if not section_slices:
        return ()
    slices = tuple(
        SectionMemorySlice(tuple(item.source_paragraphs), tuple(item.target_paragraphs))
        for item in section_slices
    )
    flattened_sources = tuple(
        paragraph for section in slices for paragraph in section.source_paragraphs
    )
    flattened_targets = tuple(target for section in slices for target in section.target_paragraphs)
    if flattened_sources != tuple(source_paragraphs) or flattened_targets != tuple(
        target_paragraphs
    ):
        raise ValueError("Section slices must partition source and target paragraphs in order")
    return slices


def _request_memory(
    *,
    client: OmpClient,
    model_selector: str,
    prompt_path: Path,
    payload: str,
    stage: str,
) -> MemoryOut:
    result = client.call_structured(
        model_selector=model_selector,
        system_prompt_path=prompt_path,
        user_prompt=payload,
        schema_model=MemoryOut,
        stage=stage,
    )
    return result.data


def extract_chapter_memory(
    *,
    client: OmpClient,
    model_selector: str,
    chapter_num: int,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    existing_terms: Sequence[tuple[str, str, str]] = (),
    existing_aliases: Sequence[tuple[str, str]] = (),
    stage: str = "memory",
    section_slices: Sequence[SectionMemorySlice] | None = None,
    input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    on_overflow_fallback: Callable[[OverflowFallbackResult[MemoryOut]], None] | None = None,
) -> MemoryOut:
    payload = build_memory_user_payload(
        chapter_num=chapter_num,
        target_lang=target_lang,
        source_paragraphs=source_paragraphs,
        target_paragraphs=target_paragraphs,
        existing_terms=existing_terms,
        existing_aliases=existing_aliases,
    )
    slices = _normalize_section_slices(section_slices, source_paragraphs, target_paragraphs)
    with as_file(get_package_resource("prompts", "memory.md")) as prompt_path:

        def run_chapter() -> MemoryOut:
            return _request_memory(
                client=client,
                model_selector=model_selector,
                prompt_path=prompt_path,
                payload=payload,
                stage=stage,
            )

        def run_section(section: SectionMemorySlice) -> MemoryOut:
            section_payload = build_memory_user_payload(
                chapter_num=chapter_num,
                target_lang=target_lang,
                source_paragraphs=section.source_paragraphs,
                target_paragraphs=section.target_paragraphs,
                existing_terms=existing_terms,
                existing_aliases=existing_aliases,
            )
            return _request_memory(
                client=client,
                model_selector=model_selector,
                prompt_path=prompt_path,
                payload=section_payload,
                stage=stage,
            )

        def merge(results: Sequence[MemoryOut]) -> MemoryOut:
            return merge_section_memories(
                results,
                section_target_paragraph_counts=tuple(
                    len(section.target_paragraphs) for section in slices
                ),
            )

        fallback = run_with_section_overflow_fallback(
            chapter_payload_text=payload,
            run_chapter=run_chapter,
            sections=slices,
            run_section=run_section,
            merge=merge,
            input_budget=input_budget,
        )
    if fallback.used_fallback and on_overflow_fallback is not None:
        on_overflow_fallback(fallback)
    return fallback.data
