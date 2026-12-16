import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from retranslator import alignment as alignment_module
from retranslator import sectioning as sectioning_module
from retranslator import translation
from retranslator.alignment import AlignmentInvariantError, validate_alignment
from retranslator.contracts import AlignmentOut, AlignmentRow
from retranslator.omp_client import OmpClient, WorkerTruncationError
from retranslator.translation import DraftFormatError, parse_draft_output


def test_chapter_heading_is_separate_from_body():
    assert parse_draft_output(
        "Глава 1. Первая встреча\n\nЛуна взошла.\n\nСнег прекратился.",
        expect_heading=True,
    ) == ("Глава 1. Первая встреча", ["Луна взошла.", "Снег прекратился."])


@pytest.mark.parametrize(
    "text", ["", "  ", "Глава 1", "<chapter_heading> </chapter_heading>\nТекст."]
)
def test_missing_heading_or_body_is_structural_failure(text):
    with pytest.raises(DraftFormatError):
        parse_draft_output(text, expect_heading=True)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (
            " — Привет.\r\n— Пока.\r\n\r\n***\r\nТишина. ",
            ["— Привет.", "— Пока.", "***", "Тишина."],
        ),
        ("Первый.\n \nВторой.", ["Первый.", "Второй."]),
    ],
)
def test_single_line_dialogue_and_blank_lines_follow_source_paragraph_convention(raw, expected):
    assert translation.split_unmarked_paragraphs(raw) == expected


def test_echoed_heading_wrapper_is_removed():
    assert parse_draft_output(
        "<chapter_heading> Глава 1 </chapter_heading>\nТекст.",
        expect_heading=True,
    ) == ("Глава 1", ["Текст."])


def test_without_heading_every_paragraph_remains_body():
    assert parse_draft_output("Первая.\nВторая.", expect_heading=False) == (
        None,
        ["Первая.", "Вторая."],
    )


def test_empty_body_without_heading_is_rejected():
    with pytest.raises(DraftFormatError):
        parse_draft_output(" \r\n ", expect_heading=False)


@pytest.mark.parametrize(
    "language, expected",
    [
        ("ru", True),
        (" RU-ru ", True),
        ("ru-Cyrl", True),
        ("russian", False),
        ("en", False),
        ("de", False),
        ("", False),
    ],
)
def test_russian_language_tags_select_literary_defaults(language, expected):
    assert translation.is_russian_target(language) is expected


@pytest.mark.parametrize(
    "heading, first, expected",
    [
        (" 第1章 初遇 ", True, "第1章 初遇"),
        ("第1章 初遇", False, None),
        (" \t ", True, None),
        (None, True, None),
    ],
)
def test_draft_payload_escapes_source_and_separates_reference_context(heading, first, expected):
    source = [translation.SourceParagraph(41, "月亮 <升起> & 雪停了。", False)]
    root = ElementTree.fromstring(
        translation.build_draft_user_payload(
            target_lang="de",
            source_paragraphs=source,
            original_heading=heading,
            is_first_section=first,
            preceding_draft_paragraphs=["Fortsetzung & mehr"],
            previous_translation_paragraphs=["Vorher <damals>"],
        )
    )
    assert [node.tag for node in root] == [
        "target_language",
        "previous_translation",
        "preceding_draft",
        "source",
    ]
    assert root.findtext("target_language") == "de"
    assert root.findtext("source/chapter_heading") == expected
    assert root.findtext("source/paragraph") == "月亮 <升起> & 雪停了。"
    assert root.findtext("previous_translation/paragraph") == "Vorher <damals>"
    assert root.findtext("preceding_draft/paragraph") == "Fortsetzung & mehr"
    assert root.find("source/paragraph").attrib == {}
    if expected:
        assert root.find("source")[0].tag == "chapter_heading"


SELECTOR = "opencode-go/deepseek-v4.1-flash:high"


