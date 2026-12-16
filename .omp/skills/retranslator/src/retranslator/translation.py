from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import as_file
from importlib.resources.abc import Traversable
from typing import TYPE_CHECKING
from xml.etree import ElementTree

from retranslator import get_package_resource
from retranslator.omp_client import OmpClient

if TYPE_CHECKING:
    from retranslator.context import ChapterContext, GlossaryContextEntry


@dataclass(frozen=True)
class SourceParagraph:
    seq: int
    text: str
    is_scene_break: bool


@dataclass(frozen=True)
class DraftResult:
    translated_heading: str | None
    paragraphs: list[str]
    output_tokens: int | None
    attempts: int


class DraftFormatError(ValueError):
    pass


def parse_prose_json_list(raw: str) -> list[str] | None:
    stripped = raw.lstrip()
    if stripped.startswith("["):
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
            return parsed
    return None


def split_unmarked_paragraphs(text: str) -> list[str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return [line.strip() for line in lines if line.strip()]


def decode_prose_paragraphs(raw: str) -> list[str]:
    parsed = parse_prose_json_list(raw)
    return parsed if parsed is not None else split_unmarked_paragraphs(raw)


def parse_unmarked_prose(
    raw_text: str,
    *,
    expect_heading: bool,
    error_type: type[ValueError],
    paragraph_ids_message: str,
    empty_body_message: str,
    empty_heading_message: str,
    body_after_heading_message: str,
) -> tuple[str | None, list[str]]:
    if re.search(r"\[C\d+_P\d+\]", raw_text):
        raise error_type(paragraph_ids_message)
    paragraphs = split_unmarked_paragraphs(raw_text)
    if not paragraphs:
        raise error_type(empty_body_message)
    heading = None
    if expect_heading:
        heading = paragraphs.pop(0)
        if heading.startswith("<chapter_heading>") and heading.endswith("</chapter_heading>"):
            heading = heading[len("<chapter_heading>") : -len("</chapter_heading>")].strip()
        if not heading:
            raise error_type(empty_heading_message)
        if not paragraphs:
            raise error_type(body_after_heading_message)
    return heading, paragraphs


def parse_draft_output(raw_text: str, *, expect_heading: bool) -> tuple[str | None, list[str]]:
    return parse_unmarked_prose(
        raw_text,
        expect_heading=expect_heading,
        error_type=DraftFormatError,
        paragraph_ids_message="Draft contains paragraph IDs instead of unmarked prose",
        empty_body_message="Draft body is empty",
        empty_heading_message="Translated heading is empty",
        body_after_heading_message="Draft body is empty after translated heading",
    )


def is_russian_target(target_lang: str) -> bool:
    language = target_lang.strip().lower()
    return language == "ru" or language.startswith("ru-")


def get_draft_prompt_resource(target_lang: str) -> Traversable:
    name = "draft_ru.md" if is_russian_target(target_lang) else "draft_generic.md"
    return get_package_resource("prompts", name)


def add_text_element(
    parent: ElementTree.Element,
    tag: str,
    value: str | None,
) -> None:
    if value is None or not value.strip():
        return
    ElementTree.SubElement(parent, tag).text = value.strip()


def append_glossary_entry(parent: ElementTree.Element, entry: GlossaryContextEntry) -> None:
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
        add_text_element(node, tag, value)
    if entry.facts:
        facts = ElementTree.SubElement(node, "facts")
        for fact in entry.facts:
            ElementTree.SubElement(facts, "fact").text = fact


def append_glossary(root: ElementTree.Element, chapter_context: ChapterContext | None) -> None:
    if chapter_context is None or not chapter_context.glossary_entries:
        return
    glossary = ElementTree.SubElement(root, "glossary")
    for entry in chapter_context.glossary_entries:
        append_glossary_entry(glossary, entry)


def append_book_element(
    root: ElementTree.Element,
    *,
    target_lang: str,
    chapter_context: ChapterContext | None,
) -> str:
    book = ElementTree.SubElement(root, "book")
    context_target = chapter_context.book.target_lang.strip() if chapter_context is not None else ""
    resolved_target = context_target or target_lang.strip()
    if chapter_context is not None:
        book_context = chapter_context.book
        add_text_element(book, "title", book_context.title)
        add_text_element(book, "author", book_context.author)
        add_text_element(book, "source_language", book_context.source_lang)
    ElementTree.SubElement(book, "target_language").text = resolved_target
    if chapter_context is not None and chapter_context.book.chapter_num is not None:
        ElementTree.SubElement(book, "chapter_number").text = str(chapter_context.book.chapter_num)
    return resolved_target


def _append_reference_paragraphs(
    root: ElementTree.Element,
    tag: str,
    paragraphs: Sequence[str],
) -> None:
    if not paragraphs:
        return
    reference = ElementTree.SubElement(root, tag, {"usage": "reference-only"})
    for paragraph in paragraphs:
        ElementTree.SubElement(reference, "paragraph").text = paragraph


def build_draft_user_payload(
    *,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    original_heading: str | None = None,
    is_first_section: bool = True,
    preceding_draft_paragraphs: Sequence[str] = (),
    previous_translation_paragraphs: Sequence[str] = (),
    chapter_context: ChapterContext | None = None,
) -> str:
    root = ElementTree.Element("translation_request")
    append_book_element(root, target_lang=target_lang, chapter_context=chapter_context)

    if chapter_context is not None:
        add_text_element(root, "style", chapter_context.style_text)
        append_glossary(root, chapter_context)
        if chapter_context.history_summaries:
            history = ElementTree.SubElement(root, "history", {"usage": "reference-only"})
            for summary in chapter_context.history_summaries:
                attributes = {"num": str(summary.chapter_num)}
                if summary.heading:
                    attributes["heading"] = summary.heading
                chapter = ElementTree.SubElement(history, "chapter", attributes)
                chapter.text = summary.summary
        if chapter_context.earlier_dialogue:
            dialogue = ElementTree.SubElement(root, "earlier_dialogue", {"usage": "reference-only"})
            for record in chapter_context.earlier_dialogue:
                element = ElementTree.SubElement(
                    dialogue,
                    "record",
                    {
                        "chapter": str(record.chapter_num),
                        "match": "pair" if record.is_pair_match else "speaker",
                    },
                )
                ElementTree.SubElement(element, "header").text = record.format_header()
                ElementTree.SubElement(element, "source_excerpt").text = record.source_excerpt
                ElementTree.SubElement(element, "target_excerpt").text = record.target_excerpt

    resolved_previous: Sequence[str]
    if previous_translation_paragraphs:
        resolved_previous = previous_translation_paragraphs
    elif chapter_context is not None:
        resolved_previous = chapter_context.previous_translation_paragraphs
    else:
        resolved_previous = ()
    _append_reference_paragraphs(root, "previous_translation", resolved_previous)
    _append_reference_paragraphs(root, "preceding_draft", preceding_draft_paragraphs)

    source = ElementTree.SubElement(root, "source")
    heading = (original_heading or "").strip()
    if is_first_section and heading:
        ElementTree.SubElement(source, "chapter_heading").text = heading
    for source_paragraph in source_paragraphs:
        ElementTree.SubElement(source, "paragraph").text = source_paragraph.text

    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="unicode")


def draft_section(
    *,
    client: OmpClient,
    model_selector: str,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    original_heading: str | None = None,
    is_first_section: bool = True,
    preceding_draft_paragraphs: Sequence[str] = (),
    previous_translation_paragraphs: Sequence[str] = (),
    stage: str = "draft",
    chapter_context: ChapterContext | None = None,
) -> DraftResult:
    payload = build_draft_user_payload(
        target_lang=target_lang,
        source_paragraphs=source_paragraphs,
        original_heading=original_heading,
        is_first_section=is_first_section,
        preceding_draft_paragraphs=preceding_draft_paragraphs,
        previous_translation_paragraphs=previous_translation_paragraphs,
        chapter_context=chapter_context,
    )
    with as_file(get_draft_prompt_resource(target_lang)) as prompt_path:
        result = client.call_prose(
            model_selector=model_selector,
            system_prompt_path=prompt_path,
            user_prompt=payload,
            stage=stage,
        )
    heading, paragraphs = parse_draft_output(
        result.text,
        expect_heading=is_first_section and bool((original_heading or "").strip()),
    )
    return DraftResult(heading, paragraphs, result.output_tokens, result.attempts)
