import json
import shutil
import sqlite3
from contextlib import closing

import pytest
from _proofread_harness import (
    CHEAP_MODEL,
    DRAFT_MODEL,
    EDITOR_MODEL,
    PipelineWorker,
    empty_memory,
    read_row,
)

from retranslator import context, export, lifecycle, runner, store
from retranslator.__main__ import main
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book
from retranslator.seed import (
    SeedAlignmentError,
    parse_seed_chapters,
    seed_chapters,
    seed_glossary,
)
from retranslator.translation import decode_prose_paragraphs

SEED_HEADING_1 = "Глава 1. Начало"
SEED_HEADING_2 = "Глава 2. Продолжение"
SEED_PARAGRAPHS_1 = ("Первый абзац.", "Второй абзац.")
SEED_PARAGRAPHS_2 = ("Третий абзац.",)


def _prepare_book(tmp_path, *, chapters=3, multivolume=False, name="novel.txt"):
    book = tmp_path / name
    if multivolume:
        text = (
            "第一卷 启程\n第一章 开始\n\n林恩出发了。\n\n第二卷 远行\n第一章 归来\n\n林恩回来了。\n"
        )
    else:
        headings = ["第一章 启程", "第二章 出发", "第三章 归来", "第四章 终章"]
        bodies = ["林恩出发了。", "林恩继续前行。", "林恩回到家乡。", "林恩休息了。"]
        chunks = [f"{headings[index]}\n\n{bodies[index]}" for index in range(chapters)]
        text = "\n\n".join(chunks) + "\n"
    book.write_text(text, encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book)
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    return book, paths


def _seed_chapters_text(chapters):
    blocks = [f"{heading}\n\n" + "\n\n".join(paragraphs) for heading, paragraphs in chapters]
    return "\n\n".join(blocks) + "\n"


def _write_seed(tmp_path, text, *, name="existing.ru.txt"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return path


def _backup_files(paths):
    if not paths.backups_dir.is_dir():
        return []
    return sorted(paths.backups_dir.glob("book-*.db"))


def _execute(paths, sql, params=()):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(sql, params)


def _log_records(paths):
    log_path = paths.logs_dir / "runner.log"
    if not log_path.is_file():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]


def _chapter_memory(chapter_num):
    if chapter_num == 1:
        return empty_memory(
            terms=[
                {
                    "source": "林恩",
                    "target": "Линн",
                    "type": "character",
                    "notes": "герой",
                    "gender": "m",
                    "speech": "спокойная",
                    "address_rules": "ты",
                }
            ],
            aliases=[
                {
                    "source_alias": "Лин",
                    "target_alias": "Линн",
                    "canonical_source": "林恩",
                }
            ],
            character_facts=[{"character_source": "林恩", "fact_text": "Храбрец."}],
            dialogue_records=[
                {
                    "source_speaker_form": "林恩",
                    "source_addressee_form": "Отец",
                    "speaker_canonical_source": "林恩",
                    "register": "ty",
                    "source_excerpt": "林恩 сказал.",
                    "russian_excerpt": "Линн сказал.",
                }
            ],
            chapter_entities=["林恩"],
            summary_l0="Линн отправляется в путь.",
        )
    if chapter_num == 2:
        return empty_memory(
            chapter_entities=["林恩"],
            summary_l0="Линн продолжает путь.",
        )
    return empty_memory(summary_l0="Линн возвращается домой.")


def _memory_responder(root):
    chapter_num = int(root.findtext("./chapter_number") or "0")
    return _chapter_memory(chapter_num)


