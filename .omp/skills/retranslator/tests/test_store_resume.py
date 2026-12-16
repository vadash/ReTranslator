import hashlib
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

import pytest

import retranslator
from retranslator import store


@pytest.fixture
def database(tmp_path):
    db_path = tmp_path / "книга #100%.db"
    with closing(store.open_writer(db_path)) as conn:
        store.init_schema(conn)
        yield conn, db_path


@pytest.fixture
def populated(database):
    conn, db_path = database
    with store.write_transaction(conn):
        conn.execute("INSERT INTO book_meta (id) VALUES (1)")
        conn.execute("INSERT INTO chapters (chapter_num, original_heading) VALUES (1, 'Глава 1')")
        conn.execute(
            "INSERT INTO glossary (entity_id, type, source, target) "
            "VALUES (1, 'character', 'Alice', 'Алиса')"
        )
    return conn, db_path


def test_package_resources_resolve_outside_package_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    resource = retranslator.get_package_resource("__init__.py")
    assert resource.is_file()
    assert Path.cwd() == tmp_path


def test_workspace_paths_preserve_source_and_caller_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "books" / "witch.txt"
    source.parent.mkdir()
    original = b"original source\r\n\xff"
    source.write_bytes(original)
    paths = store.WorkspacePaths.for_book(Path("books") / "witch.txt")
    expected = tmp_path / "books" / "witch.retranslator"

    assert paths.book_path == source
    assert paths.workspace_dir == expected
    assert paths.db_path == expected / "book.db"
    assert paths.style_path == expected / "style.md"
    assert paths.overrides_path == expected / "glossary-overrides.tsv"
    assert paths.prepare_script_path == expected / "prepare.py"
    assert paths.glossary_path == expected / "glossary.tsv"
    assert paths.output_txt_path("ru") == source.with_name("witch.ru.txt")
    assert not expected.exists()
    paths.ensure_workspace_dir()
    paths.ensure_workspace_dir()
    assert expected.is_dir()
    assert Path.cwd() == tmp_path
    assert source.read_bytes() == original
    assert store.WorkspacePaths.for_book(str(source)) == paths


def test_writer_applies_durable_pragmas(database):
    conn, _ = database
    assert conn.autocommit is True
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    assert conn.execute("PRAGMA synchronous").fetchone()[0] == 3
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


@pytest.mark.parametrize(
    ("opener", "pragma", "bad_value"),
    [
        ("open_writer", "journal_mode=DELETE", "wal"),
        ("open_writer", "synchronous", 2),
        ("open_writer", "foreign_keys", 0),
        ("open_writer", "busy_timeout", 0),
        ("open_readonly", "busy_timeout", 0),
    ],
)
def test_open_rejects_unapplied_pragma(tmp_path, monkeypatch, opener, pragma, bad_value):
    db_path = tmp_path / "book.db"
    real_connect = sqlite3.connect
    real_connect(db_path, autocommit=True).close()
    connections = []

    class RejectedPragmaConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            if sql == f"PRAGMA {pragma}":
                return super().execute("SELECT ?", (bad_value,))
            return super().execute(sql, parameters)

    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs, factory=RejectedPragmaConnection)
        connections.append(conn)
        return conn

    monkeypatch.setattr(store.sqlite3, "connect", connect)
    with pytest.raises(AssertionError, match=pragma.split("=")[0]):
        getattr(store, opener)(db_path)
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


EXPECTED_COLUMNS = {
    "book_meta": "id title author source_path source_lang target_lang encoding_report_json "
    "translation_model editor_model cheap_model input_budget editor_input_budget output_budget "
    "active_range no_review auto_approve sample_chapters_json sample_status sample_export_complete "
    "run_state quota_reset_at last_error_stage last_error_message last_error_log_path content_version "
    "published_version overrides_sha256 chapters_since_backup",
    "chapters": "chapter_num original_heading volume_heading translated_heading section_kind origin "
    "translation_status proofread_status needs_regen draft_prose draft_alignment final_prose "
    "final_alignment summary_l0",
    "source_paragraphs": "chapter_num seq text is_scene_break",
    "glossary": "entity_id type source target notes gender speech address_rules first_seen_chapter "
    "last_seen_chapter occurrences origin origin_chapter_num",
    "glossary_aliases": "alias_id entity_id source_alias target_alias origin origin_chapter_num "
    "link_chapter_num",
    "character_facts": "fact_id entity_id chapter_num fact_text origin",
    "dialogue_records": "record_id chapter_num source_speaker_form source_addressee_form "
    "speaker_entity_id addressee_entity_id register title_used source_excerpt russian_excerpt origin",
    "chapter_entities": "chapter_num entity_id",
    "glossary_conflicts": "conflict_id chapter_num entity_id source_term expected_target "
    "observed_target reason status",
    "review_queue": "issue_id chapter_num para_seq issue_type severity source_stage reason status",
    "section_calibration": "sample_id model_id role source_units reported_output_tokens created_at",
}


