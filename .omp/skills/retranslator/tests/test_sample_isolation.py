import json
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from xml.etree import ElementTree

import pytest
from _proofread_harness import (
    DRAFT_MODEL,
    EDITOR_MODEL,
    PipelineWorker,
    execute,
    install_worker,
    log_records,
    make_paths,
    query_rows,
    read_row,
    write_book,
)

from retranslator import export, lifecycle, runner, sample, store
from retranslator.__main__ import main
from retranslator.omp_client import OmpClient, WorkerQuotaError


def _build_sample(paths, chapter_nums, worker):
    with (
        closing(store.open_writer(paths.db_path)) as conn,
        lifecycle.RunnerLock(paths.lock_path, paths.status_path),
    ):
        return sample.generate_sample_locked(
            paths,
            conn,
            chapter_nums=chapter_nums,
            run_sample_chapters_fn=lambda workspace_paths, selected: (
                runner.run_sample_chapters_in_db(
                    workspace_paths,
                    workspace_paths.sample_build_db,
                    selected,
                    worker_runner=worker,
                )
            ),
        )


class _SampleFakeClock:
    def __init__(self, start: datetime) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> datetime:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)


class _QuotaOnceClient:
    def __init__(self, inner, *, reset_at):
        self.inner = inner
        self.reset_at = reset_at
        self.failed = False
        self.on_retry = None

    def call_prose(self, *, model_selector, system_prompt_path, user_prompt, stage="draft"):
        if not self.failed:
            self.failed = True
            raise WorkerQuotaError("quota exceeded", reset_at=self.reset_at, stage=stage)
        return self.inner.call_prose(
            model_selector=model_selector,
            system_prompt_path=system_prompt_path,
            user_prompt=user_prompt,
            stage=stage,
        )

    def call_structured(
        self, *, model_selector, system_prompt_path, user_prompt, schema_model, stage="align"
    ):
        return self.inner.call_structured(
            model_selector=model_selector,
            system_prompt_path=system_prompt_path,
            user_prompt=user_prompt,
            schema_model=schema_model,
            stage=stage,
        )


def _write_selection_db(paths, chapters):
    with closing(store.open_writer(paths.db_path)) as conn:
        store.init_schema(conn)
        with store.write_transaction(conn):
            conn.execute("INSERT INTO book_meta (id, target_lang) VALUES (1, 'ru')")
            conn.executemany(
                "INSERT INTO chapters (chapter_num, original_heading, section_kind, origin, "
                "translation_status, final_prose) VALUES (?, ?, ?, ?, ?, ?)",
                chapters,
            )


def test_workspace_paths_expose_sample_paths(tmp_path):
    paths = store.WorkspacePaths.for_book(tmp_path / "novel.txt")
    sample_dir = paths.workspace_dir / "sample"
    assert paths.sample_dir == sample_dir
    assert paths.sample_build_db == sample_dir / "build.db"
    assert paths.sample_db == sample_dir / "sample.db"
    assert paths.sample_original_path == sample_dir / "original.txt"
    assert paths.sample_translation_path == sample_dir / "translation.txt"
    assert paths.sample_glossary_path == sample_dir / "glossary.tsv"


def test_select_sample_chapters_skips_non_story_seeded_and_translated_rows(tmp_path):
    book = tmp_path / "selection.txt"
    book.write_text("source", encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book)
    paths.ensure_workspace_dir()
    _write_selection_db(
        paths,
        [
            (1, "Пролог", "prologue", "generated", "pending", None),
            (2, "Synopsis", "logical_section", "generated", "pending", None),
            (3, "Глава 3", "chapter", "seed", "seeded", None),
            (4, "Глава 4", "chapter", "generated", "translated", '["x"]'),
            (5, "Глава 5", "chapter", "generated", "pending", None),
            (6, "Глава 6", "chapter", "generated", "pending", None),
            (7, "Глава 7", "chapter", "generated", "pending", None),
            (8, "Table of Contents", "logical_section", "generated", "pending", None),
            (9, "Глава 9", "chapter", "generated", "pending", None),
        ],
    )
    with closing(store.open_readonly(paths.db_path)) as conn:
        assert sample.select_sample_chapters(conn) == [1, 5, 6]
        assert sample.select_sample_chapters(conn, limit=2) == [1, 5]
        assert sample.select_sample_chapters(conn, chapter_nums=[7, 9]) == [7, 9]
        assert sample.select_sample_chapters(conn, chapter_nums=[9], limit=3) == [9]
        assert sample.select_sample_chapters(conn, chapter_nums=[2, 3, 4, 8]) == []

    empty_book = tmp_path / "empty-selection.txt"
    empty_book.write_text("source", encoding="utf-8")
    empty_paths = store.WorkspacePaths.for_book(empty_book)
    empty_paths.ensure_workspace_dir()
    _write_selection_db(
        empty_paths,
        [
            (1, "Глава 1", "chapter", "seed", "seeded", None),
            (2, "Synopsis", "logical_section", "generated", "pending", None),
            (3, "Глава 3", "chapter", "generated", "translated", '["x"]'),
        ],
    )
    with closing(store.open_readonly(empty_paths.db_path)) as conn:
        assert sample.select_sample_chapters(conn) == []