def worker_stream(*, text="", data=None):
    message = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "provider": "opencode-go",
            "model": "deepseek-v4.1-flash",
            "stopReason": "stop" if data is None else "toolUse",
            "usage": {"output": 17},
            "content": [{"type": "text", "text": text}],
        },
    }
    events = [{"type": "agent_start"}, message]
    if data is not None:
        events.append(
            {
                "type": "tool_execution_end",
                "toolName": "yield",
                "isError": False,
                "result": {
                    "details": {
                        "status": "success",
                        "type": "result",
                        "data": data,
                        "schemaOverridden": False,
                    }
                },
            }
        )
    events.append({"type": "agent_end", "isTerminal": True})
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


def truncated_worker_stream():
    message = {
        "type": "message_end",
        "message": {
            "role": "assistant",
            "provider": "opencode-go",
            "model": "deepseek-v4.1-flash",
            "stopReason": "length",
            "usage": {"output": 17},
            "content": [{"type": "text", "text": ""}],
        },
    }
    events = [
        {"type": "agent_start"},
        message,
        {"type": "agent_end", "isTerminal": True},
    ]
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


@pytest.mark.parametrize("language", ["ru", "en", "de", "fr", "es", "ja"])
def test_draft_uses_packaged_prompt_and_utf8_stdin(language):
    def run(argv, **kwargs):
        prompt = Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        payload = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        assert payload.findtext("target_language") == language
        assert payload.findtext("source/chapter_heading") == "第1章 初遇"
        if language == "ru":
            assert FROZEN_RUSSIAN_HUMANIZER in prompt
            for rule in ("Паллад", "§49", "ё", "ты", "вы", "—", "«", "„"):
                assert rule in prompt
        else:
            for rule in ("Паллад", "§49", "ё", "ты", "вы", "—", "«", "„", "Проверь про себя"):
                assert rule not in prompt
        return subprocess.CompletedProcess(
            argv,
            0,
            worker_stream(text="Глава 1\nЛуна взошла.\nСнег прекратился."),
            b"",
        )

    with OmpClient(subprocess_runner=run) as client:
        result = translation.draft_section(
            client=client,
            model_selector=SELECTOR,
            target_lang=language,
            source_paragraphs=[translation.SourceParagraph(1, "月亮升起来了。", False)],
            original_heading="第1章 初遇",
        )
    assert result == translation.DraftResult(
        "Глава 1",
        ["Луна взошла.", "Снег прекратился."],
        17,
        1,
    )


def source_paragraphs(count):
    return [
        translation.SourceParagraph(seq, f"Источник {seq}.", False) for seq in range(1, count + 1)
    ]


def alignment_rows(rows, missing=()):
    return AlignmentOut(
        alignments=[AlignmentRow(source_seq=seq, target_seqs=targets) for seq, targets in rows],
        missing_source_quotes=list(missing),
    )


@pytest.mark.parametrize(
    "rows, source_count, target_count",
    [
        ([(1, [1]), (2, [2])], 2, 2),
        ([(1, [1, 2, 3]), (2, [4])], 2, 4),
        ([(1, [1]), (2, [1]), (3, [2])], 3, 2),
        ([(1, [1, 2]), (2, [2, 3])], 2, 3),
    ],
)
def test_valid_splits_merges_and_boundary_shares(rows, source_count, target_count):
    alignment = alignment_rows(rows)
    assert (
        validate_alignment(alignment, source_paragraphs(source_count), ["Текст."] * target_count)
        is alignment
    )


