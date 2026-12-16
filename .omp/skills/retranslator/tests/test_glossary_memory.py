from contextlib import closing
from pathlib import Path

import pytest
from pydantic import ValidationError

from retranslator import export, glossary, store
from retranslator.contracts import (
    MemoryAlias,
    MemoryCharacterFact,
    MemoryDialogueRecord,
    MemoryOut,
    MemoryTerm,
)


@pytest.fixture
def database(tmp_path):
    db_path = tmp_path / "book.db"
    with closing(store.open_writer(db_path)) as conn:
        store.init_schema(conn)
        yield conn, db_path


def _add_chapter(conn, chapter_num):
    with store.write_transaction(conn):
        conn.execute(
            "INSERT OR IGNORE INTO chapters (chapter_num, original_heading) VALUES (?, ?)",
            (chapter_num, f"Chapter {chapter_num}"),
        )


def _commit(conn, chapter_num, memory, **kwargs):
    _add_chapter(conn, chapter_num)
    with store.write_transaction(conn):
        return glossary.apply_chapter_memory_replacement(
            conn, chapter_num=chapter_num, memory=memory, **kwargs
        )


def _create_book(tmp_path):
    book = tmp_path / "novel.txt"
    book.write_bytes("Глава 1\n\nИсходный текст.\n".encode())
    paths = store.WorkspacePaths.for_book(book)
    paths.ensure_workspace_dir()
    with closing(store.open_writer(paths.db_path)) as conn:
        store.init_schema(conn)
        with store.write_transaction(conn):
            conn.execute("INSERT INTO book_meta (id, target_lang) VALUES (1, 'ru')")
            conn.execute(
                "INSERT INTO chapters (chapter_num, original_heading, translated_heading, "
                "final_prose, translation_status, proofread_status) "
                "VALUES (1, 'Глава 1', 'Глава 1', 'Текст.', 'translated', 'completed')"
            )
    return book, paths