def _seed_glossary_tsv(tmp_path, *, name="seed-glossary.tsv"):
    path = tmp_path / name
    path.write_text(
        "source\ttarget\ttype\tnotes\n"
        "林恩\tЛинн\tcharacter\tглавный герой\n"
        "Alice\tАлиса\tcharacter\t\n"
        "Мир\tМир\n"
        "Мир\tМир\tother\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("content", "line_num", "fragment"),
    [
        ("林恩\tЛинн\nOnlyOneColumn\n", 2, "columns"),
        ("林恩\tЛинн\tcharacter\nBad\tПлохо\ttype\tnotes\textra\n", 2, "columns"),
        ("林恩\tЛинн\tmagic\n", 1, "unknown entity type"),
        ("林恩\tЛинн\n林恩\tЛинь\n", 2, "conflicting duplicate"),
        ("林恩\t\n", 1, "target column"),
        ("\tЛинн\n", 1, "source column"),
    ],
)
def test_seed_glossary_rejects_invalid_rows_without_touching_state(
    tmp_path, content, line_num, fragment
):
    book, paths = _prepare_book(tmp_path)
    _execute(paths, "UPDATE book_meta SET chapters_since_backup = 9")
    overrides = paths.overrides_path
    overrides.write_text("Alice\tАлиса-диск\tcharacter\tmain\n", encoding="utf-8")
    overrides_before = overrides.read_bytes()
    db_before = paths.db_path.read_bytes()
    tsv = tmp_path / "bad.tsv"
    tsv.write_text(content, encoding="utf-8")

    with pytest.raises(export.OverridesValidationError) as caught:
        seed_glossary(book, tsv)

    error = caught.value
    assert error.path == tsv
    assert error.line_num == line_num
    assert fragment in error.reason.casefold() or fragment in str(error).casefold()
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []
    assert paths.overrides_path.read_bytes() == overrides_before
    records = _log_records(paths)
    assert any(
        record["stage"] == "seed_glossary" and record["outcome"] == "paused" for record in records
    )


def test_seed_glossary_rejects_invalid_utf8_and_missing_file(tmp_path):
    book, paths = _prepare_book(tmp_path)
    db_before = paths.db_path.read_bytes()
    invalid = tmp_path / "invalid.tsv"
    invalid.write_bytes(b"Alice\t\xd0\x90\n\xff\xfe\n")

    with pytest.raises(export.OverridesValidationError) as caught:
        seed_glossary(book, invalid)

    assert caught.value.path == invalid
    assert caught.value.line_num == 2
    assert "utf-8" in caught.value.reason.casefold()
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []

    missing = tmp_path / "missing.tsv"
    with pytest.raises(FileNotFoundError) as missing_error:
        seed_glossary(book, missing)
    assert "missing.tsv" in str(missing_error.value)
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def test_seed_glossary_rejects_invalid_existing_overrides_before_backup(tmp_path):
    book, paths = _prepare_book(tmp_path)
    paths.overrides_path.write_text("Alice\tАлиса\talien\n", encoding="utf-8")
    overrides_before = paths.overrides_path.read_bytes()
    db_before = paths.db_path.read_bytes()
    tsv = _seed_glossary_tsv(tmp_path)

    with pytest.raises(export.OverridesValidationError) as caught:
        seed_glossary(book, tsv)

    assert caught.value.path == paths.overrides_path
    assert paths.overrides_path.read_bytes() == overrides_before
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def test_seed_glossary_validation_failure_via_cli_returns_nonzero(tmp_path, capsys):
    book, paths = _prepare_book(tmp_path)
    db_before = paths.db_path.read_bytes()
    tsv = tmp_path / "bad.tsv"
    tsv.write_text("林恩\tЛинн\tmagic\n", encoding="utf-8")

    code = main(["translate", str(book), "--seed-glossary", str(tsv)])

    assert code == 1
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert "magic" in captured.err
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def test_seed_glossary_imports_seed_layer_with_backup_and_refreshes_tsv(tmp_path):
    book, paths = _prepare_book(tmp_path)
    _execute(paths, "UPDATE book_meta SET chapters_since_backup = 12")
    _execute(
        paths,
        "INSERT INTO glossary (type, source, target, notes, origin, origin_chapter_num) "
        "VALUES ('character', '林恩', 'Старый', 'old', 'auto', 4)",
    )
    paths.overrides_path.write_text(
        "Alice\tАлиса-переопределение\tcharacter\tmain\n", encoding="utf-8"
    )
    overrides_before = paths.overrides_path.read_bytes()
    tsv = _seed_glossary_tsv(tmp_path)

    result = seed_glossary(book, tsv)

    assert result.book_path == paths.book_path
    assert result.source_path == tsv
    assert (result.imported_count, result.updated_count) == (2, 1)
    backups = _backup_files(paths)
    assert backups == [result.backup_path]
    assert result.backup_path.is_file()
    assert result.glossary_path == paths.glossary_path
    assert result.glossary_entry_count == 3
    assert "Imported 2" in result.format_summary()
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 12
    assert paths.overrides_path.read_bytes() == overrides_before

    source_row = read_row(paths, "glossary", "WHERE source = ?", ("林恩",))
    assert (source_row["target"], source_row["type"], source_row["origin"]) == (
        "Линн",
        "character",
        "seed",
    )
    assert source_row["origin_chapter_num"] is None
    world_row = read_row(paths, "glossary", "WHERE source = ?", ("Мир",))
    assert (world_row["target"], world_row["type"], world_row["origin"]) == (
        "Мир",
        "other",
        "seed",
    )

    rows = {}
    for line in paths.glossary_path.read_text(encoding="utf-8").splitlines():
        cells = line.split("\t")
        rows[cells[0]] = cells
    assert rows["林恩"][:3] == ["林恩", "Линн", "character"]
    assert rows["Мир"][:3] == ["Мир", "Мир", "other"]
    assert rows["Alice"][:3] == ["Alice", "Алиса-переопределение", "character"]