@pytest.mark.parametrize(
    "rows, source_count, target_count, missing, offending",
    [
        ([(1, [1]), (3, [2])], 3, 2, [], {2}),
        ([(1, [1]), (1, [2])], 2, 2, [], {1, 2}),
        ([(2, [1]), (1, [2])], 2, 2, [], {1, 2}),
        ([(1, [0])], 1, 1, [], {1}),
        ([(1, [2])], 1, 1, [], {1}),
        ([(1, [1, 1])], 1, 1, [], {1}),
        ([(1, [2, 1])], 1, 2, [], {1}),
        ([(1, [1, 3]), (2, [2, 4])], 2, 4, [], {1, 2}),
        ([(1, [1]), (2, [2]), (3, [1])], 3, 2, [], {1, 2, 3}),
        ([(1, [2]), (2, [1])], 2, 2, [], {1, 2}),
        ([(1, [1, 2]), (2, [1, 2])], 2, 2, [], {1, 2}),
        ([(1, [1]), (2, [3])], 2, 3, [], {1, 2}),
        ([(1, [1]), (2, [2])], 2, 2, ["雪停了。"], {1, 2}),
        ([], 2, 1, [], {1, 2}),
    ],
)
def test_alignment_rejects_structural_coverage_and_order_defects(
    rows,
    source_count,
    target_count,
    missing,
    offending,
):
    with pytest.raises(AlignmentInvariantError) as caught:
        validate_alignment(
            alignment_rows(rows, missing),
            source_paragraphs(source_count),
            ["Текст."] * target_count,
        )
    assert caught.value.violations
    assert offending <= set(caught.value.offending_source_seqs)
    assert caught.value.offending_source_seqs == tuple(
        sorted(set(caught.value.offending_source_seqs))
    )
    assert all(1 <= seq <= source_count for seq in caught.value.offending_source_seqs)


@pytest.mark.parametrize("target", ["***", "---", "* * *", "— — —", "===", "◇◇◇"])
def test_scene_breaks_survive_alignment(target):
    alignment = alignment_rows([(1, [1])])
    assert (
        validate_alignment(
            alignment,
            [translation.SourceParagraph(1, "***", True)],
            [target],
        )
        is alignment
    )


@pytest.mark.parametrize("targets", [["Обычный абзац."], ["***", "Обычный абзац."]])
def test_every_target_of_source_scene_break_must_remain_a_scene_break(targets):
    with pytest.raises(AlignmentInvariantError) as caught:
        validate_alignment(
            alignment_rows([(1, list(range(1, len(targets) + 1)))]),
            [translation.SourceParagraph(1, "***", True)],
            targets,
        )
    assert caught.value.offending_source_seqs == (1,)


@st.composite
def monotonic_alignments(draw):
    widths = draw(st.lists(st.integers(min_value=1, max_value=4), min_size=1, max_size=12))
    rows = []
    last_target = 0
    for seq, width in enumerate(widths, 1):
        share_boundary = bool(last_target) and draw(st.booleans())
        start = last_target if share_boundary else last_target + 1
        end = start + width - 1
        rows.append((seq, list(range(start, end + 1))))
        last_target = end
    return rows, last_target


@settings(max_examples=80, deadline=None, derandomize=True)
@given(monotonic_alignments())
def test_generated_monotonic_splits_and_merges_pass(case):
    rows, target_count = case
    alignment = alignment_rows(rows)
    assert (
        validate_alignment(alignment, source_paragraphs(len(rows)), ["Текст."] * target_count)
        is alignment
    )


@settings(max_examples=80, deadline=None, derandomize=True)
@given(monotonic_alignments(), st.sampled_from(["outside", "duplicate", "gap", "missing"]))
def test_mutated_generated_alignments_are_rejected(case, mutation):
    rows, target_count = case
    rows = [(seq, list(targets)) for seq, targets in rows]
    if mutation == "outside":
        rows[-1][1].append(target_count + 1)
    elif mutation == "duplicate":
        rows[0][1].insert(0, rows[0][1][0])
    elif mutation == "gap":
        rows[0][1][:] = [1, 3]
    else:
        rows.pop()
    with pytest.raises(AlignmentInvariantError):
        validate_alignment(
            alignment_rows(rows), source_paragraphs(len(case[0])), ["Текст."] * target_count
        )


@settings(max_examples=60, deadline=None, derandomize=True)
@given(st.integers(min_value=2, max_value=30))
def test_generated_backward_jumps_always_fail(count):
    rows = [(seq, [seq]) for seq in range(1, count + 1)]
    rows[-1][1][:], rows[-2][1][:] = rows[-2][1][:], rows[-1][1][:]
    with pytest.raises(AlignmentInvariantError):
        validate_alignment(alignment_rows(rows), source_paragraphs(count), ["Текст."] * count)


