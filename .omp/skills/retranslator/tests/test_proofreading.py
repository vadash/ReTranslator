import json
import subprocess
from pathlib import Path
from typing import cast
from xml.etree import ElementTree

import pytest

from retranslator.constants import (
    EDITOR_INPUT_BUDGET_TOKENS,
    EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS,
)
from retranslator.context import BookContext, ChapterContext, GlossaryContextEntry
from retranslator.contracts import AlignmentOut, AlignmentRow
from retranslator.omp_client import OmpClient, ProseResult, WorkerTruncationError
from retranslator.proofreading import (
    ProofreadFormatError,
    ProofreadPrompt,
    ProofreadRequest,
    ProofreadResult,
    build_proofread_prompt,
    plan_edit_sections,
    proofread_section,
    resolve_draft_slice,
    split_edit_section_in_half,
)
from retranslator.translation import SourceParagraph

EDITOR_MODEL = "opencode-go/muse-ember-1.1-free:max"


def _sources(texts):
    return [SourceParagraph(seq, text, False) for seq, text in enumerate(texts, 1)]


def _alignment(rows, *, missing_quotes=()):
    return AlignmentOut(
        alignments=[
            AlignmentRow(source_seq=source_seq, target_seqs=list(target_seqs))
            for source_seq, target_seqs in rows
        ],
        missing_source_quotes=list(missing_quotes),
    )


def _identity_alignment(count):
    return _alignment([(seq, [seq]) for seq in range(1, count + 1)])


def _context(*, target_lang="ru", style_text="", glossary_entries=(), chapter_num=5):
    return ChapterContext(
        book=BookContext(
            target_lang=target_lang,
            title="Moon & Snow",
            author="A. Writer",
            source_lang="zh",
            chapter_num=chapter_num,
        ),
        style_text=style_text,
        glossary_entries=tuple(glossary_entries),
        history_summaries=(),
        earlier_dialogue=(),
        previous_translation_paragraphs=(),
    )


def _prose_stream(text, *, stop_reason=None, output_tokens=12):
    provider, _, model_part = EDITOR_MODEL.partition("/")
    model = model_part.split(":", 1)[0]
    message = {
        "role": "assistant",
        "provider": provider,
        "model": model,
        "stopReason": stop_reason or "stop",
        "content": [{"type": "text", "text": text}],
    }
    if output_tokens is not None:
        message["usage"] = {"output": output_tokens}
    events = [
        {"type": "message_end", "message": message},
        {"type": "agent_end", "isTerminal": True},
    ]
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode()


class StubClient:
    def __init__(self, text):
        self.text = text

    def call_prose(self, *, model_selector, system_prompt_path, user_prompt, stage="draft"):
        return ProseResult(text=self.text, output_tokens=12, attempts=1)


class ProseWorker:
    def __init__(self, text, *, stop_reason=None, output_tokens=12):
        self.text = text
        self.stop_reason = stop_reason
        self.output_tokens = output_tokens
        self.model_selector = None
        self.user_prompt = None
        self.system_prompt = None

    def __call__(self, argv, **kwargs):
        self.model_selector = argv[argv.index("--model") + 1]
        self.user_prompt = kwargs["input"].decode("utf-8")
        self.system_prompt = Path(argv[argv.index("--system-prompt") + 1]).read_text(
            encoding="utf-8"
        )
        output = _prose_stream(
            self.text,
            stop_reason=self.stop_reason,
            output_tokens=self.output_tokens,
        )
        return subprocess.CompletedProcess(argv, 0, output, b"")


def _request(**overrides):
    arguments = {
        "source_paragraphs": _sources(["Source one."]),
        "draft_paragraphs": ["Draft one."],
        "target_source_seqs": [1],
    }
    arguments.update(overrides)
    return ProofreadRequest(**arguments)


def _run_proofread(worker, **overrides):
    arguments = {
        "original_heading": "Original Heading",
        "draft_heading": "Draft Heading",
        "draft_alignment": _identity_alignment(1),
    }
    arguments.update(overrides)
    with OmpClient(subprocess_runner=worker) as client:
        return proofread_section(
            client=client,
            editor_model=EDITOR_MODEL,
            request=_request(**arguments),
        )