def test_disposable_sample_build_is_isolated_and_promotes_atomically(tmp_path):
    paths = make_paths(
        tmp_path,
        (
            ("Alice meets Bob",),
            ("second chapter text",),
            ("third chapter text",),
            ("fourth chapter text",),
        ),
    )
    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\nAlice\tАлиса\tcharacter\tmain\n",
        encoding="utf-8",
    )
    with closing(store.open_readonly(paths.db_path)) as conn:
        selected = sample.select_sample_chapters(conn, limit=3)
    assert selected == [1, 2, 3]
    worker = PipelineWorker(paths)

    presentation = _build_sample(paths, selected, worker)

    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1
    assert meta["sample_chapters_json"] == "[1, 2, 3]"
    assert meta["content_version"] == 0
    assert meta["published_version"] == 0
    assert paths.sample_db.is_file()
    assert not paths.sample_build_db.exists()
    assert not paths.output_txt_path("ru").exists()
    assert not paths.glossary_path.exists()
    assert worker.proofread_models
    assert presentation.sample_chapters == (1, 2, 3)

    chapters = query_rows(paths, "SELECT * FROM chapters ORDER BY chapter_num")
    assert len(chapters) == 4
    for chapter in chapters:
        assert chapter["translation_status"] == "pending"
        assert chapter["proofread_status"] == "pending"
        assert chapter["draft_prose"] is None
        assert chapter["draft_alignment"] is None
        assert chapter["final_prose"] is None
        assert chapter["final_alignment"] is None
        assert chapter["translated_heading"] is None
        assert chapter["summary_l0"] is None
    for table in (
        "glossary",
        "glossary_aliases",
        "character_facts",
        "dialogue_records",
        "chapter_entities",
        "glossary_conflicts",
        "review_queue",
        "section_calibration",
    ):
        rows = query_rows(paths, f"SELECT COUNT(*) AS count FROM {table}")
        assert rows[0]["count"] == 0, table

    original = paths.sample_original_path.read_bytes().decode("utf-8")
    translation = paths.sample_translation_path.read_bytes().decode("utf-8")
    glossary = paths.sample_glossary_path.read_bytes().decode("utf-8")
    assert "Alice meets Bob" in original
    assert "third chapter text" in original
    assert "fourth chapter text" not in original
    assert "Перевод Alice meets Bob" in translation
    assert "Перевод third chapter text" in translation
    assert "Перевод fourth chapter text" not in translation
    assert glossary.splitlines()[0] == "source\ttarget\ttype\tnotes"
    assert "Alice\tАлиса\tcharacter\tmain" in glossary
    assert presentation.original_path == paths.sample_original_path
    assert presentation.translation_path == paths.sample_translation_path
    assert presentation.glossary_path == paths.sample_glossary_path


def test_sample_clone_inherits_seeded_chapters_and_skips_them_for_selection(tmp_path):
    paths = make_paths(tmp_path, (("seeded source",), ("generated source",)))
    execute(
        paths,
        "UPDATE chapters SET origin = 'seed', translation_status = 'seeded', "
        "proofread_status = 'exempt', final_prose = ?, translated_heading = ? "
        "WHERE chapter_num = 1",
        (json.dumps(["Сид"], ensure_ascii=False), "Глава"),
    )
    with closing(store.open_readonly(paths.db_path)) as conn:
        selected = sample.select_sample_chapters(conn)
    assert selected == [2]
    worker = PipelineWorker(paths)

    presentation = _build_sample(paths, selected, worker)

    assert presentation.sample_chapters == (2,)
    assert len(worker.draft_models) == 1
    with closing(store.open_readonly(paths.sample_db)) as conn:
        inherited = conn.execute(
            "SELECT final_prose, translation_status FROM chapters WHERE chapter_num = 1"
        ).fetchone()
        generated = conn.execute(
            "SELECT draft_prose, final_prose FROM chapters WHERE chapter_num = 2"
        ).fetchone()
    assert inherited[0] == json.dumps(["Сид"], ensure_ascii=False)
    assert inherited[1] == "seeded"
    assert generated[0] is not None and generated[1] is not None
    production_chapter = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert production_chapter["draft_prose"] is None
    assert production_chapter["final_prose"] is None


def test_sample_build_uses_no_review_pipeline_when_configured(tmp_path):
    paths = make_paths(tmp_path, (("first no review",), ("second no review",)))
    execute(paths, "UPDATE book_meta SET no_review = 1 WHERE id = 1")
    worker = PipelineWorker(paths)

    presentation = _build_sample(paths, [1, 2], worker)

    assert presentation.sample_chapters == (1, 2)
    assert worker.draft_models
    assert worker.proofread_models == []
    with closing(store.open_readonly(paths.sample_db)) as conn:
        rows = conn.execute(
            "SELECT draft_prose, final_prose FROM chapters ORDER BY chapter_num"
        ).fetchall()
    assert all(row[0] is not None and row[1] is not None for row in rows)
    production = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert production["draft_prose"] is None
    assert production["final_prose"] is None


