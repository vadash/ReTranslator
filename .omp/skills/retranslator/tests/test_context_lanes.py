from contextlib import closing
from dataclasses import replace
from xml.etree import ElementTree

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from retranslator import glossary, store, translation
from retranslator.context import (
    BookContext,
    ChapterContext,
    DialogueContextEntry,
    GlossaryContextEntry,
    HistorySummaryEntry,
    build_chapter_context,
    dialogue_entry_token_cost,
    glossary_entry_token_cost,
    history_entry_token_cost,
    pack_dialogue_lane,
    pack_glossary_lane,
    pack_history_lane,
    pack_previous_translation_lane,
)
from retranslator.contracts import (
    MemoryAlias,
    MemoryCharacterFact,
    MemoryDialogueRecord,
    MemoryOut,
    MemoryTerm,
)
from retranslator.export import GlossaryRow
from retranslator.sectioning import estimate_tokens


@pytest.fixture
def database(tmp_path):
    db_path = tmp_path / "book.db"
    with closing(store.open_writer(db_path)) as conn:
        store.init_schema(conn)
        with store.write_transaction(conn):
            conn.execute("INSERT INTO book_meta (id, target_lang) VALUES (1, 'ru')")
        yield conn, db_path


def _add_chapter(conn, chapter_num, *, original_heading=None):
    with store.write_transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO chapters (chapter_num, original_heading) VALUES (?, ?)",
            (chapter_num, original_heading or f"Chapter {chapter_num}"),
        )


def _commit(conn, chapter_num, memory):
    _add_chapter(conn, chapter_num)
    with store.write_transaction(conn):
        return glossary.apply_chapter_memory_replacement(
            conn, chapter_num=chapter_num, memory=memory
        )


def _set_final_prose(conn, chapter_num, paragraphs):
    _add_chapter(conn, chapter_num)
    with store.write_transaction(conn):
        conn.execute(
            "UPDATE chapters SET final_prose = ?, translation_status = 'translated' "
            "WHERE chapter_num = ?",
            ("\n\n".join(paragraphs), chapter_num),
        )


def _build(conn, chapter_num, source_text, overrides=(), **kwargs):
    return build_chapter_context(
        conn,
        chapter_num=chapter_num,
        source_text=source_text,
        overrides=overrides,
        **kwargs,
    )