def test_resolve_draft_slice_handles_split_and_merged_paragraphs_without_duplication():
    split = _alignment([(1, [1, 2]), (2, [3])])
    merged = _alignment([(1, [1]), (2, [1]), (3, [2])])
    drafts = ["a", "b", "c"]

    assert resolve_draft_slice([1], drafts, split) == (0, 2)
    assert resolve_draft_slice([2], drafts, split) == (2, 3)
    assert resolve_draft_slice([1, 2], drafts, merged) == (0, 1)
    assert resolve_draft_slice([3], drafts, merged) == (1, 2)
    assert resolve_draft_slice([2], drafts, merged) == (0, 1)

    split_slices = [
        drafts[start:end]
        for start, end in (
            resolve_draft_slice([1], drafts, split),
            resolve_draft_slice([2], drafts, split),
        )
    ]
    assert [line for part in split_slices for line in part] == drafts


def test_resolve_draft_slice_excludes_earlier_owned_merged_boundary():
    drafts = ["a", "b", "c"]
    merged = _alignment([(1, [1]), (2, [1]), (3, [2])])

    earlier = resolve_draft_slice([1], drafts, merged)
    current = resolve_draft_slice([2, 3], drafts, merged)

    assert earlier == (0, 1)
    assert current == (1, 2)
    assert drafts[earlier[0] : earlier[1]] + drafts[current[0] : current[1]] == ["a", "b"]


def test_plan_edit_sections_keeps_merged_source_paragraphs_together():
    sources = _sources([f"Source {index}." for index in range(1, 5)])
    drafts = ["Draft one.", "Draft two.", "Draft three."]
    alignment = _alignment([(1, [1]), (2, [1]), (3, [2]), (4, [3])])

    sections = plan_edit_sections(sources, target_units=1, draft_alignment=alignment)

    assert all(section for section in sections)
    assert [paragraph.seq for section in sections for paragraph in section] == [1, 2, 3, 4]
    section_seqs = [{paragraph.seq for paragraph in section} for section in sections]
    assert all((1 in seqs) == (2 in seqs) for seqs in section_seqs)
    slices = [
        resolve_draft_slice([paragraph.seq for paragraph in section], drafts, alignment)
        for section in sections
    ]
    covered_indices = [index for start, end in slices for index in range(start, end)]
    assert covered_indices == list(range(len(drafts)))


def test_split_edit_section_in_half_keeps_merged_draft_span_together():
    sources = _sources(["一", "二二", "三三三三三", "四四"])
    alignment = _alignment([(1, [1]), (2, [2]), (3, [2]), (4, [3])])

    left, right = split_edit_section_in_half(sources, draft_alignment=alignment)

    assert [paragraph.seq for paragraph in left] == [1, 2, 3]
    assert [paragraph.seq for paragraph in right] == [4]


def test_split_edit_section_in_half_raises_when_merged_draft_span_is_indivisible():
    sources = _sources(["一", "二二"])
    alignment = _alignment([(1, [1]), (2, [1])])

    with pytest.raises(ValueError):
        split_edit_section_in_half(sources, draft_alignment=alignment)


def test_resolve_draft_slice_has_safe_fallback_when_alignment_unavailable_or_degenerate():
    drafts = ["one", "two", "three"]
    degenerate = AlignmentOut(alignments=[], missing_source_quotes=[])

    assert resolve_draft_slice([1], drafts, None) == (0, 3)
    assert resolve_draft_slice([2], drafts, degenerate) == (0, 3)
    assert resolve_draft_slice([1], [], None) == (0, 0)
    out_of_range = _alignment([(1, [99])])
    assert resolve_draft_slice([1], drafts, out_of_range) == (2, 3)