def test_alignment_payload_numbers_both_sequences_locally_and_independently():
    root = ElementTree.fromstring(
        alignment_module.build_alignment_user_payload(
            [
                translation.SourceParagraph(41, "月亮 <升起> & 雪停了。", False),
                translation.SourceParagraph(42, "***", True),
            ],
            ["Луна.", "Снег.", "***"],
        )
    )
    source = root.find("source_paragraphs")
    target = root.find("target_paragraphs")
    assert [paragraph.attrib["seq"] for paragraph in source] == ["1", "2"]
    assert [paragraph.attrib["seq"] for paragraph in target] == ["1", "2", "3"]
    assert source[0].text == "月亮 <升起> & 雪停了。"
    assert target[1].text == "Снег."
    assert source[1].attrib["is_scene_break"] == "true"


def test_structured_alignment_uses_real_worker_contract_and_canonical_storage_data():
    data = {"alignments": [{"source_seq": 1, "target_seqs": [1, 2]}], "missing_source_quotes": []}

    def run(argv, **kwargs):
        prompt = Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        assert "missing_source_quotes" in prompt
        schema = json.loads(
            Path(argv[argv.index("--output-schema") + 1]).read_text(encoding="utf-8")
        )
        assert "alignments" in schema["properties"]
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        assert len(root.find("source_paragraphs")) == 1
        assert len(root.find("target_paragraphs")) == 2
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    with OmpClient(subprocess_runner=run) as client:
        result = alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=source_paragraphs(1),
            target_paragraphs=["Луна.", "Снег."],
        )
    assert result.model_dump() == data


def test_worker_alignment_is_validated_before_returning():
    data = {"alignments": [{"source_seq": 1, "target_seqs": [2]}], "missing_source_quotes": []}

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    with OmpClient(subprocess_runner=run) as client, pytest.raises(AlignmentInvariantError):
        alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=source_paragraphs(1),
            target_paragraphs=["Луна."],
        )


def test_paragraph_ids_cannot_leak_into_unmarked_draft():
    with pytest.raises(DraftFormatError, match="paragraph IDs"):
        parse_draft_output("[C0001_P001] Луна взошла.", expect_heading=False)


@pytest.mark.parametrize("text", ["", "--", "* *", "ordinary prose", "*** word", "* - *"])
def test_scene_break_detection_does_not_accept_prose_or_short_runs(text):
    assert not alignment_module.is_scene_break_text(text)


FROZEN_RUSSIAN_HUMANIZER = (
    "Проверь про себя, как фраза звучит по-русски. Освободи её от калек и канцелярита, "
    "если они чужды говорящему. В обычной речи «он кивнул» звучит естественнее, чем "
    "«он произвёл кивок», а в указе «настоящим повелеваю» уместно. Сохраняй ритм и "
    "нарочитые шероховатости. Испуганное «Я… я не знаю» не приглаживай до «Не знаю». "
    "Следи за интонацией реплик и дистанцией между собеседниками. Не меняй имя на "
    "«юношу» ради разнообразия и не объясняй намёк за автора."
)


def test_russian_humanizer_keeps_frozen_editorial_wording():
    prompt = translation.get_draft_prompt_resource("ru").read_text(encoding="utf-8")
    assert FROZEN_RUSSIAN_HUMANIZER in prompt


def test_missing_quote_localizes_structural_retry_to_its_source_paragraph():
    sources = [
        translation.SourceParagraph(41, "月亮升起来了。", False),
        translation.SourceParagraph(42, "雪停了。", False),
        translation.SourceParagraph(43, "风静了。", False),
    ]
    with pytest.raises(AlignmentInvariantError) as caught:
        validate_alignment(
            alignment_rows([(1, [1]), (2, [2]), (3, [3])], ["雪停了。"]),
            sources,
            ["Луна.", "Снег.", "Ветер."],
        )
    assert caught.value.offending_source_seqs == (2,)