def test_out_of_order_backfill_withholds_future_alias_identity_and_dialogue(database):
    conn, _ = database
    for chapter_num in range(101, 151):
        memory = MemoryOut()
        if chapter_num == 101:
            memory = MemoryOut(
                terms=[
                    MemoryTerm(
                        source="Morgana",
                        target="Моргана",
                        type="character",
                        notes="ancient witch",
                        gender="f",
                        speech="cold",
                        address_rules="formal",
                    )
                ],
                character_facts=[
                    MemoryCharacterFact(
                        character_source="Morgana",
                        fact_text="Morgana bargained with the queen.",
                    )
                ],
            )
        elif chapter_num == 140:
            memory = MemoryOut(
                aliases=[
                    MemoryAlias(
                        source_alias="The Witch",
                        target_alias="Ведьма",
                        canonical_source="Morgana",
                    )
                ],
                character_facts=[
                    MemoryCharacterFact(
                        character_source="Morgana",
                        fact_text="Morgana revealed her true name.",
                    )
                ],
                dialogue_records=[
                    MemoryDialogueRecord(
                        source_speaker_form="Morgana",
                        source_addressee_form="Queen",
                        speaker_canonical_source="Morgana",
                        register="vy",
                        title_used="Your Majesty",
                        source_excerpt="Morgana bowed.",
                        russian_excerpt="Моргана поклонилась.",
                    )
                ],
                summary_l0="Morgana was unmasked.",
            )
        elif chapter_num == 145:
            memory = MemoryOut(
                character_facts=[
                    MemoryCharacterFact(
                        character_source="Morgana",
                        fact_text="Morgana broke the pact.",
                    )
                ]
            )
        _commit(conn, chapter_num, memory)

    _commit(
        conn,
        70,
        MemoryOut(
            dialogue_records=[
                MemoryDialogueRecord(
                    source_speaker_form="Morgana",
                    source_addressee_form="Hero",
                    speaker_canonical_source="Morgana",
                    register="ty",
                    source_excerpt="Morgana spoke.",
                    russian_excerpt="Моргана заговорила.",
                )
            ],
            summary_l0="An old secret.",
        ),
    )

    context = _build(conn, 80, "The Witch walked into the hall.")

    assert context.previous_translation_paragraphs == ()
    assert context.earlier_dialogue == ()
    assert context.history_summaries == ()
    assert len(context.glossary_entries) == 1
    entry = context.glossary_entries[0]
    assert entry.source == "The Witch"
    assert entry.target == "Ведьма"
    assert entry.priority == "alias"
    assert entry.entity_type == "other"
    assert entry.canonical_source is None
    assert entry.canonical_target is None
    assert entry.notes is None
    assert entry.gender is None
    assert entry.speech is None
    assert entry.address_rules is None
    assert entry.facts == ()

    for chapter_num, summary in (
        (75, "Chapter 75 summary."),
        (77, "Chapter 77."),
        (78, "Chapter 78."),
        (79, "Chapter 79."),
    ):
        _commit(
            conn,
            chapter_num,
            MemoryOut(
                terms=[MemoryTerm(source=f"Term{chapter_num}", target=f"Терм{chapter_num}")],
                summary_l0=summary,
            ),
        )
    _set_final_prose(conn, 79, ["Ночь опустилась.", "Ветер стих."])

    context = _build(conn, 80, "The Witch walked into the hall.")

    assert context.previous_translation_paragraphs == ("Ночь опустилась.", "Ветер стих.")
    assert [item.chapter_num for item in context.history_summaries] == [77, 78, 79]
    assert [item.summary for item in context.history_summaries] == [
        "Chapter 77.",
        "Chapter 78.",
        "Chapter 79.",
    ]
    assert context.earlier_dialogue == ()

    revealed = _build(conn, 141, "The Witch arrived.")

    assert len(revealed.glossary_entries) == 1
    revealed_entry = revealed.glossary_entries[0]
    assert revealed_entry.source == "The Witch"
    assert revealed_entry.target == "Ведьма"
    assert revealed_entry.priority == "alias"
    assert revealed_entry.entity_type == "character"
    assert revealed_entry.canonical_source == "Morgana"
    assert revealed_entry.canonical_target == "Моргана"
    assert revealed_entry.notes == "ancient witch"
    assert revealed_entry.gender == "f"
    assert revealed_entry.speech == "cold"
    assert revealed_entry.address_rules == "formal"
    assert revealed_entry.facts == (
        "Morgana revealed her true name.",
        "Morgana bargained with the queen.",
    )
    assert "Morgana broke the pact." not in revealed_entry.facts
    assert revealed.earlier_dialogue
    first_dialogue = revealed.earlier_dialogue[0]
    assert first_dialogue.chapter_num == 140
    assert first_dialogue.speaker == "Morgana"
    assert first_dialogue.addressee == "Queen"
    assert first_dialogue.format_header() == "Morgana → Queen [vy; Your Majesty]"
    assert first_dialogue.is_pair_match is False
    assert first_dialogue.source_excerpt == "Morgana bowed."
    assert first_dialogue.target_excerpt == "Моргана поклонилась."
    assert {record.chapter_num for record in revealed.earlier_dialogue} == {70, 140}


def test_glossary_override_shadows_database_and_never_leaks_alias_identity(database):
    conn, _ = database
    _commit(
        conn,
        1,
        MemoryOut(
            terms=[MemoryTerm(source="Alice", target="Алиса", type="character", notes="db note")],
            aliases=[MemoryAlias(source_alias="The Witch", target_alias="Ведьма")],
            character_facts=[
                MemoryCharacterFact(character_source="Alice", fact_text="Alice is brave.")
            ],
        ),
    )
    overrides = (GlossaryRow("Alice", "Алиса-переопределение", "character", "disk note"),)

    context = _build(conn, 2, "Alice met The Witch.", overrides=overrides)

    by_source = {entry.source: entry for entry in context.glossary_entries}
    assert by_source["Alice"].target == "Алиса-переопределение"
    assert by_source["Alice"].priority == "override"
    assert by_source["Alice"].notes == "disk note"
    assert by_source["Alice"].facts == ()
    assert (
        len([entry for entry in context.glossary_entries if entry.source.casefold() == "alice"])
        == 1
    )
    assert by_source["The Witch"].priority == "alias"
    assert by_source["The Witch"].canonical_source is None
    assert by_source["The Witch"].facts == ()