def test_seed_glossary_backup_failure_halts_before_mutation_and_preserves_backups(tmp_path):
    book, paths = _prepare_book(tmp_path)
    _execute(paths, "UPDATE book_meta SET chapters_since_backup = 7")
    earlier = store.create_verified_backup(paths)
    earlier_bytes = earlier.backup_path.read_bytes()
    tsv = _seed_glossary_tsv(tmp_path)

    def failing_verify(conn):
        raise store.BackupError("simulated corruption")

    with pytest.raises(runner.RunnerHaltError) as caught:
        seed_glossary(book, tsv, verify_backup_fn=failing_verify)

    assert caught.value.stage == "backup"
    assert _backup_files(paths) == [earlier.backup_path]
    assert earlier.backup_path.read_bytes() == earlier_bytes
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == "backup"
    assert meta["chapters_since_backup"] == 7
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM glossary").fetchone()[0] == 0
    assert not paths.glossary_path.exists()
    records = _log_records(paths)
    assert any(record["stage"] == "backup" and record["outcome"] == "halted" for record in records)


def test_seed_glossary_cli_success(tmp_path, capsys):
    book, paths = _prepare_book(tmp_path)
    tsv = _seed_glossary_tsv(tmp_path)

    code = main(["translate", str(book), "--seed-glossary", str(tsv)])

    assert code == 0
    captured = capsys.readouterr()
    assert "Seed glossary" in captured.out or "Imported" in captured.out
    assert _backup_files(paths)
    assert read_row(paths, "glossary", "WHERE source = ?", ("林恩",))["target"] == "Линн"