def test_presentation_and_q69_evaluation_prompt(tmp_path):
    paths = make_paths(tmp_path, (("Alice meets Bob",),))
    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\nAlice\tАлиса\tcharacter\tmain\n",
        encoding="utf-8",
    )
    worker = PipelineWorker(paths)

    presentation = _build_sample(paths, [1], worker)

    assert presentation.sample_chapters == (1,)
    assert presentation.original_path == paths.sample_original_path
    assert presentation.translation_path == paths.sample_translation_path
    assert presentation.glossary_path == paths.sample_glossary_path
    assert presentation.target_lang == "ru"
    assert "Перевод Alice meets Bob" in presentation.excerpt
    assert presentation.key_terms == (("Alice", "Алиса"),)
    assert "1" in presentation.usage_summary
    assert presentation.evaluation_prompt
    formatted = presentation.format_presentation()
    assert str(paths.sample_original_path) in formatted
    assert str(paths.sample_translation_path) in formatted
    assert str(paths.sample_glossary_path) in formatted
    assert presentation.excerpt in formatted
    assert "Alice" in formatted and "Алиса" in formatted
    assert presentation.usage_summary in formatted
    assert presentation.evaluation_prompt in formatted
    payload = presentation.to_dict()
    assert payload["sample_chapters"] == [1]
    assert payload["original_path"] == str(paths.sample_original_path)
    assert payload["translation_path"] == str(paths.sample_translation_path)
    assert payload["glossary_path"] == str(paths.sample_glossary_path)
    assert payload["key_terms"] == [["Alice", "Алиса"]]
    assert payload["target_lang"] == "ru"
    assert payload["excerpt"] == presentation.excerpt
    assert payload["usage_summary"] == presentation.usage_summary
    assert payload["evaluation_prompt"] == presentation.evaluation_prompt

    ru_prompt = sample.build_q69_evaluation_prompt("ru")
    for filename in (
        "original.txt",
        "translation.txt",
        "glossary.tsv",
        "glossary-overrides.tsv",
        "style.md",
    ):
        assert filename in ru_prompt
    lowered_ru = ru_prompt.lower()
    assert "глав" in lowered_ru
    assert "цитат" in lowered_ru or "цитируй" in lowered_ru
    assert "фактическ" in lowered_ru
    assert "стилистическ" in lowered_ru
    assert "не переписывай" in lowered_ru
    assert any(ord(char) > 127 for char in ru_prompt)

    en_prompt = sample.build_q69_evaluation_prompt("en")
    lowered_en = en_prompt.lower()
    for phrase in (
        "chapter by chapter",
        "quote",
        "factual",
        "stylistic",
        "glossary-overrides.tsv",
        "style.md",
        "not rewrite",
    ):
        assert phrase in lowered_en


def test_edits_leave_bundle_until_rejection_regenerates_same_chapters_with_new_files(tmp_path):
    paths = make_paths(tmp_path, (("Alice meets Bob",), ("second chapter text",)))
    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\nAlice\tАлиса\tcharacter\tmain\n",
        encoding="utf-8",
    )
    paths.style_path.write_text("Old style marker", encoding="utf-8")
    worker = PipelineWorker(paths)

    first = _build_sample(paths, [1, 2], worker)

    assert first.sample_chapters == (1, 2)
    assert worker.draft_roots
    first_prompt = ElementTree.tostring(worker.draft_roots[0], encoding="unicode")
    assert "Old style marker" in first_prompt
    glossary_before = paths.sample_glossary_path.read_bytes().decode("utf-8")
    assert "Alice\tАлиса\tcharacter\tmain" in glossary_before
    bundle_before = {
        path: path.read_bytes()
        for path in (
            paths.sample_original_path,
            paths.sample_translation_path,
            paths.sample_glossary_path,
        )
    }
    saved_chapters = read_row(paths, "book_meta")["sample_chapters_json"]

    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\nAlice\tАлиса-новая\tcharacter\tnew\n",
        encoding="utf-8",
    )
    paths.style_path.write_text("New style marker", encoding="utf-8")
    for path, content in bundle_before.items():
        assert path.read_bytes() == content

    replacement_worker = PipelineWorker(paths)
    replacement = sample.reject_sample(paths.book_path, worker_runner=replacement_worker)

    assert replacement.sample_chapters == (1, 2)
    assert replacement.sample_chapters == first.sample_chapters
    assert read_row(paths, "book_meta")["sample_chapters_json"] == saved_chapters
    assert replacement_worker.draft_roots
    replacement_prompt = ElementTree.tostring(
        replacement_worker.draft_roots[0], encoding="unicode"
    )
    assert "New style marker" in replacement_prompt
    assert "Алиса-новая" in replacement_prompt
    updated_glossary = paths.sample_glossary_path.read_text(encoding="utf-8")
    assert "Алиса-новая" in updated_glossary
    assert "Alice\tАлиса\tcharacter\tmain" not in updated_glossary
    assert not paths.sample_build_db.exists()
    production = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert production["final_prose"] is None


def test_crash_before_promotion_keeps_book_intact_and_cleans_stale_build(tmp_path):
    paths = make_paths(tmp_path, (("first chapter",), ("second chapter",), ("third chapter",)))

    def fail_after_partial_build(workspace_paths, selected):
        runner.run_sample_chapters_in_db(
            workspace_paths,
            workspace_paths.sample_build_db,
            selected[:1],
            worker_runner=PipelineWorker(paths),
        )
        raise RuntimeError("simulated sample crash")

    with (
        closing(store.open_writer(paths.db_path)) as conn,
        pytest.raises(RuntimeError, match="simulated sample crash"),
    ):
        sample.generate_sample_locked(
            paths,
            conn,
            chapter_nums=[1, 2],
            run_sample_chapters_fn=fail_after_partial_build,
        )
    assert paths.sample_build_db.is_file()
    assert not paths.sample_db.exists()
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "none"
    assert meta["sample_export_complete"] == 0
    for chapter_num in (1, 2, 3):
        chapter = read_row(paths, "chapters", f"WHERE chapter_num = {chapter_num}")
        assert chapter["draft_prose"] is None
        assert chapter["final_prose"] is None

    retry_worker = PipelineWorker(paths)
    presentation = _build_sample(paths, [1, 2], retry_worker)

    assert presentation.sample_chapters == (1, 2)
    assert not paths.sample_build_db.exists()
    assert paths.sample_db.is_file()
    assert len(retry_worker.draft_models) == 2
    for chapter_num in (1, 2, 3):
        chapter = read_row(paths, "chapters", f"WHERE chapter_num = {chapter_num}")
        assert chapter["draft_prose"] is None
        assert chapter["final_prose"] is None


class CrashOnSecondDraftWorker(PipelineWorker):
    def __init__(self, paths):
        super().__init__(paths)
        self.draft_calls = 0

    def _output_for(self, kind, root, provider, model_name):
        if kind == "draft":
            self.draft_calls += 1
            if self.draft_calls >= 2:
                raise RuntimeError("simulated rejection crash")
        return super()._output_for(kind, root, provider, model_name)