def test_glossary_lane_drops_verbose_fields_before_matched_pairs_and_adds_recent():
    huge_notes = "very long note " * 400
    entries = (
        GlossaryContextEntry(
            source="OverrideTerm",
            target="Переопределение",
            entity_type="other",
            priority="override",
            notes=huge_notes,
        ),
        GlossaryContextEntry(
            source="MatchedTerm",
            target="Термин",
            entity_type="character",
            priority="matched",
            notes=huge_notes,
            gender="f",
            facts=("fact " * 300,),
        ),
        GlossaryContextEntry(
            source="RecentTerm",
            target="Недавний",
            entity_type="character",
            priority="recent",
            notes=huge_notes,
        ),
    )
    bare_entries = tuple(
        replace(entry, notes=None, gender=None, speech=None, address_rules=None, facts=())
        for entry in entries
    )
    matched_bare_cost = sum(
        glossary_entry_token_cost(entry) for entry in bare_entries if entry.priority != "recent"
    )
    budget = matched_bare_cost + 5

    packed = pack_glossary_lane(entries, budget)

    packed_sources = [entry.source for entry in packed]
    assert "OverrideTerm" in packed_sources
    assert "MatchedTerm" in packed_sources
    assert sum(glossary_entry_token_cost(entry) for entry in packed) <= budget
    for entry in packed:
        if entry.source in {"OverrideTerm", "MatchedTerm"}:
            assert entry.notes is None
            assert entry.facts == ()

    roomy = pack_glossary_lane(entries, 10_000)
    assert [entry.source for entry in roomy] == [
        "OverrideTerm",
        "MatchedTerm",
        "RecentTerm",
    ]
    assert roomy[0].notes == huge_notes
    assert roomy[2].priority == "recent"


def test_recently_active_characters_fill_remaining_glossary_budget(database):
    conn, _ = database
    _commit(
        conn,
        2,
        MemoryOut(
            terms=[
                MemoryTerm(source="Alice", target="Алиса", type="character", notes="main"),
                MemoryTerm(source="Bob", target="Боб", type="character"),
                MemoryTerm(source="Carol", target="Кэрол", type="character"),
            ]
        ),
    )
    _commit(
        conn,
        4,
        MemoryOut(
            terms=[MemoryTerm(source="Bob", target="Боб", type="character")],
            character_facts=[
                MemoryCharacterFact(character_source="Bob", fact_text="Bob arrived later.")
            ],
        ),
    )

    context = _build(conn, 5, "Nothing matches here.")

    assert [entry.source for entry in context.glossary_entries] == ["Bob", "Alice", "Carol"]
    bob = context.glossary_entries[0]
    assert bob.priority == "recent"
    assert bob.facts == ("Bob arrived later.",)

    _commit(conn, 6, MemoryOut())
    later = _build(conn, 7, "Bob appears.")
    assert [entry.source for entry in later.glossary_entries] == ["Bob", "Alice", "Carol"]
    assert [entry.priority for entry in later.glossary_entries] == ["matched", "recent", "recent"]


def test_previous_translation_is_protected_from_heavy_dialogue_and_history(database):
    conn, _ = database
    for chapter_num in range(1, 9):
        _commit(
            conn,
            chapter_num,
            MemoryOut(
                terms=[
                    MemoryTerm(
                        source=f"Name{chapter_num}", target=f"Имя{chapter_num}", type="character"
                    )
                ],
                dialogue_records=[
                    MemoryDialogueRecord(
                        source_speaker_form=f"Name{chapter_num}",
                        source_addressee_form="Other",
                        source_excerpt="x" * 500,
                        russian_excerpt="у" * 500,
                    )
                ],
                summary_l0="сводка " * 400,
            ),
        )
    _commit(conn, 8, MemoryOut(summary_l0="summary " * 400))
    _set_final_prose(
        conn,
        8,
        ["Первый абзац.", "Второй абзац.", "Третий абзац.", "Последний абзац."],
    )

    context = _build(
        conn,
        9,
        "Name1 Name2 Name3 Name4 Name5 Name6 Name7 Name8",
        previous_ending_max_tokens=12,
        dialogue_max_tokens=50,
        summary_l0_max_tokens=50,
        glossary_max_tokens=50,
    )

    expected = pack_previous_translation_lane(
        ["Первый абзац.", "Второй абзац.", "Третий абзац.", "Последний абзац."],
        12,
    )
    assert expected
    assert context.previous_translation_paragraphs == expected
    assert len(context.previous_translation_paragraphs) < 4
    assert sum(estimate_tokens(text, framing_overhead=0) for text in expected) <= 12