def _read_tsv_rows(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line:
            rows.append(line.split("\t"))
    return rows


def test_memory_out_accepts_valid_strict_model():
    memory = MemoryOut(
        terms=[MemoryTerm(source="Alice", target="Алиса")],
        aliases=[MemoryAlias(source_alias="Ali", target_alias="Эли")],
        character_facts=[MemoryCharacterFact(character_source="Alice", fact_text="Brave")],
        dialogue_records=[
            MemoryDialogueRecord(
                source_speaker_form="Alice",
                source_addressee_form="Bob",
                source_excerpt="Hi",
                russian_excerpt="Привет",
            )
        ],
        chapter_entities=["Alice"],
        summary_l0="Summary",
    )

    assert memory.terms[0].type == "other"
    assert memory.dialogue_records[0].register == "unknown"


@pytest.mark.parametrize(
    "payload",
    [
        {"source": "Alice", "target": "Алиса", "extra": "no"},
        {"source": "Alice", "target": "Алиса", "type": "alien"},
        {"source": 1, "target": "Алиса"},
    ],
)
def test_memory_term_rejects_extra_invalid_and_non_strict_values(payload):
    with pytest.raises(ValidationError):
        MemoryTerm.model_validate(payload)


def test_memory_out_rejects_extra_fields_and_invalid_dialogue_register():
    with pytest.raises(ValidationError):
        MemoryOut.model_validate({"unknown": []})
    with pytest.raises(ValidationError):
        MemoryDialogueRecord.model_validate(
            {
                "source_speaker_form": "Alice",
                "source_addressee_form": "Bob",
                "source_excerpt": "Hi",
                "russian_excerpt": "Привет",
                "register": "tu",
            }
        )


def test_lookup_cjk_longest_match_does_not_shadow_full_name():
    matched = glossary.match_terms_in_text("青云宗弟子林动", ["青云", "青云宗", "林动"])

    assert matched == ["青云宗", "林动"]


def test_lookup_cjk_matches_full_and_short_when_short_appears_separately():
    matched = glossary.match_terms_in_text("青云宗的青云", ["青云", "青云宗"])

    assert matched == ["青云宗", "青云"]


@pytest.mark.parametrize(
    ("text", "form"),
    [
        ("knights ride", "knight"),
        ("foxes run", "fox"),
        ("cities burn", "city"),
        ("knights' horses", "knight"),
        ("cities' walls", "city"),
    ],
)
def test_lookup_english_plurals_and_possessives(text, form):
    assert glossary.match_terms_in_text(text, [form]) == [form]


@pytest.mark.parametrize(
    ("text", "form", "expected"),
    [
        ("Arthur's sword", "Arthur", ["Arthur"]),
        ("Arthur’s sword", "Arthur", ["Arthur"]),
        ("James' book", "James", ["James"]),
        ("May came in may.", "May", ["May"]),
        ("may came in.", "May", []),
        ("The Guild and guilds", "guild", ["guild"]),
        ("Arthur felt his heart ache", "art", []),
        ("Redwood forest", "Red", []),
        ("A red cloak", "Red", []),
    ],
)
def test_lookup_english_case_and_word_boundaries(text, form, expected):
    assert glossary.match_terms_in_text(text, [form]) == expected


def test_lookup_english_multiword_longest_match_preserves_independent_short_match():
    assert glossary.match_terms_in_text("The Iron Crown gleamed", ["Iron", "Iron Crown"]) == [
        "Iron Crown"
    ]
    assert glossary.match_terms_in_text("Iron Crown and Iron sword", ["Iron", "Iron Crown"]) == [
        "Iron Crown",
        "Iron",
    ]


def test_load_style_guide_returns_empty_when_absent(tmp_path):
    assert glossary.load_style_guide(tmp_path / "style.md") == ""


def test_load_user_overlays_validates_without_touching_database(tmp_path):
    book = tmp_path / "novel.txt"
    paths = store.WorkspacePaths.for_book(book)
    paths.ensure_workspace_dir()
    paths.overrides_path.write_text("Alice\tАлиса\tcharacter\tmain\n", encoding="utf-8")
    paths.style_path.write_bytes("Тон: точный.\n".encode())

    overlays = glossary.load_user_overlays(paths)

    assert overlays.overrides == (export.GlossaryRow("Alice", "Алиса", "character", "main"),)
    assert overlays.style_text == "Тон: точный.\n"
    assert not paths.db_path.exists()


def test_load_user_overlays_reports_invalid_style_utf8_path_and_line(tmp_path):
    book = tmp_path / "novel.txt"
    paths = store.WorkspacePaths.for_book(book)
    paths.ensure_workspace_dir()
    paths.style_path.write_bytes(b"line one\n\xff\xfe\n")

    with pytest.raises(export.OverridesValidationError) as caught:
        glossary.load_user_overlays(paths)

    error = caught.value
    assert error.path == paths.style_path
    assert error.line_num == 2
    assert "utf-8" in error.reason.lower()


def test_export_rejects_invalid_style_utf8_without_touching_outputs_or_database(tmp_path):
    book, paths = _create_book(tmp_path)
    txt_path = paths.output_txt_path("ru")
    txt_path.write_bytes(b"old txt")
    paths.glossary_path.write_bytes(b"old glossary")
    paths.style_path.write_bytes(b"style\n\xff\n")
    db_bytes = paths.db_path.read_bytes()

    with pytest.raises(export.OverridesValidationError) as caught:
        export.export_book(book)

    error = caught.value
    assert error.path == paths.style_path
    assert error.line_num == 2
    assert txt_path.read_bytes() == b"old txt"
    assert paths.glossary_path.read_bytes() == b"old glossary"
    assert paths.db_path.read_bytes() == db_bytes
    assert list(tmp_path.rglob("*.tmp")) == []


def test_export_removing_override_restores_database_entry_and_drops_override_only_term(tmp_path):
    book, paths = _create_book(tmp_path)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "INSERT INTO glossary (entity_id, type, source, target, notes) "
            "VALUES (1, 'character', 'Alice', 'Алиса', 'main')"
        )
    paths.overrides_path.write_text(
        "Alice\tАлиса-2\tcharacter\toverride\nNewTerm\tНовый\n", encoding="utf-8"
    )
    db_bytes = paths.db_path.read_bytes()

    first = export.export_book(book)
    first_rows = {row[0].casefold(): row for row in _read_tsv_rows(first.glossary_path)}
    assert first_rows["alice"] == ["Alice", "Алиса-2", "character", "override"]
    assert first_rows["newterm"] == ["NewTerm", "Новый", "other", ""]

    paths.overrides_path.unlink()
    second = export.export_book(book)
    second_rows = {row[0].casefold(): row for row in _read_tsv_rows(second.glossary_path)}
    assert second_rows["alice"] == ["Alice", "Алиса", "character", "main"]
    assert "newterm" not in second_rows
    assert paths.db_path.read_bytes() == db_bytes