def test_section_overflow_helper_uses_chapter_call_within_budget():
    calls = []

    def run_chapter():
        calls.append("chapter")
        return "chapter"

    def run_section(section):
        calls.append(section)
        return section

    payload = "short"
    estimated = sectioning_module.estimate_tokens(payload)
    result = sectioning_module.run_with_section_overflow_fallback(
        chapter_payload_text=payload,
        run_chapter=run_chapter,
        sections=["a", "b"],
        run_section=run_section,
        merge=lambda results: "/".join(results),
        input_budget=estimated,
    )

    assert result == sectioning_module.OverflowFallbackResult(
        data="chapter",
        used_fallback=False,
        fallback_reason=None,
        section_count=2,
        estimated_input_tokens=estimated,
    )
    assert calls == ["chapter"]


def test_section_overflow_helper_skips_chapter_when_payload_exceeds_budget():
    calls = []

    def run_chapter():
        raise AssertionError("chapter call must be skipped on input budget overflow")

    def run_section(section):
        calls.append(section)
        return f"{section}!"

    payload = "a" * 400
    estimated = sectioning_module.estimate_tokens(payload)
    result = sectioning_module.run_with_section_overflow_fallback(
        chapter_payload_text=payload,
        run_chapter=run_chapter,
        sections=["a", "b"],
        run_section=run_section,
        merge=lambda results: "/".join(results),
        input_budget=estimated - 1,
    )

    assert result == sectioning_module.OverflowFallbackResult(
        data="a!/b!",
        used_fallback=True,
        fallback_reason="input_budget",
        section_count=2,
        estimated_input_tokens=estimated,
    )
    assert calls == ["a", "b"]


@pytest.mark.parametrize("sections", [(), ("only",)])
def test_section_overflow_helper_calls_chapter_when_budget_exceeded_without_multiple_sections(
    sections,
):
    calls = []

    def run_chapter():
        calls.append("chapter")
        return "chapter"

    def run_section(section):
        raise AssertionError("single-section fallback must not run")

    result = sectioning_module.run_with_section_overflow_fallback(
        chapter_payload_text="a" * 400,
        run_chapter=run_chapter,
        sections=sections,
        run_section=run_section,
        merge=lambda results: results[0],
        input_budget=1,
    )

    assert result == sectioning_module.OverflowFallbackResult(
        data="chapter",
        used_fallback=False,
        fallback_reason=None,
        section_count=1,
        estimated_input_tokens=sectioning_module.estimate_tokens("a" * 400),
    )
    assert calls == ["chapter"]


def test_section_overflow_helper_falls_back_when_chapter_call_truncates():
    calls = []

    def run_chapter():
        calls.append("chapter")
        raise WorkerTruncationError("length")

    def run_section(section):
        calls.append(section)
        return section

    result = sectioning_module.run_with_section_overflow_fallback(
        chapter_payload_text="short",
        run_chapter=run_chapter,
        sections=["a", "b"],
        run_section=run_section,
        merge=lambda results: "".join(results),
        input_budget=10_000,
    )

    assert result.used_fallback is True
    assert result.fallback_reason == "truncation"
    assert result.data == "ab"
    assert result.section_count == 2
    assert calls == ["chapter", "a", "b"]


@pytest.mark.parametrize("sections", [(), ("only",)])
def test_section_overflow_helper_reraises_chapter_truncation_without_multiple_sections(sections):
    def run_chapter():
        raise WorkerTruncationError("length")

    def run_section(section):
        raise AssertionError("single-section fallback must not run")

    with pytest.raises(WorkerTruncationError):
        sectioning_module.run_with_section_overflow_fallback(
            chapter_payload_text="short",
            run_chapter=run_chapter,
            sections=sections,
            run_section=run_section,
            merge=lambda results: results[0],
            input_budget=10_000,
        )


def test_section_overflow_helper_propagates_section_truncation():
    def run_chapter():
        raise AssertionError("chapter call must be skipped on input budget overflow")

    def run_section(section):
        raise WorkerTruncationError(f"section {section} truncated")

    with pytest.raises(WorkerTruncationError, match="section a truncated"):
        sectioning_module.run_with_section_overflow_fallback(
            chapter_payload_text="a" * 400,
            run_chapter=run_chapter,
            sections=["a", "b"],
            run_section=run_section,
            merge=lambda results: results[0],
            input_budget=1,
        )