def test_uncommitted_previous_chapter_omits_lane_two(database):
    conn, _ = database
    _commit(conn, 1, MemoryOut(summary_l0="First."))

    context = _build(conn, 2, "No terms.")

    assert context.previous_translation_paragraphs == ()
    assert [entry.chapter_num for entry in context.history_summaries] == [1]


def test_history_stops_at_gap_and_respects_max_chapters(database):
    conn, _ = database
    for chapter_num in (1, 2, 4, 5, 6, 7, 8):
        _commit(conn, chapter_num, MemoryOut(summary_l0=f"Summary {chapter_num}."))

    context = _build(conn, 9, "No terms.", summary_l0_max_chapters=6)

    assert [entry.chapter_num for entry in context.history_summaries] == [4, 5, 6, 7, 8]
    assert [entry.summary for entry in context.history_summaries] == [
        "Summary 4.",
        "Summary 5.",
        "Summary 6.",
        "Summary 7.",
        "Summary 8.",
    ]
    assert context.history_summaries[0].heading == "Chapter 4"


def test_dialogue_pair_matches_rank_before_single_speaker_matches(database):
    conn, _ = database
    _commit(
        conn,
        5,
        MemoryOut(
            terms=[
                MemoryTerm(source="Alice", target="Алиса", type="character"),
                MemoryTerm(source="Bob", target="Боб", type="character"),
                MemoryTerm(source="Carol", target="Кэрол", type="character"),
            ],
            dialogue_records=[
                MemoryDialogueRecord(
                    source_speaker_form="Alice",
                    source_addressee_form="Bob",
                    register="ty",
                    source_excerpt="Alice to Bob.",
                    russian_excerpt="Алиса Бобу.",
                )
            ],
        ),
    )
    _commit(
        conn,
        6,
        MemoryOut(
            dialogue_records=[
                MemoryDialogueRecord(
                    source_speaker_form="Alice",
                    source_addressee_form="Carol",
                    register="vy",
                    title_used="Lady",
                    source_excerpt="Alice to Carol.",
                    russian_excerpt="Алиса Кэрол.",
                ),
                MemoryDialogueRecord(
                    source_speaker_form="Carol",
                    source_addressee_form="Alice",
                    register="vy",
                    source_excerpt="Carol to Alice.",
                    russian_excerpt="Кэрол Алисе.",
                ),
            ]
        ),
    )
    _commit(
        conn,
        7,
        MemoryOut(
            dialogue_records=[
                MemoryDialogueRecord(
                    source_speaker_form="Alice",
                    source_addressee_form="Dana",
                    register="unknown",
                    source_excerpt="Alice to Dana.",
                    russian_excerpt="Алиса Дане.",
                )
            ]
        ),
    )

    context = _build(conn, 8, "Alice and Bob spoke.")

    assert [entry.format_header() for entry in context.earlier_dialogue] == [
        "Alice → Bob [ty]",
        "Alice → Dana [unknown]",
        "Alice → Carol [vy; Lady]",
    ]
    assert [entry.is_pair_match for entry in context.earlier_dialogue] == [True, False, False]


def test_dialogue_packing_keeps_pair_matches_when_budget_only_fits_pairs():
    pair = DialogueContextEntry(
        2,
        "Alice",
        "Bob",
        "ty",
        None,
        "Hi.",
        "Привет.",
        True,
    )
    single = DialogueContextEntry(
        3,
        "Alice",
        "Carol",
        "vy",
        "Lady",
        "Hello.",
        "Здравствуйте.",
        False,
    )
    budget = dialogue_entry_token_cost(pair)

    packed = pack_dialogue_lane([single, pair], budget)

    assert packed == (pair,)
    assert dialogue_entry_token_cost(pair) <= budget


