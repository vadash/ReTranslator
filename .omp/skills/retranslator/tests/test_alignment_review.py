import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from retranslator import alignment as alignment_module
from retranslator import translation
from retranslator.alignment import AlignmentInvariantError, validate_alignment
from retranslator.contracts import AlignmentOut, AlignmentRow
from retranslator.omp_client import OmpClient
from retranslator.translation import DraftFormatError, parse_draft_output


def test_chapter_heading_is_separate_from_body():
    assert parse_draft_output(
        "Глава 1. Первая встреча\n\nЛуна взошла.\n\nСнег прекратился.",
        expect_heading=True,
    ) == ("Глава 1. Первая встреча", ["Луна взошла.", "Снег прекратился."])


@pytest.mark.parametrize("text", ["", "  ", "Глава 1", "<chapter_heading> </chapter_heading>\nТекст."])
def test_missing_heading_or_body_is_structural_failure(text):
    with pytest.raises(DraftFormatError):
        parse_draft_output(text, expect_heading=True)


@pytest.mark.parametrize("raw, expected", [
    (" — Привет.\r\n— Пока.\r\n\r\n***\r\nТишина. ",
     ["— Привет.", "— Пока.", "***", "Тишина."]),
    ("Первый.\n \nВторой.", ["Первый.", "Второй."]),
])
def test_single_line_dialogue_and_blank_lines_follow_source_paragraph_convention(raw, expected):
    assert translation.split_unmarked_paragraphs(raw) == expected


def test_echoed_heading_wrapper_is_removed():
    assert parse_draft_output(
        "<chapter_heading> Глава 1 </chapter_heading>\nТекст.", expect_heading=True,
    ) == ("Глава 1", ["Текст."])


def test_without_heading_every_paragraph_remains_body():
    assert parse_draft_output("Первая.\nВторая.", expect_heading=False) == (
        None, ["Первая.", "Вторая."],
    )


def test_empty_body_without_heading_is_rejected():
    with pytest.raises(DraftFormatError):
        parse_draft_output(" \r\n ", expect_heading=False)


@pytest.mark.parametrize("language, expected", [
    ("ru", True), (" RU-ru ", True), ("ru-Cyrl", True),
    ("russian", False), ("en", False), ("de", False), ("", False),
])
def test_russian_language_tags_select_literary_defaults(language, expected):
    assert translation.is_russian_target(language) is expected


@pytest.mark.parametrize("heading, first, expected", [
    (" 第1章 初遇 ", True, "第1章 初遇"), ("第1章 初遇", False, None),
    (" \t ", True, None), (None, True, None),
])
def test_draft_payload_escapes_source_and_separates_reference_context(heading, first, expected):
    source = [translation.SourceParagraph(41, "月亮 <升起> & 雪停了。", False)]
    root = ElementTree.fromstring(translation.build_draft_user_payload(
        target_lang="de", source_paragraphs=source, original_heading=heading,
        is_first_section=first, preceding_draft_paragraphs=["Fortsetzung & mehr"],
        previous_translation_paragraphs=["Vorher <damals>"],
    ))
    assert [node.tag for node in root] == [
        "target_language", "previous_translation", "preceding_draft", "source",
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
        "type": "message_end", "message": {
            "role": "assistant", "provider": "opencode-go", "model": "deepseek-v4.1-flash",
            "stopReason": "stop" if data is None else "toolUse", "usage": {"output": 17},
            "content": [{"type": "text", "text": text}],
        },
    }
    events = [{"type": "agent_start"}, message]
    if data is not None:
        events.append({
            "type": "tool_execution_end", "toolName": "yield", "isError": False,
            "result": {"details": {
                "status": "success", "type": "result", "data": data, "schemaOverridden": False,
            }},
        })
    events.append({"type": "agent_end", "isTerminal": True})
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