def test_crash_during_rejection_preserves_prior_sample_db_and_bundle(tmp_path):
    paths = make_paths(tmp_path, (("first chapter",), ("second chapter",)))
    worker = PipelineWorker(paths)
    first = _build_sample(paths, [1, 2], worker)
    assert first.sample_chapters == (1, 2)
    sample_db_before = paths.sample_db.read_bytes()
    bundle_before = {
        path: path.read_bytes()
        for path in (
            paths.sample_original_path,
            paths.sample_translation_path,
            paths.sample_glossary_path,
        )
    }
    chapters_before = read_row(paths, "book_meta")["sample_chapters_json"]

    with pytest.raises(RuntimeError, match="simulated rejection crash"):
        sample.reject_sample(
            paths.book_path,
            worker_runner=CrashOnSecondDraftWorker(paths),
        )

    assert paths.sample_build_db.is_file()
    assert paths.sample_db.read_bytes() == sample_db_before
    for path, content in bundle_before.items():
        assert path.read_bytes() == content
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1
    assert meta["sample_chapters_json"] == chapters_before

    retry_worker = PipelineWorker(paths)
    replacement = sample.reject_sample(paths.book_path, worker_runner=retry_worker)

    assert replacement.sample_chapters == (1, 2)
    assert not paths.sample_build_db.exists()
    assert read_row(paths, "book_meta")["sample_chapters_json"] == chapters_before
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is None


def test_crash_during_export_rebuilds_bundle_from_sample_db(tmp_path):
    paths = make_paths(tmp_path, (("export chapter",),))
    worker = PipelineWorker(paths)
    presentation = _build_sample(paths, [1], worker)
    original_before = paths.sample_original_path.read_bytes()
    translation_before = paths.sample_translation_path.read_bytes()
    glossary_before = paths.sample_glossary_path.read_bytes()

    execute(paths, "UPDATE book_meta SET sample_export_complete = 0 WHERE id = 1")
    paths.sample_original_path.unlink()
    paths.sample_translation_path.unlink()
    paths.sample_build_db.write_bytes(b"stale build")
    assert not lifecycle.is_lock_held(paths.lock_path)

    shown = sample.show_sample(paths.book_path)

    assert shown.rebuilt_export is True
    assert shown.sample_chapters == (1,)
    assert not paths.sample_build_db.exists()
    assert paths.sample_original_path.read_bytes() == original_before
    assert paths.sample_translation_path.read_bytes() == translation_before
    assert paths.sample_glossary_path.read_bytes() == glossary_before
    assert shown.usage_summary == presentation.usage_summary
    assert shown.key_terms == presentation.key_terms
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1

    execute(paths, "UPDATE book_meta SET sample_export_complete = 1 WHERE id = 1")
    paths.sample_glossary_path.unlink()
    with closing(store.open_writer(paths.db_path)) as conn:
        rebuilt = sample.ensure_sample_export(paths, conn)
    assert rebuilt.rebuilt_export is True
    assert paths.sample_glossary_path.read_bytes() == glossary_before
    assert read_row(paths, "book_meta")["sample_export_complete"] == 1

    with closing(store.open_writer(paths.db_path)) as conn:
        complete = sample.ensure_sample_export(paths, conn)
    assert complete.rebuilt_export is False


def test_approval_commits_approved_deletes_sample_dbs_and_leaves_chapters_untouched(tmp_path):
    paths = make_paths(tmp_path, (("approval chapter",),))
    worker = PipelineWorker(paths)
    _build_sample(paths, [1], worker)
    paths.sample_build_db.write_bytes(b"stale build")
    chapters_before = [
        tuple(row)
        for row in query_rows(paths, "SELECT * FROM chapters ORDER BY chapter_num")
    ]

    result = sample.approve_sample(paths.book_path)

    assert result.book_path == paths.book_path
    assert result.sample_status == "approved"
    assert paths.sample_db in result.deleted_files
    assert paths.sample_build_db in result.deleted_files
    assert not paths.sample_db.exists()
    assert not paths.sample_build_db.exists()
    summary = result.format_summary()
    assert str(paths.book_path) in summary
    assert "approved" in summary
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["sample_export_complete"] == 0
    chapters_after = [
        tuple(row)
        for row in query_rows(paths, "SELECT * FROM chapters ORDER BY chapter_num")
    ]
    assert chapters_after == chapters_before
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert chapter["translation_status"] == "pending"
    assert chapter["draft_prose"] is None
    assert chapter["final_prose"] is None
    with pytest.raises(ValueError):
        sample.show_sample(paths.book_path)


def test_reject_without_saved_sample_chapters_raises_value_error(tmp_path):
    paths = make_paths(tmp_path, (("no sample chapter",),))
    with pytest.raises(ValueError, match="sample chapters"):
        sample.reject_sample(paths.book_path, worker_runner=PipelineWorker(paths))
    assert read_row(paths, "book_meta")["sample_status"] == "none"


def test_sample_default_models_are_used_for_worker_calls(tmp_path):
    paths = make_paths(
        tmp_path,
        (("model chapter",),),
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
    )
    worker = PipelineWorker(paths)
    _build_sample(paths, [1], worker)
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.proofread_models == [EDITOR_MODEL]
    production = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert production["draft_prose"] is None
    assert Path(paths.sample_db).is_file()


def test_reject_after_approval_is_refused_and_preserves_approved_status(tmp_path):
    paths = make_paths(tmp_path, (("approval refusal paragraph",),))
    worker = PipelineWorker(paths)
    _build_sample(paths, [1], worker)
    sample.approve_sample(paths.book_path)

    with pytest.raises(ValueError, match="already approved"):
        sample.reject_sample(paths.book_path, worker_runner=worker)

    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert not paths.sample_db.exists()