def _sample_context():
    book = BookContext(
        target_lang="de",
        title="Moon & Snow",
        author="A. Writer",
        source_lang="zh",
        chapter_num=4,
    )
    glossary_entries = (
        GlossaryContextEntry(
            source="The Witch",
            target="Die Hexe",
            entity_type="character",
            priority="alias",
            notes="cold tone",
            gender="f",
            speech="formal",
            address_rules="sie",
            facts=("She hides her name.",),
            canonical_source="Morgana",
            canonical_target="Morgana",
        ),
    )
    history = (HistorySummaryEntry(3, "Chapter 3", "They met at the gate."),)
    dialogue = (
        DialogueContextEntry(
            3,
            "Alice",
            "Bob",
            "vy",
            "Herr",
            "Guten Abend.",
            "Добрый вечер.",
            True,
        ),
    )
    return ChapterContext(
        book=book,
        style_text="Keep the tone spare.",
        glossary_entries=glossary_entries,
        history_summaries=history,
        earlier_dialogue=dialogue,
        previous_translation_paragraphs=("Der Weg war dunkel.",),
    )


def test_prompt_xml_orders_all_sections_and_marks_reference_only():
    context = _sample_context()
    root = ElementTree.fromstring(
        translation.build_draft_user_payload(
            target_lang="de",
            source_paragraphs=[translation.SourceParagraph(1, "月亮 <升起> & 雪停了。", False)],
            original_heading="Kapitel 4",
            is_first_section=True,
            preceding_draft_paragraphs=["Vorheriger Entwurf."],
            chapter_context=context,
        )
    )

    assert [node.tag for node in root] == [
        "book",
        "style",
        "glossary",
        "history",
        "earlier_dialogue",
        "previous_translation",
        "preceding_draft",
        "source",
    ]
    assert root.findtext("book/title") == "Moon & Snow"
    assert root.findtext("book/author") == "A. Writer"
    assert root.findtext("book/source_language") == "zh"
    assert root.findtext("book/target_language") == "de"
    assert root.findtext("book/chapter_number") == "4"
    assert root.findtext("style") == "Keep the tone spare."
    assert root.findtext("glossary/entry/source") == "The Witch"
    assert root.findtext("glossary/entry/target") == "Die Hexe"
    assert root.findtext("glossary/entry/type") == "character"
    assert root.findtext("glossary/entry/canonical_source") == "Morgana"
    assert root.findtext("glossary/entry/canonical_target") == "Morgana"
    assert root.findtext("glossary/entry/gender") == "f"
    assert root.findtext("glossary/entry/speech") == "formal"
    assert root.findtext("glossary/entry/address_rules") == "sie"
    assert root.findtext("glossary/entry/notes") == "cold tone"
    assert root.findtext("glossary/entry/facts/fact") == "She hides her name."
    assert root.find("glossary").attrib == {}
    for tag in ("history", "earlier_dialogue", "previous_translation", "preceding_draft"):
        assert root.find(tag).attrib == {"usage": "reference-only"}
    chapter = root.find("history/chapter")
    assert chapter.attrib["num"] == "3"
    assert chapter.attrib["heading"] == "Chapter 3"
    assert chapter.text == "They met at the gate."
    record = root.find("earlier_dialogue/record")
    assert record.attrib == {"chapter": "3", "match": "pair"}
    assert record.findtext("header") == "Alice → Bob [vy; Herr]"
    assert record.findtext("source_excerpt") == "Guten Abend."
    assert record.findtext("target_excerpt") == "Добрый вечер."
    assert root.findtext("previous_translation/paragraph") == "Der Weg war dunkel."
    assert root.findtext("preceding_draft/paragraph") == "Vorheriger Entwurf."
    assert root.findtext("source/chapter_heading") == "Kapitel 4"
    assert root.findtext("source/paragraph") == "月亮 <升起> & 雪停了。"
    assert root.find("source").attrib == {}


def test_prompt_without_context_still_emits_book_target_language():
    root = ElementTree.fromstring(
        translation.build_draft_user_payload(
            target_lang="de",
            source_paragraphs=[translation.SourceParagraph(1, "月亮。", False)],
        )
    )

    assert [node.tag for node in root] == ["book", "source"]
    assert [node.tag for node in root.find("book")] == ["target_language"]
    assert root.findtext("book/target_language") == "de"