def test_existing_glossary_target_and_profile_are_additive_only(database):
    conn, _ = database
    _commit(
        conn,
        1,
        MemoryOut(
            terms=[
                MemoryTerm(source="Alice", target="Алиса", notes="first", gender="f"),
            ]
        ),
    )

    result = _commit(
        conn,
        2,
        MemoryOut(
            terms=[
                MemoryTerm(source="Alice", target="Элис", notes="second", speech="formal"),
            ]
        ),
    )

    row = conn.execute(
        "SELECT target, notes, gender, speech FROM glossary WHERE source = 'Alice'"
    ).fetchone()
    assert row == ("Алиса", "first", "f", "formal")
    assert result.added_terms == 0
    assert result.conflicts_logged == 1
    conflict = conn.execute(
        "SELECT entity_id, source_term, expected_target, observed_target, reason, status "
        "FROM glossary_conflicts WHERE chapter_num = 2"
    ).fetchone()
    alice_id = conn.execute("SELECT entity_id FROM glossary WHERE source = 'Alice'").fetchone()[0]
    assert conflict == (alice_id, "Alice", "Алиса", "Элис", "target_mismatch", "open")


def test_memory_commit_does_not_write_override_rows_into_database(database, tmp_path):
    conn, _ = database
    paths = store.WorkspacePaths.for_book(tmp_path / "novel.txt")
    paths.ensure_workspace_dir()
    paths.overrides_path.write_text(
        "Alice\tАлиса-переопределение\tcharacter\toverride\n", encoding="utf-8"
    )
    overlays = glossary.load_user_overlays(paths)
    assert overlays.overrides[0].target == "Алиса-переопределение"

    _commit(
        conn,
        1,
        MemoryOut(terms=[MemoryTerm(source="Alice", target="Алиса")]),
    )

    assert conn.execute("SELECT source, target FROM glossary").fetchall() == [("Alice", "Алиса")]


def test_unlinked_alias_inserts_with_null_entity_and_link(database):
    conn, _ = database

    result = _commit(
        conn,
        10,
        MemoryOut(aliases=[MemoryAlias(source_alias="The Witch", target_alias="Ведьма")]),
    )

    assert result.added_aliases == 1
    assert result.linked_aliases == 0
    row = conn.execute(
        "SELECT entity_id, link_chapter_num, target_alias, origin, origin_chapter_num "
        "FROM glossary_aliases WHERE source_alias = 'The Witch'"
    ).fetchone()
    assert row == (None, None, "Ведьма", "auto", 10)


def test_alias_reveal_links_null_only_and_never_overwrites_target(database):
    conn, _ = database
    _commit(
        conn,
        10,
        MemoryOut(
            terms=[MemoryTerm(source="Witch", target="Ведьма")],
            aliases=[MemoryAlias(source_alias="The Witch", target_alias="Ведьма")],
        ),
    )

    result = _commit(
        conn,
        20,
        MemoryOut(
            terms=[MemoryTerm(source="Witch", target="Ведьма")],
            aliases=[
                MemoryAlias(
                    source_alias="The Witch",
                    target_alias="Ведьма-другая",
                    canonical_source="Witch",
                )
            ],
        ),
    )

    witch_id = conn.execute("SELECT entity_id FROM glossary WHERE source = 'Witch'").fetchone()[0]
    row = conn.execute(
        "SELECT entity_id, link_chapter_num, target_alias FROM glossary_aliases "
        "WHERE source_alias = 'The Witch'"
    ).fetchone()
    assert row == (witch_id, 20, "Ведьма")
    assert result.added_aliases == 0
    assert result.linked_aliases == 1
    assert result.conflicts_logged == 1
    conflict = conn.execute(
        "SELECT entity_id, source_term, expected_target, observed_target, reason, status "
        "FROM glossary_conflicts WHERE chapter_num = 20"
    ).fetchone()
    assert conflict == (
        witch_id,
        "The Witch",
        "Ведьма",
        "Ведьма-другая",
        "alias_target_mismatch",
        "open",
    )


