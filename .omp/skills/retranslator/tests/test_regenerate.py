import sqlite3
from contextlib import closing
from xml.etree import ElementTree

import pytest
from _proofread_harness import (
    CHEAP_MODEL,
    DRAFT_MODEL,
    EDITOR_MODEL,
    PipelineWorker,
    empty_memory,
    execute,
    install_worker,
    log_records,
    make_paths,
    query_rows,
    read_row,
    revised_text,
    write_book,
)

from retranslator import export, lifecycle, store
from retranslator.__main__ import main
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book
from retranslator.runner import RunnerHaltError, run_translation
from retranslator.seed import seed_chapters, seed_glossary


def backup_files(paths):
    if not paths.backups_dir.is_dir():
        return []
    return sorted(paths.backups_dir.glob("book-*.db"))


def draft_responder(prefix, heading=None):
    def responder(root):
        body = "\n\n".join(
            f"{prefix} {node.text or ''}" for node in root.findall("./source/paragraph")
        )
        if heading is not None and root.find("./source/chapter_heading") is not None:
            return f"<chapter_heading>{heading}</chapter_heading>\n\n{body}"
        return body

    return responder


def assert_only_chapter_roots(worker, chapter_label):
    for root in worker.draft_roots:
        assert root.findtext("./book/chapter_number") == chapter_label
    for root in worker.proofread_roots:
        assert root.findtext("./book/chapter_number") == chapter_label
    for root in worker.memory_roots:
        assert root.findtext("./chapter_number") == chapter_label


def test_regenerate_requires_chapters_range_without_db_changes(tmp_path, capsys):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    db_before = paths.db_path.read_bytes()

    with pytest.raises(ValueError, match=r"--regenerate requires --chapters <range>"):
        run_translation(paths.book_path, regenerate=True)
    assert paths.db_path.read_bytes() == db_before
    assert backup_files(paths) == []

    code = main(["translate", str(paths.book_path), "--regenerate"])
    assert code == 1
    assert "--regenerate requires --chapters <range>" in capsys.readouterr().err
    assert paths.db_path.read_bytes() == db_before
    assert backup_files(paths) == []


def test_cli_regenerate_rejects_seed_flags_without_db_changes(tmp_path, capsys):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    db_before = paths.db_path.read_bytes()
    seed_file = tmp_path / "seed.txt"
    seed_file.write_text("Chapter 1\n\nТекст.\n", encoding="utf-8")
    glossary_file = tmp_path / "seed.tsv"
    glossary_file.write_text(
        "source\ttarget\ttype\tnotes\nSeed\tСид\tcharacter\t\n", encoding="utf-8"
    )

    for flag, value in (("--seed", seed_file), ("--seed-glossary", glossary_file)):
        code = main(
            [
                "translate",
                str(paths.book_path),
                "--regenerate",
                "--chapters",
                "1",
                flag,
                str(value),
            ]
        )
        assert code == 1
        assert "--regenerate cannot be combined with --seed or --seed-glossary" in (
            capsys.readouterr().err
        )
        assert paths.db_path.read_bytes() == db_before
        assert backup_files(paths) == []


def test_regenerate_rejects_unprepared_book_and_invalid_range(tmp_path):
    unprepared = tmp_path / "missing.txt"
    unprepared.write_text("Chapter 1\n\nТекст.\n", encoding="utf-8")
    missing_paths = store.WorkspacePaths.for_book(unprepared)
    with pytest.raises(ValueError, match="Cannot regenerate an unprepared book; prepare it first"):
        run_translation(unprepared, regenerate=True, chapters_range="1")
    assert not missing_paths.db_path.exists()
    assert backup_files(missing_paths) == []

    paths = make_paths(tmp_path)
    db_before = paths.db_path.read_bytes()
    with pytest.raises(ValueError, match="exceeds book chapter count 1"):
        run_translation(paths.book_path, regenerate=True, chapters_range="2")
    assert paths.db_path.read_bytes() == db_before
    assert backup_files(paths) == []