def test_schema_preserves_all_book_configuration_and_memory_fields(database):
    conn, _ = database
    actual = {
        row[0]: {column[1] for column in conn.execute(f'PRAGMA table_info("{row[0]}")')}
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert actual == {table: set(columns.split()) for table, columns in EXPECTED_COLUMNS.items()}
    store.init_schema(conn)
    assert not conn.in_transaction


@pytest.mark.parametrize(
    ("table", "columns", "descending"),
    [
        ("character_facts", ("entity_id", "chapter_num"), (False, False)),
        ("dialogue_records", ("chapter_num",), (False,)),
        (
            "dialogue_records",
            ("source_speaker_form", "source_addressee_form"),
            (False, False),
        ),
        (
            "section_calibration",
            ("model_id", "role", "sample_id"),
            (False, False, True),
        ),
    ],
)
def test_memory_and_calibration_queries_have_required_indexes(database, table, columns, descending):
    conn, _ = database
    indexes = []
    for index in conn.execute(f'PRAGMA index_list("{table}")'):
        keys = [row for row in conn.execute(f'PRAGMA index_xinfo("{index[1]}")') if row[5]]
        indexes.append((tuple(row[2] for row in keys), tuple(bool(row[3]) for row in keys)))
    assert (columns, descending) in indexes


@pytest.mark.parametrize(
    ("table", "column"),
    [
        ("book_meta", "sample_status"),
        ("book_meta", "run_state"),
        ("chapters", "section_kind"),
        ("chapters", "origin"),
        ("chapters", "translation_status"),
        ("chapters", "proofread_status"),
        ("glossary", "type"),
        ("glossary", "origin"),
        ("glossary_aliases", "origin"),
        ("character_facts", "origin"),
        ("dialogue_records", "register"),
        ("dialogue_records", "origin"),
        ("glossary_conflicts", "status"),
        ("review_queue", "severity"),
        ("review_queue", "source_stage"),
        ("review_queue", "status"),
        ("section_calibration", "role"),
    ],
)
def test_closed_sets_reject_unknown_values(populated, table, column):
    conn, _ = populated
    with store.write_transaction(conn):
        conn.execute(
            "INSERT INTO glossary_aliases (source_alias, target_alias) VALUES ('Al', 'Эл')"
        )
        conn.execute(
            "INSERT INTO character_facts (entity_id, chapter_num, fact_text) VALUES (1, 1, 'Fact')"
        )
        conn.execute(
            "INSERT INTO dialogue_records (chapter_num, source_speaker_form, source_addressee_form, "
            "source_excerpt, russian_excerpt) VALUES (1, 'Alice', 'Bob', 'Hello', 'Привет')"
        )
        conn.execute(
            "INSERT INTO glossary_conflicts (chapter_num, source_term, expected_target, "
            "observed_target, reason) VALUES (1, 'Alice', 'Алиса', 'Элис', 'Conflict')"
        )
        conn.execute(
            "INSERT INTO review_queue (chapter_num, issue_type, severity, source_stage, reason) "
            "VALUES (1, 'name', 'advisory', 'continuity', 'Conflict')"
        )
        conn.execute(
            "INSERT INTO section_calibration "
            "(model_id, role, source_units, reported_output_tokens, created_at) "
            "VALUES ('test', 'draft', 600, 800, '2026-01-01T00:00:00Z')"
        )
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"), store.write_transaction(conn):
        conn.execute(f'UPDATE "{table}" SET "{column}" = ?', ("invalid",))


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO book_meta (id) VALUES (2)",
        "INSERT INTO chapters (chapter_num, original_heading) VALUES (0, 'Invalid')",
        "INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (1, 0, 'Text')",
        "INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (0, 1, 'Text')",
        "INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (1, 1, '')",
        "UPDATE book_meta SET no_review = 2",
        "UPDATE book_meta SET auto_approve = -1",
        "UPDATE book_meta SET sample_export_complete = 2",
        "UPDATE chapters SET needs_regen = 2",
        (
            "INSERT INTO source_paragraphs (chapter_num, seq, text, is_scene_break) "
            "VALUES (1, 1, 'Text', 2)"
        ),
        (
            "INSERT INTO review_queue "
            "(chapter_num, para_seq, issue_type, severity, source_stage, reason) "
            "VALUES (1, 0, 'name', 'advisory', 'continuity', 'Conflict')"
        ),
    ],
)
def test_invalid_identifiers_empty_source_and_booleans_are_rejected(populated, sql):
    conn, _ = populated
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"), store.write_transaction(conn):
        conn.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (2, 1, 'Text')",
        (
            "INSERT INTO glossary_aliases (entity_id, source_alias, target_alias) "
            "VALUES (2, 'Al', 'Эл')"
        ),
        "INSERT INTO character_facts (entity_id, chapter_num, fact_text) VALUES (2, 1, 'Fact')",
        "INSERT INTO character_facts (entity_id, chapter_num, fact_text) VALUES (1, 2, 'Fact')",
        (
            "INSERT INTO dialogue_records (chapter_num, source_speaker_form, source_addressee_form, "
            "source_excerpt, russian_excerpt) VALUES (2, 'Alice', 'Bob', 'Hi', 'Привет')"
        ),
        (
            "INSERT INTO dialogue_records (chapter_num, source_speaker_form, source_addressee_form, "
            "speaker_entity_id, source_excerpt, russian_excerpt) "
            "VALUES (1, 'Alice', 'Bob', 2, 'Hi', 'Привет')"
        ),
        (
            "INSERT INTO dialogue_records (chapter_num, source_speaker_form, source_addressee_form, "
            "addressee_entity_id, source_excerpt, russian_excerpt) "
            "VALUES (1, 'Alice', 'Bob', 2, 'Hi', 'Привет')"
        ),
        "INSERT INTO chapter_entities (chapter_num, entity_id) VALUES (2, 1)",
        "INSERT INTO chapter_entities (chapter_num, entity_id) VALUES (1, 2)",
        (
            "INSERT INTO glossary_conflicts (chapter_num, source_term, expected_target, "
            "observed_target, reason) VALUES (2, 'Alice', 'Алиса', 'Элис', 'Conflict')"
        ),
        (
            "INSERT INTO glossary_conflicts (chapter_num, entity_id, source_term, expected_target, "
            "observed_target, reason) VALUES (1, 2, 'Alice', 'Алиса', 'Элис', 'Conflict')"
        ),
        (
            "INSERT INTO review_queue (chapter_num, issue_type, severity, source_stage, reason) "
            "VALUES (2, 'name', 'advisory', 'continuity', 'Conflict')"
        ),
    ],
)
def test_chapter_and_entity_references_cannot_dangle(populated, sql):
    conn, _ = populated
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"), store.write_transaction(conn):
        conn.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO glossary (type, source, target) VALUES ('character', 'Alice', 'Алиса')",
        "INSERT INTO glossary_aliases (source_alias, target_alias) VALUES ('Al', 'Эл')",
        "INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (1, 1, 'Text')",
        "INSERT INTO chapter_entities (chapter_num, entity_id) VALUES (1, 1)",
    ],
)
def test_canonical_terms_aliases_and_source_identities_are_unique(populated, sql):
    conn, _ = populated
    with store.write_transaction(conn):
        conn.execute(
            "INSERT INTO glossary_aliases (source_alias, target_alias) VALUES ('Al', 'Эл')"
        )
        conn.execute("INSERT INTO source_paragraphs (chapter_num, seq, text) VALUES (1, 1, 'Text')")
        conn.execute("INSERT INTO chapter_entities (chapter_num, entity_id) VALUES (1, 1)")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"), store.write_transaction(conn):
        conn.execute(sql)