def make_slice(sources, targets):
    return alignment_module.SectionAlignmentSlice(tuple(sources), tuple(targets))


def test_merge_section_alignments_shifts_indices_and_combines_missing_quotes():
    sources = source_paragraphs(10)
    targets = [f"Цель {seq}." for seq in range(1, 12)]
    section_a = alignment_rows(
        [(1, [1]), (2, [2]), (3, [3, 4]), (4, [5]), (5, [6])],
        ["Источник 1."],
    )
    section_b = alignment_rows(
        [(1, [1, 2]), (2, [3]), (3, [4]), (4, [5]), (5, [5])],
        ["Источник 7."],
    )

    merged = alignment_module.merge_section_alignments(
        [
            (section_a, make_slice(sources[:5], targets[:6])),
            (section_b, make_slice(sources[5:], targets[6:])),
        ]
    )

    assert merged == AlignmentOut(
        alignments=[
            AlignmentRow(source_seq=1, target_seqs=[1]),
            AlignmentRow(source_seq=2, target_seqs=[2]),
            AlignmentRow(source_seq=3, target_seqs=[3, 4]),
            AlignmentRow(source_seq=4, target_seqs=[5]),
            AlignmentRow(source_seq=5, target_seqs=[6]),
            AlignmentRow(source_seq=6, target_seqs=[7, 8]),
            AlignmentRow(source_seq=7, target_seqs=[9]),
            AlignmentRow(source_seq=8, target_seqs=[10]),
            AlignmentRow(source_seq=9, target_seqs=[11]),
            AlignmentRow(source_seq=10, target_seqs=[11]),
        ],
        missing_source_quotes=["Источник 1.", "Источник 7."],
    )
    validated = merged.model_copy(update={"missing_source_quotes": []})
    assert (
        validate_alignment(
            validated,
            source_paragraphs(10),
            [f"Цель {seq}." for seq in range(1, 12)],
        )
        is validated
    )


@pytest.mark.parametrize(
    "local_target, target_count, expected_offending",
    [
        (7, 6, 1),
        (0, 6, 1),
        (-1, 6, 1),
    ],
)
def test_merge_section_alignments_rejects_local_target_outside_section_range(
    local_target,
    target_count,
    expected_offending,
):
    sources = source_paragraphs(10)
    with pytest.raises(AlignmentInvariantError) as caught:
        alignment_module.merge_section_alignments(
            [
                (
                    alignment_rows([(1, [local_target])]),
                    make_slice(sources[:5], ["Т."] * target_count),
                ),
                (alignment_rows([(1, [1])]), make_slice(sources[5:], ["Т."] * 5)),
            ]
        )
    assert caught.value.offending_source_seqs == (expected_offending,)


def test_merge_section_alignments_maps_section_target_overflow_to_chapter_source():
    sources = source_paragraphs(4)
    section_a = alignment_rows([(1, [1]), (2, [2])])
    section_b = alignment_rows([(2, [2])])

    with pytest.raises(AlignmentInvariantError) as caught:
        alignment_module.merge_section_alignments(
            [
                (section_a, make_slice(sources[:2], ["Т.", "Т."])),
                (section_b, make_slice(sources[2:], ["Т."])),
            ]
        )

    assert caught.value.offending_source_seqs == (4,)


@pytest.mark.parametrize("section_source_seq, expected_offending", [(2, 3), (3, 3)])
def test_merge_section_alignments_rejects_local_source_outside_section_range(
    section_source_seq,
    expected_offending,
):
    sources = source_paragraphs(3)
    with pytest.raises(AlignmentInvariantError) as caught:
        alignment_module.merge_section_alignments(
            [
                (alignment_rows([(1, [1]), (2, [2])]), make_slice(sources[:2], ["Т.", "Т."])),
                (alignment_rows([(section_source_seq, [1])]), make_slice(sources[2:], ["Т."])),
            ]
        )
    assert caught.value.offending_source_seqs == (expected_offending,)