def test_approve_deletes_sample_dbs_while_holding_runner_lock(tmp_path, monkeypatch):
    paths = make_paths(tmp_path, (("lock check chapter",),))
    worker = PipelineWorker(paths)
    _build_sample(paths, [1], worker)
    lock_held_during_cleanup: list[bool] = []
    real_cleanup = sample.cleanup_sample_dbs

    def spy_cleanup(target_paths):
        lock_held_during_cleanup.append(sample.lifecycle.is_lock_held(target_paths.lock_path))
        return real_cleanup(target_paths)

    monkeypatch.setattr(sample, "cleanup_sample_dbs", spy_cleanup)
    sample.approve_sample(paths.book_path)
    assert lock_held_during_cleanup == [True]


def test_rejection_crash_between_replace_and_meta_commit_forces_bundle_rebuild(
    tmp_path, monkeypatch
):
    paths = make_paths(tmp_path, (("crash replace paragraph",),))
    worker_v1 = PipelineWorker(paths)
    _build_sample(paths, [1], worker_v1)
    old_translation = paths.sample_translation_path.read_text(encoding="utf-8")

    # Simulate a process crash immediately after os.replace during rejection.
    paths.style_path.write_text("Use crisp prose.\n", encoding="utf-8")
    real_replace = sample.os.replace
    replaced = False

    def crash_right_after_replace(src, dst):
        nonlocal replaced
        real_replace(src, dst)
        if Path(dst) == paths.sample_db:
            replaced = True
            raise RuntimeError("simulated crash immediately after sample.db promotion")

    monkeypatch.setattr(sample.os, "replace", crash_right_after_replace)
    with pytest.raises(RuntimeError, match="simulated crash immediately after"):
        sample.reject_sample(paths.book_path, worker_runner=PipelineWorker(paths))
    assert replaced is True

    monkeypatch.setattr(sample.os, "replace", real_replace)
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 0
    assert paths.sample_translation_path.read_text(encoding="utf-8") == old_translation

    recovered = sample.show_sample(paths.book_path)
    assert recovered.rebuilt_export is True
    assert read_row(paths, "book_meta")["sample_export_complete"] == 1


def test_run_translation_generates_sample_for_fresh_book_and_translates_nothing(
    tmp_path, monkeypatch
):
    paths = make_paths(
        tmp_path,
        (("first sample paragraph",), ("second sample paragraph",)),
    )
    worker = PipelineWorker(paths)
    install_worker(monkeypatch, worker)

    result = runner.run_translation(paths.book_path)

    assert result.awaiting_sample_approval is True
    assert result.chapters_translated == 0
    assert result.sample_presentation is not None
    presentation = result.sample_presentation
    assert presentation.sample_chapters == (1, 2)
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1
    assert meta["sample_chapters_json"] == "[1, 2]"
    assert meta["run_state"] == "idle"
    assert meta["content_version"] == 0
    assert meta["published_version"] == 0
    assert paths.sample_db.is_file()
    assert not paths.sample_build_db.exists()
    for bundle_path in (
        paths.sample_original_path,
        paths.sample_translation_path,
        paths.sample_glossary_path,
    ):
        assert bundle_path.is_file()
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["translation_status"] == "pending"
        assert chapter["proofread_status"] == "pending"
        assert chapter["draft_prose"] is None
        assert chapter["final_prose"] is None
        assert chapter["summary_l0"] is None
    for table in (
        "glossary",
        "character_facts",
        "dialogue_records",
        "chapter_entities",
        "section_calibration",
        "review_queue",
    ):
        assert query_rows(paths, f"SELECT COUNT(*) AS count FROM {table}")[0]["count"] == 0
    assert worker.draft_models == [DRAFT_MODEL, DRAFT_MODEL]
    assert worker.proofread_models == [EDITOR_MODEL, EDITOR_MODEL]
    summary = result.format_summary()
    assert "0 production chapters" in summary
    assert "Sample approval" in summary
    for bundle_path in (
        paths.sample_original_path,
        paths.sample_translation_path,
        paths.sample_glossary_path,
    ):
        assert str(bundle_path) in summary
    assert "Evaluation prompt:" in summary
    assert "glossary-overrides.tsv" in summary
    assert "style.md" in summary


def test_cli_translate_pending_sample_rerun_rebuilds_incomplete_export_without_worker(
    tmp_path, monkeypatch, capsys
):
    book = write_book(tmp_path, (("first cli sample",), ("second cli sample",)))
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, PipelineWorker(paths))

    assert main(["translate", str(book), "--translation-model", DRAFT_MODEL]) == 0
    first_out = capsys.readouterr().out
    assert "awaiting Sample approval" in first_out
    assert str(paths.sample_original_path) in first_out
    assert "glossary-overrides.tsv" in first_out
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is None

    translation_before = paths.sample_translation_path.read_bytes()
    execute(paths, "UPDATE book_meta SET sample_export_complete = 0 WHERE id = 1")
    paths.sample_translation_path.unlink()
    idle_worker = PipelineWorker(paths)
    install_worker(monkeypatch, idle_worker)
    assert main(["translate", str(book)]) == 0
    second_out = capsys.readouterr().out
    assert idle_worker.models == []
    assert read_row(paths, "book_meta")["sample_export_complete"] == 1
    assert paths.sample_translation_path.read_bytes() == translation_before
    assert "rebuilt from sample/sample.db" in second_out
    assert read_row(paths, "book_meta")["sample_status"] == "pending"
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is None

    glossary_before = paths.sample_glossary_path.read_bytes()
    paths.sample_glossary_path.unlink()
    third_worker = PipelineWorker(paths)
    install_worker(monkeypatch, third_worker)
    assert main(["translate", str(book)]) == 0
    third_out = capsys.readouterr().out
    assert third_worker.models == []
    assert paths.sample_glossary_path.read_bytes() == glossary_before
    assert "rebuilt from sample/sample.db" in third_out
    assert read_row(paths, "book_meta")["sample_export_complete"] == 1


