from contextlib import closing
from typing import Literal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from retranslator import store
from retranslator.constants import PROMPT_FRAMING_OVERHEAD_TOKENS
from retranslator.sectioning import (
    CalibrationSample,
    compute_section_cap,
    estimate_paragraphs_units,
    estimate_source_units,
    estimate_tokens,
    parse_token_budget,
    plan_sections,
)
from retranslator.translation import SourceParagraph

_SURROGATE_CATEGORIES: tuple[Literal["Cs"], ...] = ("Cs",)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(8000, 8000), ("8000", 8000), ("16k", 16000), ("16K", 16000), (" 2k ", 2000)],
)
def test_parse_token_budget_accepts_positive_integers_and_k_suffix(raw, expected):
    assert parse_token_budget(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [0, -1, "0", "-5", "16kb", "k", "", "1.5k", "abc", None],
)
def test_parse_token_budget_rejects_invalid_and_nonpositive_values(raw):
    with pytest.raises((TypeError, ValueError)):
        parse_token_budget(raw)


def test_source_units_convert_scripts_to_cjk_equivalent_scale():
    assert estimate_source_units("字" * 600) == pytest.approx(600.0)
    assert estimate_source_units("a" * 2400) == pytest.approx(600.0)
    assert estimate_source_units("ж" * 1200) == pytest.approx(600.0)


@pytest.mark.parametrize(
    "paragraph_text",
    ["字" * 100, "a" * 400, "ж" * 200],
)
def test_alphabetic_chapters_are_not_micro_sliced(paragraph_text):
    paragraphs = [SourceParagraph(seq, paragraph_text, False) for seq in range(1, 7)]

    assert estimate_paragraphs_units(paragraphs) == pytest.approx(600.0)
    assert len(plan_sections(paragraphs, 600)) == 1


def test_token_estimator_uses_script_weights_and_framing_overhead():
    assert estimate_tokens("a" * 400, framing_overhead=0) == 100
    assert estimate_tokens("字" * 100, framing_overhead=0) == 100
    assert estimate_tokens("ж" * 200, framing_overhead=0) == 100
    assert estimate_tokens("", framing_overhead=0) == 0
    assert estimate_tokens("") == PROMPT_FRAMING_OVERHEAD_TOKENS
    assert estimate_tokens("a" * 400) >= PROMPT_FRAMING_OVERHEAD_TOKENS + 100


def test_plan_sections_balances_units_instead_of_greedy_remainder():
    paragraphs = [SourceParagraph(seq, "a" * 400, False) for seq in range(1, 10)]

    sections = plan_sections(paragraphs, 600)

    assert [len(section) for section in sections] == [4, 5]


def test_plan_sections_snaps_split_to_nearby_scene_break():
    texts = ["a" * 400] * 4 + ["***"] + ["a" * 400] * 5
    paragraphs = [SourceParagraph(seq, text, text == "***") for seq, text in enumerate(texts, 1)]

    sections = plan_sections(paragraphs, 600)

    assert len(sections) == 2
    assert sections[0][-1].is_scene_break is True
    assert [p for section in sections for p in section] == paragraphs


def test_plan_sections_snaps_when_scene_break_after_boundary_is_within_window():
    # Ideal boundary lands at index 5 (400.75 of 800.75 units); scene break at index 2
    # has after-boundary 3, which is within ±2 paragraphs of boundary 5.
    texts = ["a" * 400] * 2 + ["***"] + ["a" * 400] * 6
    paragraphs = [SourceParagraph(seq, text, text == "***") for seq, text in enumerate(texts, 1)]

    sections = plan_sections(paragraphs, 600)

    assert [len(section) for section in sections] == [3, 6]
    assert sections[0][-1].is_scene_break is True
    assert [p for section in sections for p in section] == paragraphs


def test_plan_sections_handles_empty_and_single_paragraph_inputs():
    assert plan_sections([], 600) == []
    only = [SourceParagraph(1, "short", False)]
    assert plan_sections(only, 1) == [only]


@settings(max_examples=80, deadline=None, derandomize=True)
@given(
    st.lists(
        st.tuples(
            st.text(
                alphabet=st.characters(blacklist_categories=_SURROGATE_CATEGORIES), max_size=40
            ),
            st.booleans(),
        ),
        min_size=0,
        max_size=25,
    ),
    st.integers(min_value=1, max_value=80),
    st.integers(min_value=0, max_value=3),
)
def test_plan_sections_partitions_input_in_order_without_empty_sections(items, target_units, snap):
    paragraphs = [SourceParagraph(seq, text, scene) for seq, (text, scene) in enumerate(items, 1)]

    sections = plan_sections(paragraphs, target_units, snap_paragraphs=snap)

    assert all(section for section in sections)
    assert [p for section in sections for p in section] == paragraphs
    assert sum(len(section) for section in sections) == len(paragraphs)


def test_compute_section_cap_tightens_downward_from_median_ratio():
    samples = [
        CalibrationSample(1.0, 30),
        CalibrationSample(1.0, 40),
        CalibrationSample(1.0, 50),
    ]

    decision = compute_section_cap(samples, 16_000)

    assert decision.cap_units == 300
    assert decision.sample_count == 3
    assert decision.median_ratio == pytest.approx(40.0)
    assert decision.adjusted is True