def test_alias_mapping_can_precede_entity_identity_reveal(populated):
    conn, _ = populated
    with store.write_transaction(conn):
        conn.execute(
            "INSERT INTO glossary_aliases (source_alias, target_alias, origin) "
            "VALUES ('The Witch', 'Ведьма', 'seed')"
        )
    assert conn.execute("SELECT entity_id, link_chapter_num FROM glossary_aliases").fetchone() == (
        None,
        None,
    )
    with store.write_transaction(conn):
        conn.execute("UPDATE glossary_aliases SET entity_id = 1, link_chapter_num = 0")
    assert conn.execute("SELECT entity_id, link_chapter_num FROM glossary_aliases").fetchone() == (
        1,
        0,
    )


def test_write_transaction_commits_and_rolls_back_atomically(database):
    conn, db_path = database
    with store.write_transaction(conn):
        assert conn.in_transaction
        conn.execute("INSERT INTO book_meta (id, title) VALUES (1, 'Committed')")
    assert not conn.in_transaction
    with pytest.raises(RuntimeError, match="interrupted"), store.write_transaction(conn):
        conn.execute("UPDATE book_meta SET title = 'Uncommitted'")
        raise RuntimeError("interrupted")
    assert not conn.in_transaction
    with closing(store.open_readonly(db_path)) as reader:
        assert reader.execute("SELECT title FROM book_meta").fetchone() == ("Committed",)