def test_zero_untranslated_story_chapters_skips_sampling(tmp_path, monkeypatch):
    paths = make_paths(tmp_path, (("seeded source",), ("also seeded",)))
    execute(
        paths,
        "UPDATE chapters SET origin = 'seed', translation_status = 'seeded', "
        "proofread_status = 'exempt', draft_prose = ?, final_prose = ?, "
        "translated_heading = 'Глава'",
        (json.dumps(["Сид"], ensure_ascii=False), json.dumps(["Сид"], ensure_ascii=False)),
    )
    worker = PipelineWorker(paths)
    install_worker(monkeypatch, worker)

    result = runner.run_translation(paths.book_path)

    assert result.awaiting_sample_approval is False
    assert result.sample_presentation is None
    assert result.chapters_translated == 0
    assert read_row(paths, "book_meta")["sample_status"] == "none"
    assert not paths.sample_db.exists()
    assert not paths.sample_build_db.exists()
    assert not paths.sample_original_path.exists()
    assert worker.models == []


def test_already_translated_book_skips_sampling(tmp_path, monkeypatch):
    paths = make_paths(tmp_path, (("translated source",),))
    prose = json.dumps(["Финал"], ensure_ascii=False)
    execute(
        paths,
        "UPDATE chapters SET translation_status = 'translated', proofread_status = 'completed', "
        "draft_prose = ?, final_prose = ?, translated_heading = 'Глава'",
        (prose, prose),
    )
    worker = PipelineWorker(paths)
    install_worker(monkeypatch, worker)

    result = runner.run_translation(paths.book_path, no_review=False)

    assert result.awaiting_sample_approval is False
    assert result.sample_presentation is None
    assert read_row(paths, "book_meta")["sample_status"] == "none"
    assert not paths.sample_db.exists()
    assert not paths.sample_original_path.exists()
    assert worker.models == []


def test_full_sample_approval_lifecycle_via_cli_never_reprompts(tmp_path, monkeypatch, capsys):
    book = write_book(
        tmp_path,
        tuple((f"Alice chapter {number} source",) for number in range(1, 6)),
    )
    paths = store.WorkspacePaths.for_book(book)
    sample_worker = PipelineWorker(paths)
    install_worker(monkeypatch, sample_worker)

    assert main(["translate", str(book), "--translation-model", DRAFT_MODEL]) == 0
    initial_out = capsys.readouterr().out
    assert "awaiting Sample approval" in initial_out
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1
    assert meta["sample_chapters_json"] == "[1, 2, 3]"
    assert meta["content_version"] == 0
    assert len(sample_worker.draft_models) == 3
    assert read_row(paths, "chapters", "WHERE chapter_num = 4")["draft_prose"] is None

    bundle_before = {
        bundle_path: bundle_path.read_bytes()
        for bundle_path in (
            paths.sample_original_path,
            paths.sample_translation_path,
            paths.sample_glossary_path,
        )
    }
    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\nAlice\tАлиса\tcharacter\tmain\n",
        encoding="utf-8",
    )
    paths.style_path.write_text("Style marker one", encoding="utf-8")
    for bundle_path, content in bundle_before.items():
        assert bundle_path.read_bytes() == content
    assert main(["sample", "show", str(book)]) == 0
    show_out = capsys.readouterr().out
    assert str(paths.sample_original_path) in show_out
    assert "Evaluation prompt:" in show_out

    reject_worker = PipelineWorker(paths)
    install_worker(monkeypatch, reject_worker)
    assert main(["sample", "reject", str(book)]) == 0
    capsys.readouterr()
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "pending"
    assert meta["sample_export_complete"] == 1
    assert meta["sample_chapters_json"] == "[1, 2, 3]"
    assert len(reject_worker.draft_models) == 3
    assert "Style marker one" in ElementTree.tostring(
        reject_worker.draft_roots[0], encoding="unicode"
    )
    assert "Алиса" in ElementTree.tostring(reject_worker.draft_roots[0], encoding="unicode")
    assert "Alice\tАлиса" in paths.sample_glossary_path.read_text(encoding="utf-8")
    assert not paths.sample_build_db.exists()
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is None

    assert main(["sample", "approve", str(book)]) == 0
    approve_out = capsys.readouterr().out
    assert "approved" in approve_out
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["sample_export_complete"] == 0
    assert not paths.sample_db.exists()
    assert not paths.sample_build_db.exists()

    production_worker = PipelineWorker(paths)
    install_worker(monkeypatch, production_worker)
    assert main(["translate", str(book), "--chapters", "1-3"]) == 0
    production_out = capsys.readouterr().out
    assert "awaiting Sample approval" not in production_out
    assert len(production_worker.draft_models) == 3
    assert "Style marker one" in ElementTree.tostring(
        production_worker.draft_roots[0], encoding="unicode"
    )
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["content_version"] == 3
    for chapter_num in (1, 2, 3):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["translation_status"] == "translated"
        assert chapter["final_prose"] is not None
    assert read_row(paths, "chapters", "WHERE chapter_num = 4")["final_prose"] is None

    paths.overrides_path.write_text(
        "source\ttarget\ttype\tnotes\nAlice\tАлиса-новая\tcharacter\tnew\n",
        encoding="utf-8",
    )
    paths.style_path.write_text("Style marker two", encoding="utf-8")
    later_worker = PipelineWorker(paths)
    install_worker(monkeypatch, later_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--chapters",
                "4-5",
                "--editor-model",
                EDITOR_MODEL,
            ]
        )
        == 0
    )
    later_out = capsys.readouterr().out
    assert "awaiting Sample approval" not in later_out
    assert len(later_worker.draft_models) == 2
    later_prompt = ElementTree.tostring(later_worker.draft_roots[0], encoding="unicode")
    assert "Style marker two" in later_prompt
    assert "Алиса-новая" in later_prompt
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["editor_model"] == EDITOR_MODEL
    assert meta["content_version"] == 5
    for chapter_num in (4, 5):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["final_prose"] is not None