def test_full_chapter_prompt_includes_complete_source_draft_glossary_and_style():
    source_texts = ["Source one.", "Source two.", "Source three.", "Source four."]
    drafts = ["Draft one.", "Draft two.", "Draft three.", "Draft four."]
    entries = (
        GlossaryContextEntry(
            source="The Witch",
            target="Ведьма",
            entity_type="character",
            priority="override",
            notes="cold tone",
            gender="f",
            speech="formal",
            address_rules="vy",
            facts=("She hides her name.",),
            canonical_source="Morgana",
            canonical_target="Моргана",
        ),
        GlossaryContextEntry(
            source="Moon Gate",
            target="Лунные врата",
            entity_type="place",
            priority="matched",
        ),
    )
    prompt = build_proofread_prompt(
        _request(
            target_lang="ru",
            source_paragraphs=_sources(source_texts),
            draft_paragraphs=drafts,
            target_source_seqs=[2, 3],
            section_index=2,
            original_heading="Chapter Four",
            draft_heading="Глава четвёртая",
            draft_alignment=_alignment(
                [(1, [1]), (2, [2]), (3, [3]), (4, [4])],
                missing_quotes=["OMITTED-QUOTE-SENTINEL"],
            ),
            chapter_context=_context(
                style_text="Keep the tone spare.",
                glossary_entries=entries,
            ),
        )
    )

    assert isinstance(prompt, ProofreadPrompt)
    assert prompt.used_windowed_fallback is False
    assert prompt.advisory_notice is None
    assert prompt.estimated_tokens > 0
    assert prompt.system_prompt

    lowered_prompt = prompt.system_prompt.lower()
    for concept in (
        "rhythm",
        "dialogue naturalness",
        "speaker voice",
        "register consistency",
        "calques",
        "bureaucratic",
        "unmotivated synonym drift",
        "rosenthal",
        "ё",
        "palladius",
        "word blacklist",
        "edit quota",
        "critique",
        "unchanged prose",
    ):
        assert concept in lowered_prompt

    root = ElementTree.fromstring(prompt.user_prompt)
    assert root.tag == "proofreading_request"
    assert root.findtext("book/title") == "Moon & Snow"
    assert root.findtext("book/author") == "A. Writer"
    assert root.findtext("book/source_language") == "zh"
    assert root.findtext("book/target_language") == "ru"
    assert root.findtext("book/chapter_number") == "5"
    assert root.findtext("style") == "Keep the tone spare."
    assert root.find("glossary").attrib == {}

    entries_xml = root.findall("glossary/entry")
    assert [entry.findtext("source") for entry in entries_xml] == ["The Witch", "Moon Gate"]
    first = entries_xml[0]
    assert first.findtext("target") == "Ведьма"
    assert first.findtext("type") == "character"
    assert first.findtext("canonical_source") == "Morgana"
    assert first.findtext("canonical_target") == "Моргана"
    assert first.findtext("gender") == "f"
    assert first.findtext("speech") == "formal"
    assert first.findtext("address_rules") == "vy"
    assert first.findtext("notes") == "cold tone"
    assert first.findtext("facts/fact") == "She hides her name."

    source_chapter = root.find("source_chapter")
    assert root.find(".//chapter_heading") is None
    assert root.find(".//draft_heading") is None
    assert [node.text for node in source_chapter.findall("source_before/paragraph")] == [
        "Source one."
    ]
    assert [node.text for node in source_chapter.findall("target_source/paragraph")] == [
        "Source two.",
        "Source three.",
    ]
    assert [node.text for node in source_chapter.findall("source_after/paragraph")] == [
        "Source four."
    ]
    draft_chapter = root.find("draft_chapter")
    assert [node.text for node in draft_chapter.findall("draft_before/paragraph")] == ["Draft one."]
    assert [node.text for node in draft_chapter.findall("target_draft/paragraph")] == [
        "Draft two.",
        "Draft three.",
    ]
    assert [node.text for node in draft_chapter.findall("draft_after/paragraph")] == ["Draft four."]

    combined = prompt.system_prompt + prompt.user_prompt
    assert "OMITTED-QUOTE-SENTINEL" not in combined
    assert "is_scene_break" not in combined
    assert root.find(".//alignment") is None
    assert root.find(".//critique") is None
    assert root.find(".//repair") is None