def test_regenerate_takes_verified_pre_operation_backup_and_keeps_counter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    initial_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        assert run_translation(paths.book_path, client=client, auto=True).chapters_translated == 2
    execute(paths, "UPDATE book_meta SET chapters_since_backup = 7 WHERE id = 1")
    old_ch2 = dict(read_row(paths, "chapters", "WHERE chapter_num = 2"))

    regen_worker = PipelineWorker(paths, draft_responder=draft_responder("Новый"))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client:
        result = run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="2",
            client=client,
            auto=True,
        )

    assert result.chapters_translated == 1
    backups = backup_files(paths)
    assert len(backups) == 1
    with closing(sqlite3.connect(backups[0])) as conn:
        backup_row = conn.execute(
            "SELECT final_prose, needs_regen, summary_l0 FROM chapters WHERE chapter_num = 2"
        ).fetchone()
        backup_meta = conn.execute(
            "SELECT chapters_since_backup FROM book_meta WHERE id = 1"
        ).fetchone()
    assert backup_row[0] == old_ch2["final_prose"]
    assert backup_row[1] == 0
    assert backup_row[2] == old_ch2["summary_l0"]
    assert backup_meta[0] == 7

    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["final_prose"] != old_ch2["final_prose"]
    assert "Новый" in ch2["final_prose"]
    assert ch2["needs_regen"] == 0
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 7
    records = log_records(paths)
    backup_completed = [
        record
        for record in records
        if record["stage"] == "backup" and record["outcome"] == "completed"
    ]
    assert backup_completed[-1]["backup_path"] == str(backups[0])
    marked = [
        record
        for record in records
        if record["stage"] == "regenerate" and record["outcome"] == "marked"
    ]
    assert len(marked) == 1
    assert (marked[0]["marked_count"], marked[0]["skipped_seed_count"]) == (1, 0)


def test_regenerate_backup_failure_halts_before_marking_and_worker_calls(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    initial_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        assert run_translation(paths.book_path, client=client, auto=True).chapters_translated == 2
    earlier = store.create_verified_backup(paths)
    earlier_bytes = earlier.backup_path.read_bytes()
    execute(paths, "UPDATE book_meta SET chapters_since_backup = 7 WHERE id = 1")
    before_chapters = [
        dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (number,))) for number in (1, 2)
    ]

    def failing_verify(conn):
        raise store.BackupError("simulated corruption")

    regen_worker = PipelineWorker(paths, draft_responder=draft_responder("Новый"))
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="2",
            client=client,
            auto=True,
            verify_backup_fn=failing_verify,
        )

    assert caught.value.stage == "backup"
    assert backup_files(paths) == [earlier.backup_path]
    assert earlier.backup_path.read_bytes() == earlier_bytes
    for number, before in zip((1, 2), before_chapters, strict=True):
        assert dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (number,))) == before
        assert before["needs_regen"] == 0
    assert regen_worker.models == []
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == "backup"
    assert meta["chapters_since_backup"] == 7
    assert any(
        record["stage"] == "backup" and record["outcome"] == "halted"
        for record in log_records(paths)
    )