def test_run_translation_auto_bypasses_sample_from_none(tmp_path, monkeypatch):
    paths = make_paths(tmp_path, (("one auto",), ("two auto",)))
    worker = PipelineWorker(paths)
    install_worker(monkeypatch, worker)

    result = runner.run_translation(paths.book_path, auto=True, no_review=True)

    assert result.awaiting_sample_approval is False
    assert result.sample_presentation is None
    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["sample_export_complete"] == 0
    assert meta["auto_approve"] == 1
    assert not paths.sample_db.exists()
    assert not paths.sample_build_db.exists()
    assert meta["content_version"] == 2
    assert len(worker.draft_models) == 2
    records = log_records(paths)
    assert [record["outcome"] for record in records if record["stage"] == "sample"] == [
        "auto_bypass"
    ]
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is not None


def test_cli_translate_auto_bypasses_pending_sample_and_deletes_dbs(
    tmp_path, monkeypatch, capsys
):
    paths = make_paths(tmp_path, (("one pending auto",), ("two pending auto",)))
    install_worker(monkeypatch, PipelineWorker(paths))
    first = runner.run_translation(paths.book_path)
    assert first.awaiting_sample_approval is True
    assert paths.sample_db.is_file()
    paths.sample_build_db.write_bytes(b"stale")
    records_before = len(log_records(paths))

    production_worker = PipelineWorker(paths)
    install_worker(monkeypatch, production_worker)
    assert main(["translate", str(paths.book_path), "--auto", "--no-review"]) == 0
    capsys.readouterr()

    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["auto_approve"] == 1
    assert meta["sample_export_complete"] == 0
    assert not paths.sample_db.exists()
    assert not paths.sample_build_db.exists()
    assert meta["content_version"] == 2
    assert len(production_worker.draft_models) == 2
    new_records = log_records(paths)[records_before:]
    assert not any(
        record["stage"] == "sample" and record["outcome"] != "auto_bypass"
        for record in new_records
    )
    assert any(
        record["stage"] == "sample" and record["outcome"] == "auto_bypass"
        for record in new_records
    )


def test_status_reports_sample_state_chapters_export_and_bundle_paths(tmp_path, capsys):
    paths = make_paths(
        tmp_path,
        (("status one",), ("status two",), ("status three",), ("status four",)),
    )
    _build_sample(paths, [1, 2, 3], PipelineWorker(paths))

    status = export.get_status(paths.book_path)

    assert status.sample_status == "pending"
    assert status.sample_chapters == (1, 2, 3)
    assert status.sample_export_complete is True
    expected_paths = (
        paths.sample_original_path,
        paths.sample_translation_path,
        paths.sample_glossary_path,
    )
    assert status.sample_bundle_paths == expected_paths
    data = status.to_dict()
    assert data["sample_status"] == "pending"
    assert data["sample_chapters"] == [1, 2, 3]
    assert data["sample_export_complete"] is True
    assert data["sample_bundle_paths"] == [str(path) for path in expected_paths]
    assert json.loads(json.dumps(data)) == data
    formatted = status.format_status()
    assert "Sample status: pending" in formatted
    assert "Sample chapters: 1, 2, 3" in formatted
    assert "Sample export complete: yes" in formatted
    for bundle_path in expected_paths:
        assert str(bundle_path) in formatted

    assert main(["status", str(paths.book_path), "--json"]) == 0
    cli_data = json.loads(capsys.readouterr().out)
    assert cli_data["sample_status"] == "pending"
    assert cli_data["sample_chapters"] == [1, 2, 3]
    assert cli_data["sample_export_complete"] is True
    assert cli_data["sample_bundle_paths"] == [str(path) for path in expected_paths]
    assert main(["status", str(paths.book_path)]) == 0
    assert "Sample status: pending" in capsys.readouterr().out

    sample.approve_sample(paths.book_path)
    approved = export.get_status(paths.book_path)
    assert approved.sample_status == "approved"
    assert approved.sample_export_complete is False
    assert approved.sample_bundle_paths is None


def test_run_translation_crash_mid_sample_build_leaves_book_clean_and_resumes(
    tmp_path, monkeypatch
):
    paths = make_paths(tmp_path, (("crash one",), ("crash two",)))
    install_worker(monkeypatch, PipelineWorker(paths))
    real_run_sample = runner.run_sample_chapters_in_db

    def crash_after_partial_build(workspace_paths, sample_db_path, chapter_nums, **kwargs):
        real_run_sample(workspace_paths, sample_db_path, chapter_nums[:1], **kwargs)
        raise RuntimeError("sample mid-build crash")

    monkeypatch.setattr(runner, "run_sample_chapters_in_db", crash_after_partial_build)
    with pytest.raises(RuntimeError, match="sample mid-build crash"):
        runner.run_translation(paths.book_path)

    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "idle"
    assert meta["sample_status"] == "none"
    assert meta["sample_export_complete"] == 0
    assert not paths.sample_db.exists()
    assert paths.sample_build_db.is_file()
    assert not paths.sample_original_path.exists()
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["draft_prose"] is None
        assert chapter["final_prose"] is None

    monkeypatch.setattr(runner, "run_sample_chapters_in_db", real_run_sample)
    retry_worker = PipelineWorker(paths)
    install_worker(monkeypatch, retry_worker)
    result = runner.run_translation(paths.book_path)

    assert result.awaiting_sample_approval is True
    assert result.sample_presentation is not None
    assert result.sample_presentation.sample_chapters == (1, 2)
    assert not paths.sample_build_db.exists()
    assert paths.sample_db.is_file()
    assert len(retry_worker.draft_models) == 2
    assert read_row(paths, "book_meta")["sample_status"] == "pending"