def test_alias_reveal_never_overwrites_existing_non_null_link(database):
    conn, _ = database
    _commit(
        conn,
        1,
        MemoryOut(
            terms=[
                MemoryTerm(source="Witch", target="Ведьма"),
                MemoryTerm(source="Other", target="Другой"),
            ]
        ),
    )
    _commit(
        conn,
        10,
        MemoryOut(aliases=[MemoryAlias(source_alias="The Witch", target_alias="Ведьма")]),
    )
    _commit(
        conn,
        20,
        MemoryOut(
            aliases=[
                MemoryAlias(
                    source_alias="The Witch",
                    target_alias="Ведьма",
                    canonical_source="Witch",
                )
            ]
        ),
    )

    result = _commit(
        conn,
        30,
        MemoryOut(
            aliases=[
                MemoryAlias(
                    source_alias="The Witch",
                    target_alias="Ведьма",
                    canonical_source="Other",
                )
            ],
        ),
    )

    witch_id = conn.execute("SELECT entity_id FROM glossary WHERE source = 'Witch'").fetchone()[0]
    other_id = conn.execute("SELECT entity_id FROM glossary WHERE source = 'Other'").fetchone()[0]
    row = conn.execute(
        "SELECT entity_id, link_chapter_num FROM glossary_aliases WHERE source_alias = 'The Witch'"
    ).fetchone()
    assert row == (witch_id, 20)
    assert result.linked_aliases == 0
    assert result.conflicts_logged == 1
    conflict = conn.execute(
        "SELECT entity_id, reason FROM glossary_conflicts WHERE chapter_num = 30"
    ).fetchone()
    assert conflict == (witch_id, "alias_relink_conflict")
    assert other_id != witch_id
    # Established owner (not rejected candidate) is credited as active in Ch. 30.
    ch30_entities = [
        entity_id
        for (entity_id,) in conn.execute(
            "SELECT entity_id FROM chapter_entities WHERE chapter_num = 30"
        ).fetchall()
    ]
    assert ch30_entities == [witch_id]
    assert conn.execute(
        "SELECT occurrences, first_seen_chapter, last_seen_chapter "
        "FROM glossary WHERE entity_id = ?",
        (other_id,),
    ).fetchone() == (1, 1, 1)


def test_standalone_glossary_row_revealed_as_alias_stays_untouched(database):
    conn, _ = database
    _commit(
        conn,
        1,
        MemoryOut(
            terms=[
                MemoryTerm(source="Witch", target="Ведьма"),
                MemoryTerm(source="The Witch", target="Ведьма-станд"),
            ]
        ),
    )

    result = _commit(
        conn,
        140,
        MemoryOut(
            aliases=[
                MemoryAlias(
                    source_alias="The Witch",
                    target_alias="Ведьма-новая",
                    canonical_source="Witch",
                )
            ]
        ),
    )

    canonical_id = conn.execute("SELECT entity_id FROM glossary WHERE source = 'Witch'").fetchone()[
        0
    ]
    standalone_id = conn.execute(
        "SELECT entity_id FROM glossary WHERE source = 'The Witch'"
    ).fetchone()[0]
    standalone = conn.execute("SELECT target FROM glossary WHERE source = 'The Witch'").fetchone()
    assert standalone == ("Ведьма-станд",)
    alias_row = conn.execute(
        "SELECT entity_id, target_alias, link_chapter_num, origin_chapter_num "
        "FROM glossary_aliases WHERE source_alias = 'The Witch'"
    ).fetchone()
    assert alias_row == (canonical_id, "Ведьма-станд", 140, 140)
    assert standalone_id != canonical_id
    assert result.added_aliases == 1
    assert result.conflicts_logged == 1
    conflict = conn.execute(
        "SELECT entity_id, expected_target, observed_target, reason "
        "FROM glossary_conflicts WHERE chapter_num = 140"
    ).fetchone()
    assert conflict == (
        canonical_id,
        "Ведьма-станд",
        "Ведьма-новая",
        "alias_reveal_target_mismatch",
    )

    # Recommitting chapter 140 produces the same conflict reason idempotently.
    _commit(
        conn,
        140,
        MemoryOut(
            terms=[MemoryTerm(source="Witch", target="Ведьма")],
            aliases=[
                MemoryAlias(
                    source_alias="The Witch",
                    target_alias="Ведьма-новая",
                    canonical_source="Witch",
                )
            ],
        ),
    )
    recommit_conflict = conn.execute(
        "SELECT entity_id, expected_target, observed_target, reason "
        "FROM glossary_conflicts WHERE chapter_num = 140"
    ).fetchone()
    assert recommit_conflict == conflict