@pytest.mark.parametrize(
    ("case", "multivolume", "seed_text", "fragment"),
    [
        (
            "out-of-order",
            False,
            "Глава 2. Второй\n\nТекст два.\n\nГлава 1. Первый\n\nТекст один.\n",
            "out-of-order",
        ),
        (
            "duplicate",
            False,
            "Глава 1. Первый\n\nТекст один.\n\nГлава 1. Ещё\n\nТекст два.\n",
            "duplicate",
        ),
        (
            "internal-gap",
            False,
            "Глава 1. Первый\n\nТекст один.\n\nГлава 3. Третий\n\nТекст три.\n",
            "gap",
        ),
        (
            "multi-volume-ambiguous",
            True,
            "Глава 1. Начало\n\nТекст один.\n",
            "volume",
        ),
        (
            "missing-number",
            False,
            "Глава 9. Девятый\n\nТекст девять.\n",
            "missing",
        ),
        (
            "unheaded-prose",
            False,
            "Просто текст без заголовка.\n",
            "unheaded",
        ),
        (
            "more-seed-chapters",
            False,
            (
                "Глава 1. Первый\n\nТекст один.\n\n"
                "Глава 2. Второй\n\nТекст два.\n\n"
                "Глава 3. Третий\n\nТекст три.\n\n"
                "Глава 4. Четвёртый\n\nТекст четыре.\n"
            ),
            "only",
        ),
    ],
)
def test_seed_chapters_ambiguous_alignment_pauses_even_under_auto(
    tmp_path, case, multivolume, seed_text, fragment
):
    book, paths = _prepare_book(tmp_path, multivolume=multivolume)
    _execute(paths, "UPDATE book_meta SET chapters_since_backup = 5")
    seed_file = _write_seed(tmp_path, seed_text)
    db_before = paths.db_path.read_bytes()
    worker = PipelineWorker(paths)

    with (
        OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client,
        pytest.raises(SeedAlignmentError) as caught,
    ):
        seed_chapters(book, seed_file, client=client, auto=True)

    error = caught.value
    assert error.diagnostics
    assert any(fragment in diagnostic.casefold() for diagnostic in error.diagnostics)
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []
    assert worker.models == []
    records = _log_records(paths)
    assert any(record["stage"] == "seed" and record["outcome"] == "paused" for record in records)
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 5


def test_seed_chapters_rejects_conflicting_volume_heading_for_unique_chapter(tmp_path):
    book = tmp_path / "volume-series.txt"
    book.write_text("Том 1\nГлава 5. Начало\n\nЛинн начал путь.\n", encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book)
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    seed_file = _write_seed(tmp_path, "Том 2\nГлава 5. Начало\n\nЛинн начал путь.\n")
    db_before = paths.db_path.read_bytes()

    with pytest.raises(SeedAlignmentError) as caught:
        seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL, auto=True)

    assert any("volume" in diagnostic.casefold() for diagnostic in caught.value.diagnostics)
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def _install_hot_journal(paths, tmp_path, sql):
    live_db = paths.db_path
    live_journal = live_db.with_name(live_db.name + "-journal")
    snapshot_db = tmp_path / "hot-book.db"
    snapshot_journal = tmp_path / "hot-book.db-journal"
    conn = sqlite3.connect(live_db, isolation_level=None)
    try:
        conn.execute("PRAGMA cache_size=1")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(sql)
        assert live_journal.is_file()
        shutil.copyfile(live_db, snapshot_db)
        shutil.copyfile(live_journal, snapshot_journal)
    finally:
        conn.execute("ROLLBACK")
        conn.close()
    paths.db_path.write_bytes(snapshot_db.read_bytes())
    live_journal.write_bytes(snapshot_journal.read_bytes())
    return live_journal


def test_seed_glossary_recovers_hot_journal_before_backup(tmp_path):
    book, paths = _prepare_book(tmp_path)
    _execute(paths, "UPDATE book_meta SET title = 'Original Title' WHERE id = 1")
    journal = _install_hot_journal(
        paths,
        tmp_path,
        "UPDATE book_meta SET title = 'Uncommitted Title', chapters_since_backup = 99 WHERE id = 1",
    )
    tsv = _seed_glossary_tsv(tmp_path)

    result = seed_glossary(book, tsv)

    assert not journal.exists()
    assert result.imported_count == 3
    assert result.backup_path.is_file()
    meta = read_row(paths, "book_meta")
    assert meta["title"] == "Original Title"
    assert meta["chapters_since_backup"] == 0