def test_cli_translate_auto_prepares_ambiguous_fresh_book_and_translates(
    tmp_path, monkeypatch, capsys
):
    book = write_book(tmp_path, (("A story begins.", "(注：可能是故事旁白。)"),))
    paths = store.WorkspacePaths.for_book(book)
    worker = PipelineWorker(paths)
    install_worker(monkeypatch, worker)

    assert (
        main(
            [
                "translate",
                str(book),
                "--translation-model",
                DRAFT_MODEL,
                "--auto",
                "--no-review",
            ]
        )
        == 0
    )
    capsys.readouterr()

    meta = read_row(paths, "book_meta")
    assert meta["sample_status"] == "approved"
    assert meta["auto_approve"] == 1
    assert meta["content_version"] == 1
    assert meta["run_state"] == "idle"
    assert not paths.sample_db.exists()
    assert not paths.sample_build_db.exists()
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 1")
    assert chapter["translation_status"] == "translated"
    assert chapter["final_prose"] is not None
    assert "Перевод A story begins." in (chapter["final_prose"] or "")


def test_pause_request_during_sample_build_stages_clean_paused_summary(
    tmp_path, monkeypatch
):
    paths = make_paths(tmp_path, (("first pause sample",), ("second pause sample",)))
    pause_written = []

    def proofread_responder(root):
        if not pause_written:
            lifecycle.write_pause_request(paths.pause_request_path)
            pause_written.append(True)

    worker = PipelineWorker(paths, proofread_responder=proofread_responder)
    install_worker(monkeypatch, worker)

    result = runner.run_translation(paths.book_path)

    meta = read_row(paths, "book_meta")
    assert result.run_state == "paused"
    assert result.awaiting_sample_approval is False
    assert result.sample_presentation is None
    assert result.chapters_translated == 0
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None
    assert meta["sample_status"] == "none"
    assert meta["sample_export_complete"] == 0
    assert meta["content_version"] == 0
    assert not paths.pause_request_path.exists()
    assert not paths.sample_build_db.exists()
    assert not paths.sample_db.exists()
    assert len(worker.draft_models) == 1
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["draft_prose"] is None
        assert chapter["final_prose"] is None


def test_sample_generation_waits_for_quota_then_resumes(tmp_path):
    paths = make_paths(tmp_path, (("first quota sample",), ("second quota sample",)))
    clock = _SampleFakeClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    reset_at = clock.now + timedelta(seconds=12)
    worker = PipelineWorker(paths)
    observed_states: list[tuple[object, object]] = []

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        meta = read_row(paths, "book_meta")
        observed_states.append((meta["run_state"], meta["quota_reset_at"]))

    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as inner:
        quota_client = _QuotaOnceClient(inner, reset_at=reset_at)
        result = runner.run_translation(
            paths.book_path,
            client=quota_client,
            no_review=True,
            now_fn=clock,
            sleep_fn=sleep,
            pause_poll_interval=5,
        )

    meta = read_row(paths, "book_meta")
    assert result.run_state == "idle"
    assert result.awaiting_sample_approval is True
    assert result.sample_presentation is not None
    assert result.sample_presentation.sample_chapters == (1, 2)
    assert meta["sample_status"] == "pending"
    assert meta["run_state"] == "idle"
    assert meta["quota_reset_at"] is None
    assert clock.sleeps == pytest.approx([5, 5, 2])
    assert observed_states
    assert all(
        state == ("waiting_quota", reset_at.isoformat()) for state in observed_states
    )
    assert worker.draft_models == [DRAFT_MODEL, DRAFT_MODEL]
    assert paths.sample_db.is_file()
    assert not paths.sample_build_db.exists()


@pytest.mark.parametrize("offset", [None, -1])
def test_sample_generation_pauses_on_quota_without_future_reset(tmp_path, offset):
    paths = make_paths(tmp_path, (("first quota pause",), ("second quota pause",)))
    clock = _SampleFakeClock(datetime(2026, 12, 17, 12, 0, tzinfo=UTC))
    reset_at = None if offset is None else clock.now + timedelta(seconds=offset)
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as inner:
        quota_client = _QuotaOnceClient(inner, reset_at=reset_at)
        result = runner.run_translation(
            paths.book_path,
            client=quota_client,
            no_review=True,
            now_fn=clock,
            sleep_fn=clock.sleep,
        )

    meta = read_row(paths, "book_meta")
    assert result.run_state == "paused"
    assert result.awaiting_sample_approval is False
    assert result.sample_presentation is None
    assert meta["run_state"] == "paused"
    assert meta["quota_reset_at"] is None
    assert meta["sample_status"] == "none"
    assert meta["sample_export_complete"] == 0
    assert clock.sleeps == []
    assert worker.draft_models == []
    assert not paths.pause_request_path.exists()
    assert not paths.sample_build_db.exists()
    assert not paths.sample_db.exists()
    for chapter_num in (1, 2):
        chapter = read_row(paths, "chapters", "WHERE chapter_num = ?", (chapter_num,))
        assert chapter["draft_prose"] is None
        assert chapter["final_prose"] is None