def test_regenerate_skips_seeded_chapters_and_only_regenerates_generated(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",), ("uvwxyz0123",)))
    seed_file = tmp_path / "seed1.txt"
    seed_file.write_text("Chapter 1\n\nПосевной текст.", encoding="utf-8")
    seed_worker = PipelineWorker(
        paths, memory_responder=lambda root: empty_memory(summary_l0="Посевной итог.")
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=seed_worker) as client:
        seeded = seed_chapters(
            paths.book_path,
            seed_file,
            cheap_model=CHEAP_MODEL,
            client=client,
        )
    assert seeded.seeded_chapters == (1,)

    initial_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        assert run_translation(paths.book_path, client=client, auto=True).chapters_translated == 2
    ch1_before = dict(read_row(paths, "chapters", "WHERE chapter_num = 1"))
    ch3_before = dict(read_row(paths, "chapters", "WHERE chapter_num = 3"))
    assert (
        ch1_before["origin"],
        ch1_before["translation_status"],
        ch1_before["proofread_status"],
        ch1_before["needs_regen"],
    ) == ("seed", "seeded", "exempt", 0)

    regen_worker = PipelineWorker(paths, draft_responder=draft_responder("Новый"))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client:
        result = run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="1-2",
            client=client,
            auto=True,
        )

    assert result.chapters_translated == 1
    assert_only_chapter_roots(regen_worker, "2")
    assert dict(read_row(paths, "chapters", "WHERE chapter_num = 1")) == ch1_before
    assert dict(read_row(paths, "chapters", "WHERE chapter_num = 3")) == ch3_before
    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["needs_regen"] == 0
    assert "Новый" in ch2["final_prose"]
    marked = [
        record
        for record in log_records(paths)
        if record["stage"] == "regenerate" and record["outcome"] == "marked"
    ]
    assert (marked[-1]["marked_count"], marked[-1]["skipped_seed_count"]) == (1, 1)


def test_regenerate_seed_only_range_marks_nothing_and_calls_no_worker(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    seed_file = tmp_path / "seed1.txt"
    seed_file.write_text("Chapter 1\n\nПосевной текст.", encoding="utf-8")
    seed_worker = PipelineWorker(
        paths, memory_responder=lambda root: empty_memory(summary_l0="Посевной итог.")
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=seed_worker) as client:
        seed_chapters(paths.book_path, seed_file, cheap_model=CHEAP_MODEL, client=client)
    initial_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        run_translation(paths.book_path, client=client, chapters_range="2", auto=True)
    ch1_before = dict(read_row(paths, "chapters", "WHERE chapter_num = 1"))
    backups_before = backup_files(paths)

    regen_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client:
        result = run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="1",
            client=client,
            auto=True,
        )

    assert result.chapters_translated == 0
    assert regen_worker.models == []
    assert dict(read_row(paths, "chapters", "WHERE chapter_num = 1")) == ch1_before
    backups_after = backup_files(paths)
    assert len(backups_after) == len(backups_before) + 1
    assert set(backups_before).issubset(set(backups_after))
    marked = [
        record
        for record in log_records(paths)
        if record["stage"] == "regenerate" and record["outcome"] == "marked"
    ]
    assert (marked[-1]["marked_count"], marked[-1]["skipped_seed_count"]) == (0, 1)


def test_tx1_keeps_old_final_prose_readable_until_proofread_resume_swaps_it(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    initial_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        assert run_translation(paths.book_path, client=client, auto=True).chapters_translated == 2
    old_ch2 = dict(read_row(paths, "chapters", "WHERE chapter_num = 2"))
    assert old_ch2["proofread_status"] == "completed"
    assert "Перевод klmnopqrst" in paths.output_txt_path("ru").read_text(encoding="utf-8")

    regen_worker = PipelineWorker(
        paths,
        wrong_identity_kinds=("proofread",),
        draft_responder=draft_responder("Новый"),
    )
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="2",
            client=client,
            auto=True,
        )

    assert caught.value.stage == "proofread"
    assert regen_worker.proofread_models == [EDITOR_MODEL]
    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["needs_regen"] == 0
    assert ch2["proofread_status"] == "pending"
    assert ch2["translation_status"] == "translated"
    assert ch2["final_prose"] == old_ch2["final_prose"]
    assert ch2["draft_prose"] != old_ch2["draft_prose"]
    assert "Новый" in ch2["draft_prose"]

    exported = export.export_book(paths.book_path)
    assert exported.chapter_count == 2
    published_text = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert "Перевод klmnopqrst" in published_text
    assert "Новый" not in published_text

    resume_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=resume_worker) as client:
        resumed = run_translation(paths.book_path, client=client, auto=True)

    assert resumed.chapters_translated == 1
    assert resume_worker.draft_models == []
    assert resume_worker.proofread_models == [EDITOR_MODEL]
    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["needs_regen"] == 0
    assert ch2["proofread_status"] == "completed"
    assert ch2["final_prose"] == ch2["draft_prose"]
    assert "Новый" in ch2["final_prose"]
    updated_text = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert "Новый" in updated_text
    assert "Перевод klmnopqrst" not in updated_text
    assert read_row(paths, "book_meta")["chapters_since_backup"] == 2