def test_standalone_glossary_row_revealed_as_alias_respects_reveal_cutoff(database):
    conn, _ = database
    _commit(
        conn,
        10,
        MemoryOut(
            terms=[
                MemoryTerm(
                    source="The Witch",
                    target="Ведьма",
                    type="character",
                    notes="Mysterious figure in the marsh",
                )
            ],
            character_facts=[
                MemoryCharacterFact(character_source="The Witch", fact_text="Seen at dusk")
            ],
        ),
    )
    _commit(
        conn,
        140,
        MemoryOut(
            terms=[
                MemoryTerm(
                    source="Morgana",
                    target="Моргана",
                    type="character",
                    gender="female",
                    speech="archaic",
                    notes="True name of the marsh witch",
                )
            ],
            aliases=[
                MemoryAlias(
                    source_alias="The Witch",
                    target_alias="Ведьма",
                    canonical_source="Morgana",
                )
            ],
            character_facts=[
                MemoryCharacterFact(character_source="Morgana", fact_text="Born in the Old Tower")
            ],
        ),
    )

    before_reveal = build_chapter_context(
        conn, chapter_num=80, source_text="The Witch walked through the fog."
    )
    assert len(before_reveal.glossary_entries) == 1
    pre = before_reveal.glossary_entries[0]
    assert pre.source == "The Witch"
    assert pre.target == "Ведьма"
    assert pre.canonical_source is None
    assert pre.canonical_target is None
    assert pre.facts == ("Seen at dusk",)

    after_reveal = build_chapter_context(
        conn, chapter_num=141, source_text="The Witch walked through the fog."
    )
    assert len(after_reveal.glossary_entries) == 1
    post = after_reveal.glossary_entries[0]
    assert post.source == "The Witch"
    assert post.target == "Ведьма"
    assert post.canonical_source == "Morgana"
    assert post.canonical_target == "Моргана"
    assert post.gender == "female"
    assert "Born in the Old Tower" in post.facts
    assert "Seen at dusk" in post.facts


def test_unmatched_disk_override_applies_to_recent_character_without_suppressing(database):
    conn, _ = database
    _commit(
        conn,
        79,
        MemoryOut(
            terms=[
                MemoryTerm(
                    source="Alice",
                    target="Алиса",
                    type="character",
                    gender="female",
                    notes="Archivist",
                )
            ],
            character_facts=[
                MemoryCharacterFact(character_source="Alice", fact_text="Keeps a silver key")
            ],
        ),
    )
    overrides = [GlossaryRow("Alice", "Элис", "character", "User preferred spelling")]

    ctx = build_chapter_context(
        conn,
        chapter_num=80,
        source_text="The rain fell quietly over the square.",
        overrides=overrides,
    )

    assert len(ctx.glossary_entries) == 1
    entry = ctx.glossary_entries[0]
    assert entry.priority == "recent"
    assert entry.source == "Alice"
    assert entry.target == "Элис"
    assert entry.gender == "female"
    assert entry.facts == ("Keeps a silver key",)


@st.composite
def glossary_entry_lists(draw):
    count = draw(st.integers(min_value=1, max_value=6))
    entries = []
    for index in range(count):
        priority = draw(st.sampled_from(["override", "matched", "alias", "recent"]))
        notes = draw(st.one_of(st.none(), st.text(alphabet="abc ", max_size=80)))
        facts_count = draw(st.integers(min_value=0, max_value=3))
        facts = tuple(
            draw(st.text(alphabet="xyz ", min_size=1, max_size=60)) for _ in range(facts_count)
        )
        entries.append(
            GlossaryContextEntry(
                source=f"Term{index}",
                target=f"Терм{index}",
                entity_type=draw(st.sampled_from(["character", "place", "other"])),
                priority=priority,
                notes=notes,
                gender=draw(st.sampled_from([None, "f", "m"])),
                facts=facts,
            )
        )
    return entries


@settings(max_examples=50, deadline=None, derandomize=True)
@given(glossary_entry_lists(), st.integers(min_value=0, max_value=120))
def test_property_glossary_lane_budget_never_drops_matched_pairs_that_fit(entries, max_tokens):
    packed = pack_glossary_lane(entries, max_tokens)
    assert sum(glossary_entry_token_cost(entry) for entry in packed) <= max_tokens

    priorities = [entry.priority for entry in packed]
    rank = {"override": 0, "matched": 1, "alias": 2, "recent": 3}
    assert [rank[priority] for priority in priorities] == sorted(
        rank[priority] for priority in priorities
    )

    stripped = tuple(
        replace(entry, notes=None, gender=None, speech=None, address_rules=None, facts=())
        for entry in entries
    )
    important = [entry for entry in stripped if entry.priority != "recent"]
    important_rank = {"override": 0, "matched": 1, "alias": 2}
    ordered_important = sorted(important, key=lambda entry: important_rank[entry.priority])
    bare_total = sum(glossary_entry_token_cost(entry) for entry in ordered_important)
    if max_tokens > 0 and bare_total <= max_tokens:
        packed_keys = {(entry.source, entry.target) for entry in packed}
        for entry in ordered_important:
            assert (entry.source, entry.target) in packed_keys