def test_align_chapter_falls_back_to_section_alignment_when_payload_exceeds_input_budget():
    observed = []
    section_a_data = {
        "alignments": [
            {"source_seq": 1, "target_seqs": [1]},
            {"source_seq": 2, "target_seqs": [2]},
            {"source_seq": 3, "target_seqs": [3, 4]},
            {"source_seq": 4, "target_seqs": [5]},
            {"source_seq": 5, "target_seqs": [6]},
        ],
        "missing_source_quotes": [],
    }
    section_b_data = {
        "alignments": [
            {"source_seq": 1, "target_seqs": [1, 2]},
            {"source_seq": 2, "target_seqs": [3]},
            {"source_seq": 3, "target_seqs": [4]},
            {"source_seq": 4, "target_seqs": [5]},
            {"source_seq": 5, "target_seqs": [5]},
        ],
        "missing_source_quotes": [],
    }

    sources = source_paragraphs(10)
    targets = ["Текст."] * 11
    expected_payload = alignment_module.build_alignment_user_payload(sources, targets)
    budget = sectioning_module.estimate_tokens(expected_payload) - 1

    def run(argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        source_nodes = root.find("source_paragraphs")
        if len(source_nodes) == 10:
            raise AssertionError("chapter call must be skipped on input budget overflow")
        first_source = source_nodes[0].text
        observed.append(first_source)
        data = section_a_data if first_source == "Источник 1." else section_b_data
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    fallbacks = []
    with OmpClient(subprocess_runner=run) as client:
        result = alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=sources,
            target_paragraphs=targets,
            section_slices=[
                make_slice(sources[:5], targets[:6]),
                make_slice(sources[5:], targets[6:]),
            ],
            input_budget=budget,
            on_overflow_fallback=fallbacks.append,
        )

    assert observed == ["Источник 1.", "Источник 6."]
    assert len(fallbacks) == 1
    assert fallbacks[0].data is result
    assert fallbacks[0].used_fallback is True
    assert fallbacks[0].fallback_reason == "input_budget"
    assert fallbacks[0].section_count == 2
    assert fallbacks[0].estimated_input_tokens == sectioning_module.estimate_tokens(
        expected_payload
    )
    assert fallbacks[0].estimated_input_tokens > budget
    assert [(row.source_seq, row.target_seqs) for row in result.alignments] == [
        (1, [1]),
        (2, [2]),
        (3, [3, 4]),
        (4, [5]),
        (5, [6]),
        (6, [7, 8]),
        (7, [9]),
        (8, [10]),
        (9, [11]),
        (10, [11]),
    ]


def test_align_chapter_validates_merged_chapter_invariants_after_fallback():
    sources = source_paragraphs(2)
    targets = ["Текст."] * 3
    data = {"alignments": [{"source_seq": 1, "target_seqs": [1]}], "missing_source_quotes": []}

    def run(argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        if len(root.find("source_paragraphs")) == 2:
            raise AssertionError("chapter call must be skipped on input budget overflow")
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    with (
        OmpClient(subprocess_runner=run) as client,
        pytest.raises(
            AlignmentInvariantError,
        ) as caught,
    ):
        alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=sources,
            target_paragraphs=targets,
            section_slices=[
                make_slice(sources[:1], targets[:2]),
                make_slice(sources[1:], targets[2:]),
            ],
            input_budget=1,
        )

    assert caught.value.offending_source_seqs == (1, 2)


def test_align_chapter_falls_back_to_sections_when_chapter_call_truncates():
    observed = []
    section_a_data = {
        "alignments": [{"source_seq": 1, "target_seqs": [1]}],
        "missing_source_quotes": [],
    }
    section_b_data = {
        "alignments": [{"source_seq": 1, "target_seqs": [1]}],
        "missing_source_quotes": [],
    }

    def run(argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        source_paragraphs_node = root.find("source_paragraphs")
        if len(source_paragraphs_node) == 2:
            observed.append("chapter")
            return subprocess.CompletedProcess(argv, 0, truncated_worker_stream(), b"")
        first_source = source_paragraphs_node[0].text
        observed.append(first_source)
        data = section_a_data if first_source == "Источник 1." else section_b_data
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    fallbacks = []
    sources = source_paragraphs(2)
    with OmpClient(subprocess_runner=run) as client:
        result = alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=sources,
            target_paragraphs=["Текст.", "Текст."],
            section_slices=[
                make_slice(sources[:1], ["Текст."]),
                make_slice(sources[1:], ["Текст."]),
            ],
            input_budget=10**6,
            on_overflow_fallback=fallbacks.append,
        )

    assert observed == ["chapter", "Источник 1.", "Источник 2."]
    assert len(fallbacks) == 1
    assert fallbacks[0].fallback_reason == "truncation"
    assert fallbacks[0].section_count == 2
    assert [(row.source_seq, row.target_seqs) for row in result.alignments] == [
        (1, [1]),
        (2, [2]),
    ]