def test_no_review_regenerate_commits_atomically_and_keeps_counter(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))

    def initial_memory(root):
        number = int(root.findtext("./chapter_number") or "0")
        if number == 2:
            return empty_memory(
                terms=[{"source": "OldTerm", "target": "Старый", "type": "item"}],
                chapter_entities=["OldTerm"],
                summary_l0="old summary",
            )
        return empty_memory(summary_l0="ch1 summary")

    initial_worker = PipelineWorker(paths, memory_responder=initial_memory)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        assert run_translation(paths.book_path, client=client, auto=True).chapters_translated == 2
    execute(paths, "UPDATE book_meta SET chapters_since_backup = 7 WHERE id = 1")
    old_ch2 = dict(read_row(paths, "chapters", "WHERE chapter_num = 2"))
    old_meta = dict(read_row(paths, "book_meta"))

    regen_worker = PipelineWorker(
        paths,
        draft_responder=draft_responder("Новый", heading="Новая глава 2"),
        memory_responder=lambda root: empty_memory(
            terms=[{"source": "NewTerm", "target": "Новый термин", "type": "item"}],
            chapter_entities=["NewTerm"],
            summary_l0="new summary",
        ),
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client:
        result = run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="2",
            no_review=True,
            client=client,
            auto=True,
        )

    assert result.chapters_translated == 1
    assert regen_worker.proofread_models == []
    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["draft_prose"] == ch2["final_prose"]
    assert ch2["final_prose"] != old_ch2["final_prose"]
    assert "Новый" in ch2["final_prose"]
    assert ch2["proofread_status"] == "pending"
    assert ch2["needs_regen"] == 0
    assert ch2["translated_heading"] == "Новая глава 2"
    assert ch2["summary_l0"] == "new summary"
    assert read_row(paths, "glossary", "WHERE source = ?", ("OldTerm",)) is None
    assert read_row(paths, "glossary", "WHERE source = ?", ("NewTerm",)) is not None
    meta = read_row(paths, "book_meta")
    assert meta["chapters_since_backup"] == 7
    assert meta["content_version"] == old_meta["content_version"] + 1
    assert meta["published_version"] == meta["content_version"]
    published_text = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert "Новая глава 2" in published_text
    assert "Новый" in published_text


def test_no_review_regenerate_rolls_back_draft_and_final_together_on_commit_failure(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    initial_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        run_translation(paths.book_path, client=client, auto=True)
    old_ch2 = dict(read_row(paths, "chapters", "WHERE chapter_num = 2"))
    execute(
        paths,
        "CREATE TRIGGER fail_regenerated_commit BEFORE UPDATE OF content_version ON book_meta "
        "WHEN NEW.content_version > OLD.content_version "
        "BEGIN SELECT RAISE(ABORT, 'simulated commit failure'); END",
    )
    regen_worker = PipelineWorker(
        paths,
        draft_responder=draft_responder("Новый", heading="Новая глава 2"),
    )
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=regen_worker) as client,
        pytest.raises(sqlite3.Error),
    ):
        run_translation(
            paths.book_path,
            regenerate=True,
            chapters_range="2",
            no_review=True,
            client=client,
            auto=True,
        )
    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["draft_prose"] == old_ch2["draft_prose"]
    assert ch2["final_prose"] == old_ch2["final_prose"]
    assert ch2["summary_l0"] == old_ch2["summary_l0"]
    assert ch2["translated_heading"] == old_ch2["translated_heading"]
    assert ch2["needs_regen"] == 1