def test_write_transaction_rolls_back_on_cancellation(database):
    conn, _ = database
    with pytest.raises(KeyboardInterrupt), store.write_transaction(conn):
        conn.execute("INSERT INTO book_meta (id) VALUES (1)")
        raise KeyboardInterrupt
    assert not conn.in_transaction
    assert conn.execute("SELECT id FROM book_meta").fetchall() == []


def test_readonly_missing_database_does_not_create_it(tmp_path):
    db_path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        store.open_readonly(db_path)
    assert not db_path.exists()


def test_readonly_transaction_leaves_readonly_database_and_directory_untouched(tmp_path):
    db_path = tmp_path / "книга #100%.db"
    with closing(store.open_writer(db_path)) as writer:
        store.init_schema(writer)
        with store.write_transaction(writer):
            writer.execute("INSERT INTO book_meta (id, title) VALUES (1, 'Book')")
    original_bytes = db_path.read_bytes()
    original_mode = db_path.stat().st_mode
    db_path.chmod(stat.S_IREAD)
    before = db_path.stat()
    filenames = set(tmp_path.iterdir())
    try:
        with closing(store.open_readonly(db_path)) as reader:
            assert reader.autocommit is True
            assert reader.execute("PRAGMA busy_timeout").fetchone() == (5000,)
            assert not reader.in_transaction
            with store.read_transaction(reader):
                assert reader.in_transaction
                assert reader.execute("SELECT title FROM book_meta").fetchone() == ("Book",)
                with pytest.raises(sqlite3.OperationalError, match="readonly"):
                    reader.execute("UPDATE book_meta SET title = 'Changed'")
            assert not reader.in_transaction
            with pytest.raises(RuntimeError, match="interrupted"), store.read_transaction(reader):
                raise RuntimeError("interrupted")
            assert not reader.in_transaction
        assert db_path.read_bytes() == original_bytes
        assert db_path.stat().st_mtime_ns == before.st_mtime_ns
        assert set(tmp_path.iterdir()) == filenames
    finally:
        db_path.chmod(original_mode)


@pytest.mark.parametrize(
    ("raw_bytes", "expected"),
    [
        (None, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
        (b"", "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"),
        (b"abc", "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"),
    ],
)
def test_overrides_hash_uses_raw_bytes_or_empty_digest(tmp_path, raw_bytes, expected):
    overrides_path = tmp_path / "glossary-overrides.tsv"
    if raw_bytes is not None:
        overrides_path.write_bytes(raw_bytes)
    assert store.compute_overrides_sha256(overrides_path) == expected


def test_overrides_hash_does_not_normalize_newlines_or_unicode(tmp_path):
    overrides_path = tmp_path / "glossary-overrides.tsv"
    raw_bytes = "name\tимя\r\n".encode()
    overrides_path.write_bytes(raw_bytes)
    assert store.compute_overrides_sha256(overrides_path) == hashlib.sha256(raw_bytes).hexdigest()