@pytest.mark.parametrize("section_kind", ["none", "empty", "single"])
def test_align_chapter_reraises_truncation_when_cannot_split_into_multiple_sections(
    section_kind,
):
    calls = []
    sources = source_paragraphs(2)
    if section_kind == "none":
        slices = None
    elif section_kind == "empty":
        slices = ()
    else:
        slices = [make_slice(sources, ["Текст.", "Текст."])]

    def run(argv, **kwargs):
        calls.append(True)
        return subprocess.CompletedProcess(argv, 0, truncated_worker_stream(), b"")

    with OmpClient(subprocess_runner=run) as client, pytest.raises(WorkerTruncationError):
        alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=sources,
            target_paragraphs=["Текст.", "Текст."],
            section_slices=slices,
            input_budget=1,
        )

    assert calls == [True]


@pytest.mark.parametrize("mismatch", ["source", "target"])
def test_align_chapter_rejects_mismatched_section_slices_before_worker_call(mismatch):
    calls = []
    sources = source_paragraphs(4)
    targets = ["Текст."] * 4
    sections = (
        [make_slice(sources[:2], targets[:2]), make_slice(sources[2:], targets[2:3])]
        if mismatch == "target"
        else [make_slice(sources[:2], targets[:2]), make_slice(sources[1:], targets[2:])]
    )

    def run(argv, **kwargs):
        calls.append(True)
        return subprocess.CompletedProcess(argv, 0, worker_stream(data={}), b"")

    with OmpClient(subprocess_runner=run) as client, pytest.raises(ValueError):
        alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=sources,
            target_paragraphs=targets,
            section_slices=sections,
        )

    assert calls == []


def test_align_chapter_rejects_section_fallback_truncation():
    calls = []
    sources = source_paragraphs(2)

    def run(argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        source_paragraphs_node = root.find("source_paragraphs")
        if len(source_paragraphs_node) == 2:
            calls.append("chapter")
            return subprocess.CompletedProcess(argv, 0, truncated_worker_stream(), b"")
        calls.append("section")
        return subprocess.CompletedProcess(argv, 0, truncated_worker_stream(), b"")

    with OmpClient(subprocess_runner=run) as client, pytest.raises(WorkerTruncationError):
        alignment_module.align_chapter(
            client=client,
            model_selector=SELECTOR,
            source_paragraphs=sources,
            target_paragraphs=["Текст.", "Текст."],
            section_slices=[
                make_slice(sources[:1], ["Текст."]),
                make_slice(sources[1:], ["Текст."]),
            ],
            input_budget=10**6,
        )

    assert calls == ["chapter", "section"]


@pytest.mark.parametrize("heading, first", [(None, True), (" \t", True), ("第1章", False)])
def test_draft_without_section_heading_never_consumes_first_body_paragraph(heading, first):
    def run(argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        assert root.find("source/chapter_heading") is None
        return subprocess.CompletedProcess(argv, 0, worker_stream(text="Луна.\nСнег."), b"")

    with OmpClient(subprocess_runner=run) as client:
        result = translation.draft_section(
            client=client,
            model_selector=SELECTOR,
            target_lang="ru",
            source_paragraphs=source_paragraphs(2),
            original_heading=heading,
            is_first_section=first,
        )
    assert result.translated_heading is None
    assert result.paragraphs == ["Луна.", "Снег."]