def test_seed_chapters_recovers_hot_journal_before_read_and_backup(tmp_path):
    book, paths = _prepare_book(tmp_path)
    _execute(paths, "UPDATE book_meta SET title = 'Original Title' WHERE id = 1")
    journal = _install_hot_journal(
        paths,
        tmp_path,
        "UPDATE book_meta SET title = 'Uncommitted Title', chapters_since_backup = 99 WHERE id = 1",
    )
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text([(SEED_HEADING_1, SEED_PARAGRAPHS_1)]),
    )
    worker = PipelineWorker(paths, memory_responder=_memory_responder)

    with OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client:
        result = seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL, client=client)

    assert not journal.exists()
    assert result.seeded_chapters == (1,)
    assert result.backup_path.is_file()
    assert read_row(paths, "book_meta")["title"] == "Original Title"


def test_seed_chapters_ambiguous_alignment_cli_auto_returns_nonzero(tmp_path, capsys):
    book, paths = _prepare_book(tmp_path)
    seed_file = _write_seed(
        tmp_path,
        "Глава 2. Второй\n\nТекст два.\n\nГлава 1. Первый\n\nТекст один.\n",
    )
    db_before = paths.db_path.read_bytes()

    code = main(
        [
            "translate",
            str(book),
            "--seed",
            str(seed_file),
            "--auto",
            "--cheap-model",
            CHEAP_MODEL,
        ]
    )

    assert code == 1
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert "out-of-order" in captured.err
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def test_seed_chapters_rejects_target_already_translated_before_backup(tmp_path):
    book, paths = _prepare_book(tmp_path)
    _execute(
        paths,
        "UPDATE chapters SET translation_status = 'translated', final_prose = ? "
        "WHERE chapter_num = 1",
        (json.dumps(["Готово."], ensure_ascii=False),),
    )
    db_before = paths.db_path.read_bytes()
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text([(SEED_HEADING_1, SEED_PARAGRAPHS_1)]),
    )

    with pytest.raises(SeedAlignmentError) as caught:
        seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL)

    assert any("already" in diagnostic.casefold() for diagnostic in caught.value.diagnostics)
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def test_seed_chapters_rejects_invalid_overrides_before_backup(tmp_path):
    book, paths = _prepare_book(tmp_path)
    paths.overrides_path.write_text("Alice\tАлиса\talien\n", encoding="utf-8")
    overrides_before = paths.overrides_path.read_bytes()
    db_before = paths.db_path.read_bytes()
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text([(SEED_HEADING_1, SEED_PARAGRAPHS_1)]),
    )

    with pytest.raises(export.OverridesValidationError):
        seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL)

    assert paths.overrides_path.read_bytes() == overrides_before
    assert paths.db_path.read_bytes() == db_before
    assert _backup_files(paths) == []