@pytest.mark.parametrize("language", ["ru", "en", "de", "fr", "es", "ja"])
def test_draft_uses_packaged_prompt_and_utf8_stdin(language):
    def run(argv, **kwargs):
        prompt = Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        payload = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        assert payload.findtext("target_language") == language
        assert payload.findtext("source/chapter_heading") == "第1章 初遇"
        if language == "ru":
            assert translation.FROZEN_RUSSIAN_HUMANIZER in prompt
            for rule in ("Паллад", "§49", "ё", "ты", "вы", "—", "«", "„"):
                assert rule in prompt
        else:
            for rule in ("Паллад", "§49", "ё", "ты", "вы", "—", "«", "„", "Проверь про себя"):
                assert rule not in prompt
        return subprocess.CompletedProcess(
            argv, 0, worker_stream(text="Глава 1\nЛуна взошла.\nСнег прекратился."), b"",
        )

    with OmpClient(subprocess_runner=run) as client:
        result = translation.draft_section(
            client=client, model_selector=SELECTOR, target_lang=language,
            source_paragraphs=[translation.SourceParagraph(1, "月亮升起来了。", False)],
            original_heading="第1章 初遇",
        )
    assert result == translation.DraftResult(
        "Глава 1", ["Луна взошла.", "Снег прекратился."], 17, 1,
    )


def source_paragraphs(count):
    return [translation.SourceParagraph(seq, f"Источник {seq}.", False)
            for seq in range(1, count + 1)]


def alignment_rows(rows, missing=()):
    return AlignmentOut(
        alignments=[AlignmentRow(source_seq=seq, target_seqs=targets) for seq, targets in rows],
        missing_source_quotes=list(missing),
    )


@pytest.mark.parametrize("rows, source_count, target_count", [
    ([(1, [1]), (2, [2])], 2, 2),
    ([(1, [1, 2, 3]), (2, [4])], 2, 4),
    ([(1, [1]), (2, [1]), (3, [2])], 3, 2),
    ([(1, [1, 2]), (2, [2, 3])], 2, 3),
])
def test_valid_splits_merges_and_boundary_shares(rows, source_count, target_count):
    alignment = alignment_rows(rows)
    assert validate_alignment(alignment, source_paragraphs(source_count),
                              ["Текст."] * target_count) is alignment


@pytest.mark.parametrize("rows, source_count, target_count, missing, offending", [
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
])
def test_alignment_rejects_structural_coverage_and_order_defects(
    rows, source_count, target_count, missing, offending,
):
    with pytest.raises(AlignmentInvariantError) as caught:
        validate_alignment(alignment_rows(rows, missing), source_paragraphs(source_count),
                           ["Текст."] * target_count)
    assert caught.value.violations
    assert offending <= set(caught.value.offending_source_seqs)
    assert caught.value.offending_source_seqs == tuple(sorted(set(caught.value.offending_source_seqs)))
    assert all(1 <= seq <= source_count for seq in caught.value.offending_source_seqs)


@pytest.mark.parametrize("target", ["***", "---", "* * *", "— — —", "===", "◇◇◇"])
def test_scene_breaks_survive_alignment(target):
    alignment = alignment_rows([(1, [1])])
    assert validate_alignment(
        alignment, [translation.SourceParagraph(1, "***", True)], [target],
    ) is alignment