@st.composite
def paragraph_lists(draw):
    count = draw(st.integers(min_value=0, max_value=8))
    return [
        draw(st.text(alphabet="абвгдеёжзийклмнопрстуфхцчшщъыьэюя ", min_size=1, max_size=80))
        for _ in range(count)
    ]


@settings(max_examples=50, deadline=None, derandomize=True)
@given(paragraph_lists(), st.integers(min_value=0, max_value=100))
def test_property_previous_translation_lane_preserves_trailing_order(paragraphs, max_tokens):
    packed = pack_previous_translation_lane(paragraphs, max_tokens)

    assert sum(estimate_tokens(paragraph, framing_overhead=0) for paragraph in packed) <= max_tokens
    assert list(packed) == list(paragraphs)[len(paragraphs) - len(packed) :]


@st.composite
def dialogue_entry_lists(draw):
    count = draw(st.integers(min_value=0, max_value=7))
    entries = []
    for index in range(count):
        entries.append(
            DialogueContextEntry(
                chapter_num=index + 1,
                speaker=f"Speaker{index}",
                addressee=f"Addressee{index}",
                register=draw(st.sampled_from(["ty", "vy", "unknown"])),
                title_used=draw(st.one_of(st.none(), st.just("Title"))),
                source_excerpt=draw(st.text(alphabet="abc ", min_size=1, max_size=40)),
                target_excerpt=draw(st.text(alphabet="где ", min_size=1, max_size=40)),
                is_pair_match=draw(st.booleans()),
            )
        )
    return entries


@settings(max_examples=50, deadline=None, derandomize=True)
@given(dialogue_entry_lists(), st.integers(min_value=0, max_value=120))
def test_property_dialogue_lane_prioritizes_pairs_and_respects_budget(entries, max_tokens):
    packed = pack_dialogue_lane(entries, max_tokens)

    assert sum(dialogue_entry_token_cost(entry) for entry in packed) <= max_tokens
    flags = [entry.is_pair_match for entry in packed]
    assert flags == sorted(flags, reverse=True)

    pair_cost = sum(dialogue_entry_token_cost(entry) for entry in entries if entry.is_pair_match)
    if max_tokens > 0 and pair_cost <= max_tokens:
        packed_pair_ids = {id(entry) for entry in packed if entry.is_pair_match}
        assert packed_pair_ids == {id(entry) for entry in entries if entry.is_pair_match}


@st.composite
def history_entry_lists(draw):
    chapters = draw(st.lists(st.integers(min_value=1, max_value=30), unique=True, max_size=8))
    chapters.sort()
    entries = []
    previous = None
    for chapter_num in chapters:
        if previous is not None and draw(st.booleans()):
            previous = previous + draw(st.integers(min_value=1, max_value=3))
            chapter_num = max(chapter_num, previous)
        previous = chapter_num
        entries.append(
            HistorySummaryEntry(
                chapter_num=chapter_num,
                heading=draw(st.one_of(st.none(), st.just(f"Chapter {chapter_num}"))),
                summary=draw(st.text(alphabet="abc ", min_size=1, max_size=70)),
            )
        )
    entries.sort(key=lambda entry: entry.chapter_num)
    return entries


@settings(max_examples=50, deadline=None, derandomize=True)
@given(history_entry_lists(), st.integers(min_value=0, max_value=100))
def test_property_history_lane_is_contiguous_chronological_and_within_budget(entries, max_tokens):
    packed = pack_history_lane(entries, max_tokens)

    assert sum(history_entry_token_cost(entry) for entry in packed) <= max_tokens
    chapter_nums = [entry.chapter_num for entry in packed]
    assert chapter_nums == sorted(chapter_nums)
    for index in range(1, len(chapter_nums)):
        assert chapter_nums[index] == chapter_nums[index - 1] + 1
    assert list(packed) == entries[len(entries) - len(packed) :]