def test_seed_chapters_imports_verbatim_and_bootstraps_memory_end_to_end(tmp_path):
    book, paths = _prepare_book(tmp_path)
    _execute(paths, "UPDATE book_meta SET chapters_since_backup = 12")
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text(
            [
                (SEED_HEADING_1, SEED_PARAGRAPHS_1),
                (SEED_HEADING_2, SEED_PARAGRAPHS_2),
            ]
        ),
    )
    worker = PipelineWorker(paths, memory_responder=_memory_responder)

    with OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client:
        result = seed_chapters(
            book,
            seed_file,
            cheap_model=CHEAP_MODEL,
            client=client,
        )

    assert result.book_path == paths.book_path
    assert result.source_path == seed_file
    assert result.seeded_chapters == (1, 2)
    assert result.skipped_already_seeded == ()
    assert result.published is True
    assert result.txt_path == paths.output_txt_path("ru")
    assert result.glossary_path == paths.glossary_path
    backups = _backup_files(paths)
    assert backups == [result.backup_path]
    assert result.backup_path.is_file()
    assert "Seeded 2 chapters" in result.format_summary()
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 0
    assert worker.memory_models == [CHEAP_MODEL, CHEAP_MODEL]
    assert worker.alignment_models == []
    assert worker.draft_models == []
    assert worker.proofread_models == []

    expected = {
        1: (SEED_HEADING_1, SEED_PARAGRAPHS_1, "Линн отправляется в путь."),
        2: (SEED_HEADING_2, SEED_PARAGRAPHS_2, "Линн продолжает путь."),
    }
    for chapter_num, (heading, paragraphs, summary) in expected.items():
        row = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert row["translated_heading"] == heading
        assert tuple(decode_prose_paragraphs(row["final_prose"])) == paragraphs
        assert row["final_alignment"] is None
        assert row["draft_prose"] is None
        assert row["origin"] == "seed"
        assert row["translation_status"] == "seeded"
        assert row["proofread_status"] == "exempt"
        assert row["needs_regen"] == 0
        assert row["summary_l0"] == summary

    glossary_row = read_row(paths, "glossary", "WHERE source = ?", ("林恩",))
    assert (glossary_row["target"], glossary_row["origin"]) == ("Линн", "seed")
    alias_row = read_row(paths, "glossary_aliases", "WHERE source_alias = ?", ("Лин",))
    assert alias_row["origin"] == "seed"
    fact = read_row(paths, "character_facts", "WHERE chapter_num = 1")
    assert (fact["fact_text"], fact["origin"]) == ("Храбрец.", "seed")
    dialogue = read_row(paths, "dialogue_records", "WHERE chapter_num = 1")
    assert (dialogue["russian_excerpt"], dialogue["origin"]) == ("Линн сказал.", "seed")
    assert read_row(paths, "chapters")["summary_l0"] == "Линн отправляется в путь."
    for chapter_num in (1, 2):
        count = len(
            [
                c
                for c in _rows(paths, "SELECT chapter_num FROM chapter_entities")
                if c[0] == chapter_num
            ]
        )
        assert count >= 1

    exported = export.export_book(book)
    expected_text = (
        "Глава 1. Начало\n\nПервый абзац.\n\nВторой абзац.\n\n"
        "Глава 2. Продолжение\n\nТретий абзац.\n"
    )
    assert exported.chapter_count == 2
    assert paths.output_txt_path("ru").read_text(encoding="utf-8") == expected_text
    assert exported.glossary_entry_count >= 2

    seeded_before = [
        dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,)))
        for chapter_num in (1, 2)
    ]
    review_worker = PipelineWorker(paths)
    with OmpClient(subprocess_runner=review_worker, logs_dir=paths.logs_dir) as client:
        review_summary = runner.run_translation(
            book,
            client=client,
            no_review=False,
            chapters_range="1-2",
            auto=True,
        )
    assert review_summary.chapters_translated == 0
    assert review_worker.models == []
    for chapter_num, before in zip((1, 2), seeded_before, strict=True):
        after = dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,)))
        assert after == before

    ch3_worker = PipelineWorker(paths, memory_responder=_memory_responder)
    with OmpClient(subprocess_runner=ch3_worker, logs_dir=paths.logs_dir) as client:
        summary = runner.run_translation(
            book,
            client=client,
            no_review=True,
            chapters_range="3",
            auto=True,
        )
    assert summary.chapters_translated == 1
    assert len(ch3_worker.draft_roots) == 1
    draft_root = ch3_worker.draft_roots[0]
    assert draft_root.findtext("./book/chapter_number") == "3"
    history = {node.attrib["num"]: node.text for node in draft_root.findall("./history/chapter")}
    assert history == {
        "1": "Линн отправляется в путь.",
        "2": "Линн продолжает путь.",
    }
    glossary_entries = [
        (entry.findtext("source"), entry.findtext("target"))
        for entry in draft_root.findall("./glossary/entry")
    ]
    assert ("林恩", "Линн") in glossary_entries
    facts = [node.text for node in draft_root.findall("./glossary/entry/facts/fact")]
    assert "Храбрец." in facts
    dialogue_excerpts = [
        node.text for node in draft_root.findall("./earlier_dialogue/record/target_excerpt")
    ]
    assert "Линн сказал." in dialogue_excerpts
    previous = [node.text for node in draft_root.findall("./previous_translation/paragraph")]
    assert "Третий абзац." in previous

    direct_worker = PipelineWorker(paths)
    with (
        OmpClient(subprocess_runner=direct_worker, logs_dir=paths.logs_dir) as client,
        pytest.raises(
            ValueError,
            match="Chapter 1 is seeded and exempt from translation or proofreading",
        ),
    ):
        runner.translate_chapter(
            paths,
            chapter_num=1,
            client=client,
            translation_model=DRAFT_MODEL,
            cheap_model=CHEAP_MODEL,
            target_lang="ru",
            no_review=False,
        )
    assert direct_worker.models == []