def test_recommit_replaces_chapter_scoped_rows_and_keeps_occurrences_stable(database):
    conn, _ = database
    first = MemoryOut(
        terms=[MemoryTerm(source="Alice", target="Алиса")],
        character_facts=[MemoryCharacterFact(character_source="Alice", fact_text="Brave")],
        dialogue_records=[
            MemoryDialogueRecord(
                source_speaker_form="Alice",
                source_addressee_form="Bob",
                speaker_canonical_source="Alice",
                register="ty",
                source_excerpt="Hi",
                russian_excerpt="Привет",
            )
        ],
        chapter_entities=["Alice"],
        summary_l0="  First summary  ",
    )
    assert _commit(conn, 5, first).added_terms == 1
    with store.write_transaction(conn):
        conn.execute(
            "INSERT INTO review_queue "
            "(chapter_num, para_seq, issue_type, severity, source_stage, reason) "
            "VALUES (5, 1, 'name', 'advisory', 'continuity', 'stale')"
        )

    second = MemoryOut(
        terms=[MemoryTerm(source="Alice", target="Элис")],
        character_facts=[MemoryCharacterFact(character_source="Alice", fact_text="Clever")],
        dialogue_records=[
            MemoryDialogueRecord(
                source_speaker_form="Alice",
                source_addressee_form="Bob",
                speaker_canonical_source="Alice",
                register="vy",
                source_excerpt="Yo",
                russian_excerpt="Йо",
            )
        ],
        chapter_entities=["Alice"],
        summary_l0="Second summary",
    )
    second_result = _commit(conn, 5, second)

    assert second_result.added_terms == 0
    assert second_result.conflicts_logged == 1
    assert conn.execute("SELECT summary_l0 FROM chapters WHERE chapter_num = 5").fetchone() == (
        "Second summary",
    )
    assert conn.execute(
        "SELECT fact_text FROM character_facts WHERE chapter_num = 5"
    ).fetchall() == [("Clever",)]
    assert conn.execute(
        "SELECT register FROM dialogue_records WHERE chapter_num = 5"
    ).fetchall() == [("vy",)]
    assert conn.execute("SELECT COUNT(*) FROM review_queue WHERE chapter_num = 5").fetchone() == (
        0,
    )
    assert conn.execute(
        "SELECT COUNT(*) FROM glossary_conflicts WHERE chapter_num = 5"
    ).fetchone() == (1,)
    assert conn.execute(
        "SELECT target, occurrences, first_seen_chapter, last_seen_chapter "
        "FROM glossary WHERE source = 'Alice'"
    ).fetchone() == ("Алиса", 1, 5, 5)
    assert conn.execute(
        "SELECT COUNT(*) FROM chapter_entities WHERE chapter_num = 5"
    ).fetchone() == (1,)


def test_recommit_resets_seen_stats_for_preserved_zero_reference_entry(database):
    conn, _ = database
    _commit(
        conn,
        1,
        MemoryOut(terms=[MemoryTerm(source="SeedHero", target="Герой")]),
        origin="seed",
    )
    assert conn.execute(
        "SELECT occurrences, first_seen_chapter, last_seen_chapter "
        "FROM glossary WHERE source = 'SeedHero'"
    ).fetchone() == (1, 1, 1)

    _commit(conn, 1, MemoryOut())

    assert conn.execute(
        "SELECT occurrences, first_seen_chapter, last_seen_chapter "
        "FROM glossary WHERE source = 'SeedHero'"
    ).fetchone() == (0, None, None)


def test_occurrences_count_active_chapters_and_stay_stable_on_recommit(database):
    conn, _ = database
    memory = MemoryOut(
        terms=[MemoryTerm(source="Alice", target="Алиса")],
        chapter_entities=["Alice"],
    )
    _commit(conn, 1, memory)
    _commit(conn, 2, memory)
    assert conn.execute(
        "SELECT occurrences, first_seen_chapter, last_seen_chapter "
        "FROM glossary WHERE source = 'Alice'"
    ).fetchone() == (2, 1, 2)

    _commit(conn, 2, memory)

    assert conn.execute(
        "SELECT occurrences, first_seen_chapter, last_seen_chapter "
        "FROM glossary WHERE source = 'Alice'"
    ).fetchone() == (2, 1, 2)