def test_end_to_end_regenerate_prunes_orphans_preserves_later_chapters_and_logs_conflict(
    tmp_path, monkeypatch
):
    book = write_book(
        tmp_path,
        (
            ("Hero met Alice.",),
            ("Hero met SharedTerm and Ch2OnlyTerm.", "Ch2OnlyAlias appeared."),
            ("SharedTerm returned.",),
        ),
    )
    paths = store.WorkspacePaths.for_book(book)
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    seed_tsv = tmp_path / "seed-glossary.tsv"
    seed_tsv.write_text(
        "source\ttarget\ttype\tnotes\nSeedTerm\tСид\tcharacter\tseed term\n",
        encoding="utf-8",
    )
    seed_glossary(book, seed_tsv)

    def initial_memory(root):
        number = int(root.findtext("./chapter_number") or "0")
        if number == 1:
            return empty_memory(
                terms=[{"source": "Hero", "target": "Герой", "type": "character"}],
                chapter_entities=["Hero"],
                summary_l0="summary1",
            )
        if number == 2:
            return empty_memory(
                terms=[
                    {"source": "SharedTerm", "target": "Общий", "type": "character"},
                    {"source": "Ch2OnlyTerm", "target": "Только2", "type": "item"},
                ],
                aliases=[
                    {
                        "source_alias": "Ch2OnlyAlias",
                        "target_alias": "Алиас2",
                        "canonical_source": "SharedTerm",
                    }
                ],
                character_facts=[
                    {"character_source": "SharedTerm", "fact_text": "ch2 shared fact"}
                ],
                dialogue_records=[
                    {
                        "source_speaker_form": "SharedTerm",
                        "source_addressee_form": "Ch2OnlyTerm",
                        "speaker_canonical_source": "SharedTerm",
                        "addressee_canonical_source": "Ch2OnlyTerm",
                        "register": "ty",
                        "source_excerpt": "Hero met SharedTerm and Ch2OnlyTerm.",
                        "russian_excerpt": "Старый диалог 2.",
                    }
                ],
                chapter_entities=["SharedTerm", "Ch2OnlyTerm"],
                summary_l0="summary2",
            )
        return empty_memory(
            terms=[{"source": "SharedTerm", "target": "Общий", "type": "character"}],
            character_facts=[{"character_source": "SharedTerm", "fact_text": "ch3 fact"}],
            dialogue_records=[
                {
                    "source_speaker_form": "SharedTerm",
                    "source_addressee_form": "SharedTerm",
                    "speaker_canonical_source": "SharedTerm",
                    "addressee_canonical_source": "SharedTerm",
                    "register": "ty",
                    "source_excerpt": "SharedTerm returned.",
                    "russian_excerpt": "Диалог 3.",
                }
            ],
            chapter_entities=["SharedTerm"],
            summary_l0="summary3",
        )

    initial_worker = PipelineWorker(paths, memory_responder=initial_memory)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=initial_worker) as client:
        assert run_translation(book, client=client, auto=True).chapters_translated == 3

    ch3_before = dict(read_row(paths, "chapters", "WHERE chapter_num = 3"))
    ch3_facts_before = [
        tuple(row)
        for row in query_rows(
            paths,
            "SELECT * FROM character_facts WHERE chapter_num = 3 ORDER BY fact_id",
        )
    ]
    ch3_dialogue_before = [
        tuple(row)
        for row in query_rows(
            paths,
            "SELECT * FROM dialogue_records WHERE chapter_num = 3 ORDER BY record_id",
        )
    ]
    ch3_entities_before = [
        tuple(row)
        for row in query_rows(
            paths,
            "SELECT * FROM chapter_entities WHERE chapter_num = 3 ORDER BY entity_id",
        )
    ]
    counter_before = read_row(paths, "book_meta")["chapters_since_backup"]

    paths.overrides_path.write_text(
        "Hero\tГерой-правка\tcharacter\toverride note\n", encoding="utf-8"
    )
    paths.style_path.write_text("Новый стиль редакции.", encoding="utf-8")

    def regenerated_memory(root):
        return empty_memory(
            terms=[{"source": "SeedTerm", "target": "Неверный", "type": "character"}],
            summary_l0="summary2-regenerated",
        )

    regen_worker = PipelineWorker(
        paths,
        draft_responder=draft_responder("Новый"),
        memory_responder=regenerated_memory,
        proofread_responder=lambda root: revised_text(
            root,
            heading="Глава 2 (новая)",
            transform=lambda text: text.replace("Новый ", "Финал "),
        ),
    )
    install_worker(monkeypatch, regen_worker)
    assert main(["translate", str(book), "--regenerate", "--chapters", "2"]) == 0

    assert len(regen_worker.draft_roots) == 1
    draft_root = regen_worker.draft_roots[0]
    assert draft_root.findtext("./book/chapter_number") == "2"
    assert draft_root.findtext("./style") == "Новый стиль редакции."
    glossary_entries = {
        (entry.findtext("source"), entry.findtext("target"))
        for entry in draft_root.findall("./glossary/entry")
    }
    assert ("Hero", "Герой-правка") in glossary_entries
    history_numbers = {node.attrib["num"] for node in draft_root.findall("./history/chapter")}
    assert history_numbers == {"1"}
    prompt_xml = ElementTree.tostring(draft_root, encoding="unicode")
    assert "summary3" not in prompt_xml
    assert "ch3 fact" not in prompt_xml
    assert_only_chapter_roots(regen_worker, "2")

    ch2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert ch2["needs_regen"] == 0
    assert ch2["proofread_status"] == "completed"
    assert ch2["translated_heading"] == "Глава 2 (новая)"
    assert ch2["summary_l0"] == "summary2-regenerated"
    assert "Финал" in ch2["final_prose"]

    shared = read_row(paths, "glossary", "WHERE source = ?", ("SharedTerm",))
    assert shared is not None
    seed_row = read_row(paths, "glossary", "WHERE source = ?", ("SeedTerm",))
    assert seed_row is not None
    assert (seed_row["origin"], seed_row["target"]) == ("seed", "Сид")
    assert read_row(paths, "glossary", "WHERE source = ?", ("Ch2OnlyTerm",)) is None
    assert read_row(paths, "glossary_aliases", "WHERE source_alias = ?", ("Ch2OnlyAlias",)) is None
    conflict = read_row(
        paths,
        "glossary_conflicts",
        "WHERE chapter_num = 2 AND source_term = ?",
        ("SeedTerm",),
    )
    assert conflict is not None
    assert (conflict["expected_target"], conflict["observed_target"]) == ("Сид", "Неверный")
    assert conflict["status"] == "open"

    assert dict(read_row(paths, "chapters", "WHERE chapter_num = 3")) == ch3_before
    assert ch3_before["proofread_status"] == "completed"
    assert ch3_before["summary_l0"] == "summary3"
    assert [
        tuple(row)
        for row in query_rows(
            paths,
            "SELECT * FROM character_facts WHERE chapter_num = 3 ORDER BY fact_id",
        )
    ] == ch3_facts_before
    assert [
        tuple(row)
        for row in query_rows(
            paths,
            "SELECT * FROM dialogue_records WHERE chapter_num = 3 ORDER BY record_id",
        )
    ] == ch3_dialogue_before
    assert [
        tuple(row)
        for row in query_rows(
            paths,
            "SELECT * FROM chapter_entities WHERE chapter_num = 3 ORDER BY entity_id",
        )
    ] == ch3_entities_before
    assert read_row(paths, "book_meta")["chapters_since_backup"] == counter_before


def test_regenerate_respects_runner_lock(tmp_path):
    paths = make_paths(tmp_path, (("abcdefghij",), ("klmnopqrst",)))
    db_before = paths.db_path.read_bytes()
    with (
        lifecycle.RunnerLock(paths.lock_path, paths.status_path),
        pytest.raises(lifecycle.RunnerLockError),
    ):
        run_translation(paths.book_path, regenerate=True, chapters_range="2")
    assert paths.db_path.read_bytes() == db_before
    assert backup_files(paths) == []