@pytest.mark.parametrize("targets", [["Обычный абзац."], ["***", "Обычный абзац."]])
def test_every_target_of_source_scene_break_must_remain_a_scene_break(targets):
    with pytest.raises(AlignmentInvariantError) as caught:
        validate_alignment(
            alignment_rows([(1, list(range(1, len(targets) + 1)))]),
            [translation.SourceParagraph(1, "***", True)], targets,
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
    assert validate_alignment(alignment, source_paragraphs(len(rows)),
                              ["Текст."] * target_count) is alignment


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
        validate_alignment(alignment_rows(rows), source_paragraphs(len(case[0])),
                           ["Текст."] * target_count)


@settings(max_examples=60, deadline=None, derandomize=True)
@given(st.integers(min_value=2, max_value=30))
def test_generated_backward_jumps_always_fail(count):
    rows = [(seq, [seq]) for seq in range(1, count + 1)]
    rows[-1][1][:], rows[-2][1][:] = rows[-2][1][:], rows[-1][1][:]
    with pytest.raises(AlignmentInvariantError):
        validate_alignment(alignment_rows(rows), source_paragraphs(count), ["Текст."] * count)


def test_alignment_payload_numbers_both_sequences_locally_and_independently():
    root = ElementTree.fromstring(alignment_module.build_alignment_user_payload(
        [translation.SourceParagraph(41, "月亮 <升起> & 雪停了。", False),
         translation.SourceParagraph(42, "***", True)],
        ["Луна.", "Снег.", "***"],
    ))
    source = root.find("source_paragraphs")
    target = root.find("target_paragraphs")
    assert [paragraph.attrib["seq"] for paragraph in source] == ["1", "2"]
    assert [paragraph.attrib["seq"] for paragraph in target] == ["1", "2", "3"]
    assert source[0].text == "月亮 <升起> & 雪停了。"
    assert target[1].text == "Снег."
    assert source[1].attrib["is_scene_break"] == "true"


def test_structured_alignment_uses_real_worker_contract_and_canonical_storage_data():
    data = {"alignments": [{"source_seq": 1, "target_seqs": [1, 2]}],
            "missing_source_quotes": []}

    def run(argv, **kwargs):
        prompt = Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        assert "missing_source_quotes" in prompt
        schema = json.loads(Path(argv[argv.index("--output-schema") + 1]).read_text(encoding="utf-8"))
        assert "alignments" in schema["properties"]
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        assert len(root.find("source_paragraphs")) == 1
        assert len(root.find("target_paragraphs")) == 2
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    with OmpClient(subprocess_runner=run) as client:
        result = alignment_module.align_chapter(
            client=client, model_selector=SELECTOR, source_paragraphs=source_paragraphs(1),
            target_paragraphs=["Луна.", "Снег."],
        )
    assert alignment_module.alignment_to_json_data(result) == data


def test_worker_alignment_is_validated_before_returning():
    data = {"alignments": [{"source_seq": 1, "target_seqs": [2]}],
            "missing_source_quotes": []}

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, worker_stream(data=data), b"")

    with OmpClient(subprocess_runner=run) as client, pytest.raises(AlignmentInvariantError):
        alignment_module.align_chapter(
            client=client, model_selector=SELECTOR, source_paragraphs=source_paragraphs(1),
            target_paragraphs=["Луна."],
        )


def test_paragraph_ids_cannot_leak_into_unmarked_draft():
    with pytest.raises(DraftFormatError, match="paragraph IDs"):
        parse_draft_output("[C0001_P001] Луна взошла.", expect_heading=False)


@pytest.mark.parametrize("text", ["", "--", "* *", "ordinary prose", "*** word", "* - *"])
def test_scene_break_detection_does_not_accept_prose_or_short_runs(text):
    assert not alignment_module.is_scene_break_text(text)


def test_russian_humanizer_keeps_frozen_editorial_wording():
    expected = (
        "Проверь про себя, как фраза звучит по-русски. Освободи её от калек и канцелярита, "
        "если они чужды говорящему. В обычной речи «он кивнул» звучит естественнее, чем "
        "«он произвёл кивок», а в указе «настоящим повелеваю» уместно. Сохраняй ритм и "
        "нарочитые шероховатости. Испуганное «Я… я не знаю» не приглаживай до «Не знаю». "
        "Следи за интонацией реплик и дистанцией между собеседниками. Не меняй имя на "
        "«юношу» ради разнообразия и не объясняй намёк за автора."
    )
    prompt = translation.get_draft_prompt_resource("ru").read_text(encoding="utf-8")
    assert expected in prompt
    assert translation.FROZEN_RUSSIAN_HUMANIZER == expected


def test_missing_quote_localizes_structural_retry_to_its_source_paragraph():
    sources = [translation.SourceParagraph(41, "月亮升起来了。", False),
               translation.SourceParagraph(42, "雪停了。", False),
               translation.SourceParagraph(43, "风静了。", False)]
    with pytest.raises(AlignmentInvariantError) as caught:
        validate_alignment(alignment_rows([(1, [1]), (2, [2]), (3, [3])], ["雪停了。"]),
                           sources, ["Луна.", "Снег.", "Ветер."])
    assert caught.value.offending_source_seqs == (2,)


@pytest.mark.parametrize("heading, first", [(None, True), (" \t", True), ("第1章", False)])
def test_draft_without_section_heading_never_consumes_first_body_paragraph(heading, first):
    def run(argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"].decode("utf-8"))
        assert root.find("source/chapter_heading") is None
        return subprocess.CompletedProcess(argv, 0, worker_stream(text="Луна.\nСнег."), b"")

    with OmpClient(subprocess_runner=run) as client:
        result = translation.draft_section(
            client=client, model_selector=SELECTOR, target_lang="ru",
            source_paragraphs=source_paragraphs(2), original_heading=heading, is_first_section=first,
        )
    assert result.translated_heading is None
    assert result.paragraphs == ["Луна.", "Снег."]