def test_replacement_prunes_only_unreferenced_auto_glossary_orphans(database):
    conn, _ = database
    _add_chapter(conn, 2)
    _commit(
        conn,
        1,
        MemoryOut(
            terms=[
                MemoryTerm(source="KeptByEntities", target="Ц1"),
                MemoryTerm(source="KeptByFact", target="Ц2"),
                MemoryTerm(source="KeptByDialogue", target="Ц3"),
                MemoryTerm(source="Orphan", target="С"),
            ],
            chapter_entities=[
                "KeptByEntities",
                "KeptByFact",
                "KeptByDialogue",
                "Orphan",
            ],
        ),
    )
    ids = {
        source: entity_id
        for source, entity_id in conn.execute("SELECT source, entity_id FROM glossary")
    }
    with store.write_transaction(conn):
        conn.execute(
            "INSERT INTO glossary (type, source, target, origin, origin_chapter_num) "
            "VALUES ('concept', 'Seed', 'Сид', 'seed', 1)"
        )
        conn.execute(
            "INSERT INTO chapter_entities (chapter_num, entity_id) VALUES (2, ?)",
            (ids["KeptByEntities"],),
        )
        conn.execute(
            "INSERT INTO character_facts (entity_id, chapter_num, fact_text, origin) "
            "VALUES (?, 2, 'fact', 'auto')",
            (ids["KeptByFact"],),
        )
        conn.execute(
            "INSERT INTO dialogue_records "
            "(chapter_num, source_speaker_form, source_addressee_form, "
            "speaker_entity_id, source_excerpt, russian_excerpt, origin) "
            "VALUES (2, 'KeptByDialogue', 'X', ?, 'e', 'р', 'auto')",
            (ids["KeptByDialogue"],),
        )

    result = _commit(
        conn,
        1,
        MemoryOut(
            terms=[MemoryTerm(source="KeptByEntities", target="Ц1")],
            chapter_entities=["KeptByEntities"],
        ),
    )

    sources = {row[0] for row in conn.execute("SELECT source FROM glossary")}
    assert result.pruned_entities == 1
    assert "KeptByEntities" in sources
    assert "KeptByFact" in sources
    assert "KeptByDialogue" in sources
    assert "Seed" in sources
    assert "Orphan" not in sources


def test_replacement_prunes_only_unreferenced_auto_alias_orphans(database):
    conn, _ = database
    _add_chapter(conn, 2)
    _commit(
        conn,
        1,
        MemoryOut(
            aliases=[
                MemoryAlias(source_alias="OrphanAlias", target_alias="О"),
                MemoryAlias(source_alias="DialogueAlias", target_alias="Д"),
                MemoryAlias(source_alias="LinkedAlias", target_alias="Л"),
            ]
        ),
    )
    with store.write_transaction(conn):
        conn.execute(
            "INSERT INTO dialogue_records "
            "(chapter_num, source_speaker_form, source_addressee_form, "
            "source_excerpt, russian_excerpt, origin) "
            "VALUES (2, 'DialogueAlias', 'X', 'e', 'р', 'auto')"
        )
        conn.execute(
            "UPDATE glossary_aliases SET link_chapter_num = 2 WHERE source_alias = 'LinkedAlias'"
        )

    result = _commit(conn, 1, MemoryOut())

    aliases = {row[0] for row in conn.execute("SELECT source_alias FROM glossary_aliases")}
    assert result.pruned_aliases == 1
    assert "OrphanAlias" not in aliases
    assert "DialogueAlias" in aliases
    assert "LinkedAlias" in aliases


def test_export_preserves_distinct_targets_for_full_term_and_short_alias(tmp_path):
    book, paths = _create_book(tmp_path)
    with closing(store.open_writer(paths.db_path)) as conn:
        _commit(
            conn,
            1,
            MemoryOut(
                terms=[MemoryTerm(source="青云宗", target="Секта Лазурного Облака")],
                aliases=[
                    MemoryAlias(
                        source_alias="青云",
                        target_alias="Лазурное Облако",
                        canonical_source="青云宗",
                    )
                ],
            ),
        )

    result = export.export_book(book)

    rows = {row[0]: row for row in _read_tsv_rows(result.glossary_path)}
    assert rows["青云宗"][1] == "Секта Лазурного Облака"
    assert rows["青云"][1] == "Лазурное Облако"