def _rows(paths, sql, params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        return conn.execute(sql, params).fetchall()


def test_seed_chapters_backup_failure_halts_before_chapter_mutation(tmp_path):
    book, paths = _prepare_book(tmp_path, chapters=2)
    _execute(paths, "UPDATE book_meta SET chapters_since_backup = 6")
    earlier = store.create_verified_backup(paths)
    earlier_bytes = earlier.backup_path.read_bytes()
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text([(SEED_HEADING_1, SEED_PARAGRAPHS_1)]),
    )

    def failing_verify(conn):
        raise store.BackupError("simulated corruption")

    with pytest.raises(runner.RunnerHaltError) as caught:
        seed_chapters(
            book,
            seed_file,
            cheap_model=CHEAP_MODEL,
            verify_backup_fn=failing_verify,
        )

    assert caught.value.stage == "backup"
    assert _backup_files(paths) == [earlier.backup_path]
    assert earlier.backup_path.read_bytes() == earlier_bytes
    meta = read_row(paths, "book_meta")
    assert (meta["run_state"], meta["last_error_stage"]) == ("halted", "backup")
    assert meta["chapters_since_backup"] == 6
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert (chapter["origin"], chapter["translation_status"]) == ("generated", "pending")
    assert chapter["final_prose"] is None
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM glossary").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM character_facts").fetchone()[0] == 0


def test_seed_chapters_resume_is_idempotent_and_conflict_pauses(tmp_path):
    book, paths = _prepare_book(tmp_path, chapters=2)
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text(
            [
                (SEED_HEADING_1, SEED_PARAGRAPHS_1),
                (SEED_HEADING_2, SEED_PARAGRAPHS_2),
            ]
        ),
    )
    worker = PipelineWorker(paths, memory_responder=_memory_responder)
    with OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client:
        first = seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL, client=client)
    assert first.seeded_chapters == (1, 2)
    assert len(worker.memory_models) == 2

    resume_worker = PipelineWorker(paths, memory_responder=_memory_responder)
    with OmpClient(subprocess_runner=resume_worker, logs_dir=paths.logs_dir) as client:
        resumed = seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL, client=client)
    assert resumed.seeded_chapters == ()
    assert resumed.skipped_already_seeded == (1, 2)
    assert resume_worker.memory_models == []

    backups_before = _backup_files(paths)
    db_before = paths.db_path.read_bytes()
    conflicts = _write_seed(
        tmp_path,
        _seed_chapters_text(
            [
                (SEED_HEADING_1, ("Совсем другой текст.",)),
                (SEED_HEADING_2, SEED_PARAGRAPHS_2),
            ]
        ),
        name="conflict.ru.txt",
    )
    with pytest.raises(SeedAlignmentError) as caught:
        seed_chapters(book, conflicts, cheap_model=CHEAP_MODEL)

    assert any("conflict" in item.casefold() for item in caught.value.diagnostics)
    assert _backup_files(paths) == backups_before
    assert paths.db_path.read_bytes() == db_before