def test_prompt_without_context_emits_book_target_language_and_omits_optional_sections():
    prompt = build_proofread_prompt(_request())
    root = ElementTree.fromstring(prompt.user_prompt)

    assert root.findtext("book/target_language") == "ru"
    assert [node.tag for node in root.find("book")] == ["target_language"]
    assert root.find("style") is None
    assert root.find("glossary") is None
    assert root.find(".//chapter_heading") is None


def test_section_one_headings_are_included_and_parsed_as_first_paragraph():
    worker = ProseWorker("Revised Heading\n\nRevised body one.\n\nRevised body two.")

    result = _run_proofread(worker)

    assert isinstance(result, ProofreadResult)
    assert result.heading == "Revised Heading"
    assert result.paragraphs == ("Revised body one.", "Revised body two.")
    assert result.reported_output_tokens == 12
    assert result.used_windowed_fallback is False
    assert result.advisory_notice is None
    assert worker.model_selector == EDITOR_MODEL
    assert worker.system_prompt
    root = ElementTree.fromstring(worker.user_prompt)
    assert root.findtext("source_chapter/chapter_heading") == "Original Heading"
    assert root.findtext("draft_chapter/draft_heading") == "Draft Heading"


def test_section_one_accepts_unchanged_prose_and_heading():
    worker = ProseWorker("Draft Heading\n\nDraft one.")

    result = _run_proofread(worker)

    assert result.heading == "Draft Heading"
    assert result.paragraphs == ("Draft one.",)


@pytest.mark.parametrize(
    ("text", "section_index"),
    [
        ("", 1),
        ("Only heading", 1),
        ("<chapter_heading></chapter_heading>\n\nBody", 1),
        ("[C1_P1] marked prose", 1),
        ("", 2),
    ],
)
def test_empty_output_missing_heading_or_body_raises_format_error(text, section_index):
    client = cast(OmpClient, StubClient(text))

    with pytest.raises(ProofreadFormatError):
        proofread_section(
            client=client,
            editor_model=EDITOR_MODEL,
            request=_request(
                section_index=section_index,
                original_heading="Original Heading",
                draft_heading="Draft Heading",
                draft_alignment=_identity_alignment(1),
            ),
        )


def test_later_section_omits_heading_tags_and_returns_body_paragraphs_only():
    worker = ProseWorker("Revised body one.\n\nRevised body two.")

    result = _run_proofread(
        worker,
        source_paragraphs=_sources(["Source one.", "Source two."]),
        draft_paragraphs=["Draft one.", "Draft two."],
        target_source_seqs=[2],
        section_index=2,
        draft_alignment=_identity_alignment(2),
    )

    assert result.heading is None
    assert result.paragraphs == ("Revised body one.", "Revised body two.")
    root = ElementTree.fromstring(worker.user_prompt)
    assert root.find(".//chapter_heading") is None
    assert root.find(".//draft_heading") is None
    assert [node.text for node in root.findall("source_chapter/target_source/paragraph")] == [
        "Source two."
    ]
    assert [node.text for node in root.findall("draft_chapter/target_draft/paragraph")] == [
        "Draft two."
    ]


def test_non_russian_target_uses_general_literary_defaults_and_parses_body():
    worker = ProseWorker("Der Entwurf ist stark.")

    result = _run_proofread(
        worker,
        target_lang="de",
        original_heading=None,
        draft_heading=None,
        section_index=1,
        draft_alignment=_identity_alignment(1),
        chapter_context=_context(target_lang="de"),
    )

    assert result.heading is None
    assert result.paragraphs == ("Der Entwurf ist stark.",)
    root = ElementTree.fromstring(worker.user_prompt)
    assert root.findtext("book/target_language") == "de"
    guidance = root.findtext("language_guidance")
    assert guidance is not None
    assert "general literary" in guidance.lower()
    assert "russian" not in guidance.lower()