def test_compute_section_cap_never_exceeds_default_and_has_cold_start():
    generous = [
        CalibrationSample(1.0, 10),
        CalibrationSample(1.0, 10),
        CalibrationSample(1.0, 10),
    ]
    cold = [CalibrationSample(1.0, 30), CalibrationSample(1.0, 40)]

    capped = compute_section_cap(generous, 16_000)
    cold_decision = compute_section_cap(cold, 16_000)

    assert capped.cap_units == 600
    assert capped.median_ratio == pytest.approx(10.0)
    assert capped.adjusted is False
    assert cold_decision.cap_units == 600
    assert cold_decision.sample_count == 2
    assert cold_decision.median_ratio is None
    assert cold_decision.adjusted is False


def test_compute_section_cap_keeps_cap_at_least_one():
    samples = [CalibrationSample(1.0, 100_000) for _ in range(3)]

    assert compute_section_cap(samples, 16_000).cap_units == 1


def _database(tmp_path):
    conn = store.open_writer(tmp_path / "book.db")
    store.init_schema(conn)
    with store.write_transaction(conn):
        conn.execute("INSERT INTO book_meta (id) VALUES (1)")
    return conn


def test_record_and_load_calibration_samples_filter_validity_and_window(tmp_path):
    with closing(_database(tmp_path)) as conn:
        assert (
            store.record_calibration_sample(
                conn, model_id="m1", role="draft", source_units=1.0, reported_output_tokens=40
            )
            is True
        )
        assert (
            store.record_calibration_sample(
                conn, model_id="m1", role="draft", source_units=0.0, reported_output_tokens=40
            )
            is False
        )
        assert (
            store.record_calibration_sample(
                conn, model_id="m1", role="draft", source_units=10.0, reported_output_tokens=0
            )
            is False
        )
        for tokens in range(1, 26):
            assert (
                store.record_calibration_sample(
                    conn,
                    model_id="m1",
                    role="draft",
                    source_units=1.0,
                    reported_output_tokens=tokens,
                )
                is True
            )
        with pytest.raises(ValueError):
            store.record_calibration_sample(
                conn, model_id="m1", role="review", source_units=1.0, reported_output_tokens=5
            )

        loaded = store.load_calibration_samples(conn, model_id="m1", role="draft")

    assert len(loaded) == 20
    assert loaded[0] == CalibrationSample(1.0, 25)
    assert loaded[-1] == CalibrationSample(1.0, 6)
    assert all(sample.source_units > 0 and sample.reported_output_tokens > 0 for sample in loaded)


def test_calibration_samples_are_isolated_by_model_and_role(tmp_path):
    with closing(_database(tmp_path)) as conn:
        store.record_calibration_sample(
            conn, model_id="m1", role="draft", source_units=2.0, reported_output_tokens=80
        )
        store.record_calibration_sample(
            conn, model_id="m1", role="edit", source_units=2.0, reported_output_tokens=20
        )
        store.record_calibration_sample(
            conn, model_id="m2", role="draft", source_units=2.0, reported_output_tokens=60
        )

        assert store.load_calibration_samples(conn, model_id="m1", role="draft") == [
            CalibrationSample(2.0, 80)
        ]
        assert store.load_calibration_samples(conn, model_id="m1", role="edit") == [
            CalibrationSample(2.0, 20)
        ]
        assert store.load_calibration_samples(conn, model_id="m3", role="draft") == []
        assert store.load_calibration_samples(conn, model_id="m1", role="draft", limit=0) == []


def test_update_book_budgets_updates_only_supplied_fields(tmp_path):
    with closing(_database(tmp_path)) as conn:
        store.update_book_budgets(conn, input_budget=8_000, output_budget=4_000)
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (8_000, 4_000)

        store.update_book_budgets(conn, input_budget=12_000)
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (12_000, 4_000)

        store.update_book_budgets(conn)
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (12_000, 4_000)


def _write_book(tmp_path, name="novel.txt"):
    source = tmp_path / name
    source.write_text("Chapter 1\nFirst paragraph.\nSecond paragraph.\n", encoding="utf-8")
    return source


def test_prepare_persists_budgets_and_uses_defaults(tmp_path):
    from retranslator.prepare import prepare_book

    source = _write_book(tmp_path)
    prepare_book(source, input_budget=8_000, output_budget=4_000)
    with closing(store.open_readonly(store.WorkspacePaths.for_book(source).db_path)) as conn:
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (8_000, 4_000)

    other = _write_book(tmp_path, "defaults.txt")
    prepare_book(other)
    with closing(store.open_readonly(store.WorkspacePaths.for_book(other).db_path)) as conn:
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (16_000, 16_000)


def test_cli_prepare_parses_budget_flags_and_rejects_invalid(tmp_path, capsys):
    from retranslator.__main__ import main

    source = _write_book(tmp_path)
    assert main(["prepare", str(source), "--input", "8k", "--output", "4k"]) == 0
    with closing(store.open_readonly(store.WorkspacePaths.for_book(source).db_path)) as conn:
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (8_000, 4_000)

    bad = _write_book(tmp_path, "bad.txt")
    assert main(["prepare", str(bad), "--input", "nope"]) == 1
    assert "error:" in capsys.readouterr().err
    assert not store.WorkspacePaths.for_book(bad).db_path.exists()


def test_translate_updates_book_budgets_when_supplied(tmp_path):
    from retranslator.prepare import prepare_book
    from retranslator.runner import run_translation

    source = _write_book(tmp_path)
    prepare_book(source, translation_model="m1")
    paths = store.WorkspacePaths.for_book(source)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute("UPDATE chapters SET origin = 'seed'")

    run_translation(
        paths.book_path, input_budget=8_000, output_budget=4_000, client=object(), auto=True
    )
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (8_000, 4_000)

    run_translation(paths.book_path, client=object(), auto=True)
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute(
            "SELECT input_budget, output_budget FROM book_meta WHERE id = 1"
        ).fetchone() == (8_000, 4_000)