def test_seed_operations_respect_runner_lock(tmp_path):
    book, paths = _prepare_book(tmp_path)
    tsv = _seed_glossary_tsv(tmp_path)
    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text([(SEED_HEADING_1, SEED_PARAGRAPHS_1)]),
    )

    with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
        with pytest.raises(lifecycle.RunnerLockError):
            seed_glossary(book, tsv)
        with pytest.raises(lifecycle.RunnerLockError):
            seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL)

    assert _backup_files(paths) == []
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM glossary").fetchone()[0] == 0


def test_parse_seed_chapters_preserves_headings_and_prose_verbatim():
    parsed = parse_seed_chapters(
        "Пролог\n\nВступление.\n\n"
        "Глава 1. Начало\n\nПервый абзац.\n\nВторой абзац.\n\n"
        "Глава 2. Продолжение\n\nТретий абзац.\n"
    )

    assert [
        (chapter.index, chapter.heading, chapter.section_kind, chapter.paragraphs)
        for chapter in parsed
    ] == [
        (1, "Пролог", "prologue", ("Вступление.",)),
        (2, "Глава 1. Начало", "chapter", ("Первый абзац.", "Второй абзац.")),
        (3, "Глава 2. Продолжение", "chapter", ("Третий абзац.",)),
    ]


def test_seeded_chapter_memory_obeys_strict_less_than_n_cutoff(tmp_path):
    book, paths = _prepare_book(tmp_path)
    tsv = tmp_path / "seed-glossary.tsv"
    tsv.write_text("林恩\tЛинн\tcharacter\tглоссарий\n", encoding="utf-8")
    seed_glossary(book, tsv)

    seed_file = _write_seed(
        tmp_path,
        _seed_chapters_text([(SEED_HEADING_2, SEED_PARAGRAPHS_2)]),
        name="chapter2_only.ru.txt",
    )
    worker = PipelineWorker(
        paths,
        memory_responder=lambda _prompt: empty_memory(
            summary_l0="Вторая глава о башне.",
            terms=[
                {
                    "source": "石塔",
                    "target": "Каменная башня",
                    "type": "place",
                    "notes": "секрет второй главы",
                }
            ],
            chapter_entities=["石塔"],
        ),
    )
    with OmpClient(subprocess_runner=worker, logs_dir=paths.logs_dir) as client:
        seed_chapters(book, seed_file, cheap_model=CHEAP_MODEL, client=client)

    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        ch1_ctx = context.build_chapter_context(
            conn,
            chapter_num=1,
            source_text="林恩走进石塔。",
            overrides=[],
            style_text="",
        )
        ch3_ctx = context.build_chapter_context(
            conn,
            chapter_num=3,
            source_text="林恩走进石塔。",
            overrides=[],
            style_text="",
        )
        ch1_hints, _ = runner.load_memory_glossary_hints(conn, chapter_num=1)
        ch3_hints, _ = runner.load_memory_glossary_hints(conn, chapter_num=3)

    # Book-wide --seed-glossary term (origin_chapter_num IS NULL) is known in Ch 1.
    ch1_by_source = {entry.source: entry for entry in ch1_ctx.glossary_entries}
    assert ch1_by_source["林恩"].notes == "глоссарий"
    assert ("林恩", "Линн", "character") in ch1_hints
    # Chapter-2 seeded memory (origin_chapter_num = 2) must NOT leak notes/hints into Ch 1.
    assert ch1_by_source["石塔"].notes is None
    assert ("石塔", "Каменная башня", "place") not in ch1_hints
    # Chapter 3 strictly after Ch 2 sees Ch 2's seeded memory normally.
    ch3_by_source = {entry.source: entry for entry in ch3_ctx.glossary_entries}
    assert ch3_by_source["石塔"].notes == "секрет второй главы"
    assert ("石塔", "Каменная башня", "place") in ch3_hints