def test_overflow_falls_back_to_windowed_context_with_five_surrounding_paragraphs():
    source_texts = [f"Source paragraph {index}. " + "ж" * 180 for index in range(1, 21)]
    drafts = [f"Draft paragraph {index}. " + "д" * 180 for index in range(1, 21)]
    entries = (
        GlossaryContextEntry(
            source="Term",
            target="Термин",
            entity_type="concept",
            priority="matched",
        ),
    )

    prompt = build_proofread_prompt(
        _request(
            target_lang="ru",
            source_paragraphs=_sources(source_texts),
            draft_paragraphs=drafts,
            target_source_seqs=[9, 10],
            section_index=2,
            draft_alignment=_identity_alignment(20),
            chapter_context=_context(style_text="Keep style.", glossary_entries=entries),
            editor_input_budget=2_500,
        )
    )

    assert prompt.used_windowed_fallback is True
    assert prompt.advisory_notice is not None
    assert "2500" in prompt.advisory_notice
    assert "exceeds" in prompt.advisory_notice.lower()
    root = ElementTree.fromstring(prompt.user_prompt)
    assert root.findtext("style") == "Keep style."
    assert len(root.findall("glossary/entry")) == 1

    source_chapter = root.find("source_chapter")
    before = [node.text for node in source_chapter.findall("source_before/paragraph")]
    target = [node.text for node in source_chapter.findall("target_source/paragraph")]
    after = [node.text for node in source_chapter.findall("source_after/paragraph")]
    assert len(before) == EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS
    assert len(after) == EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS
    assert before == source_texts[3:8]
    assert target == source_texts[8:10]
    assert after == source_texts[10:15]
    all_included_source = before + target + after
    assert source_texts[0] not in all_included_source
    assert source_texts[19] not in all_included_source

    draft_chapter = root.find("draft_chapter")
    draft_before = [node.text for node in draft_chapter.findall("draft_before/paragraph")]
    draft_target = [node.text for node in draft_chapter.findall("target_draft/paragraph")]
    draft_after = [node.text for node in draft_chapter.findall("draft_after/paragraph")]
    assert len(draft_before) == EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS
    assert len(draft_after) == EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS
    assert draft_before == drafts[3:8]
    assert draft_target == drafts[8:10]
    assert draft_after == drafts[10:15]


def test_windowed_fallback_clamps_context_at_chapter_boundaries():
    source_texts = ["Source one.", "Source two.", "Source three."]
    drafts = ["Draft one.", "Draft two.", "Draft three."]

    start_prompt = build_proofread_prompt(
        _request(
            target_lang="ru",
            source_paragraphs=_sources(source_texts),
            draft_paragraphs=drafts,
            target_source_seqs=[1],
            draft_alignment=_identity_alignment(3),
            editor_input_budget=1,
        )
    )
    start_root = ElementTree.fromstring(start_prompt.user_prompt)
    assert start_prompt.used_windowed_fallback is True
    assert start_root.find(".//source_before") is None
    assert start_root.find(".//draft_before") is None
    assert [node.text for node in start_root.findall("source_chapter/source_after/paragraph")] == [
        "Source two.",
        "Source three.",
    ]
    assert [node.text for node in start_root.findall("draft_chapter/draft_after/paragraph")] == [
        "Draft two.",
        "Draft three.",
    ]

    end_prompt = build_proofread_prompt(
        _request(
            target_lang="ru",
            source_paragraphs=_sources(source_texts),
            draft_paragraphs=drafts,
            target_source_seqs=[3],
            draft_alignment=_identity_alignment(3),
            editor_input_budget=1,
        )
    )
    end_root = ElementTree.fromstring(end_prompt.user_prompt)
    assert end_root.find(".//source_after") is None
    assert end_root.find(".//draft_after") is None
    assert [node.text for node in end_root.findall("source_chapter/source_before/paragraph")] == [
        "Source one.",
        "Source two.",
    ]
    assert [node.text for node in end_root.findall("draft_chapter/draft_before/paragraph")] == [
        "Draft one.",
        "Draft two.",
    ]


def test_truncation_error_propagates_unchanged_from_proofread_section():
    worker = ProseWorker("partial", stop_reason="length")

    with pytest.raises(WorkerTruncationError):
        _run_proofread(worker)


def test_default_editor_input_budget_constant_matches_spec():
    assert EDITOR_INPUT_BUDGET_TOKENS == 24_000
    assert EDITOR_OVERFLOW_CONTEXT_PARAGRAPHS == 5
