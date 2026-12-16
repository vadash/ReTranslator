import json
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

import pytest

from retranslator import export, store
from retranslator.__main__ import main
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book

MODEL = "opencode-go/deepseek-v4.1-flash:high"


def make_book(tmp_path, count=1, paragraphs=("abcdefghij",)):
    book = tmp_path / "novel.txt"
    book.write_text("\n\n".join(
        f"Chapter {number}\n\n" + "\n\n".join(paragraphs)
        for number in range(1, count + 1)
    ), encoding="utf-8")
    prepare_book(book, manual_encoding="utf-8", translation_model=MODEL)
    return store.WorkspacePaths.for_book(book)


def read_row(paths, table, where="", params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(f"SELECT * FROM {table} {where}", params).fetchone()


def execute(paths, sql, params=()):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(sql, params)


def stream(text, *, data=None, wrong_identity=False,
           provider="opencode-go", model="deepseek-v4.1-flash"):
    events = [{"type": "message_end", "message": {
        "role": "assistant", "provider": "wrong" if wrong_identity else provider,
        "model": model, "stopReason": "toolUse" if data is not None else "stop",
        "content": [{"type": "text", "text": text}], "usage": {"output": 12},
    }}]
    if data is not None:
        events.append({"type": "tool_execution_end", "toolName": "yield", "isError": False,
                       "result": {"details": {"status": "success", "data": data}}})
    events.append({"type": "agent_end", "isTerminal": True})
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode()


class RecordedWorker:
    def __init__(self, paths, *, texts=None, invalid_alignments=0, wrong_identity=False,
                 malformed_drafts=0):
        self.paths = paths
        self.texts = iter(texts) if texts is not None else None
        self.invalid_alignments = invalid_alignments
        self.wrong_identity = wrong_identity
        self.malformed_drafts = malformed_drafts
        self.drafts = Counter()
        self.schema_paths = []
        self.models = []
        self.prompts = []
        self.payloads = []

    def __call__(self, argv, **kwargs):
        # A second writer must commit while the worker is outside every DB transaction.
        with sqlite3.connect(self.paths.db_path, timeout=0.05, autocommit=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE book_meta SET title = title")
            conn.execute("COMMIT")
        root = ElementTree.fromstring(kwargs["input"])
        self.payloads.append(root)
        model_selector = argv[argv.index("--model") + 1]
        self.models.append(model_selector)
        provider, _, model_part = model_selector.partition("/")
        model_name = model_part.split(":", 1)[0]
        self.prompts.append(Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8"))
        if "--output-schema" in argv:
            self.schema_paths.append(argv[argv.index("--output-schema") + 1])
            source = root.findall("./source_paragraphs/paragraph")
            target = root.findall("./target_paragraphs/paragraph")
            rows = [{"source_seq": i, "target_seqs": [min(i, len(target))]}
                    for i in range(1, len(source) + 1)]
            missing_quotes = []
            if self.invalid_alignments:
                self.invalid_alignments -= 1
                missing_quotes = [source[-1].text]
            output = stream("", data={"alignments": rows, "missing_source_quotes": missing_quotes},
                            provider=provider, model=model_name)
        else:
            source = root.findall("./source/paragraph")
            key = tuple(item.text for item in source)
            self.drafts[key] += 1
            heading = root.find("./source/chapter_heading")
            text = next(self.texts) if self.texts is not None else "\n\n".join(
                "Перевод " + (item.text or "") for item in source)
            if heading is not None:
                text = "<chapter_heading>Глава</chapter_heading>\n\n" + text
            if self.malformed_drafts:
                self.malformed_drafts -= 1
                text = "[C1_P1] marked prose"
            output = stream(text, wrong_identity=self.wrong_identity,
                            provider=provider, model=model_name)
        return subprocess.CompletedProcess(argv, 0, output, b"")


def test_translate_cli_requires_model_for_new_book(tmp_path, capsys):
    book = tmp_path / "new.txt"
    book.write_text("Chapter 1\n\nStory.", encoding="utf-8")
    assert main(["translate", str(book)]) == 1
    assert "--translation-model" in capsys.readouterr().err


@pytest.mark.parametrize("no_review", [False, True])
def test_checkpoint_and_optional_publication(tmp_path, no_review):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=2)
    execute(paths, "UPDATE book_meta SET last_error_stage = 'draft', "
                   "last_error_message = 'old failure', last_error_log_path = 'logs/old.log'")
    worker = RecordedWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=no_review, client=client)
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 1")
    meta = read_row(paths, "book_meta")
    assert json.loads(chapter["draft_prose"]) == ["Перевод abcdefghij"]
    assert json.loads(chapter["draft_alignment"]) == {
        "alignments": [{"source_seq": 1, "target_seqs": [1]}], "missing_source_quotes": []}
    assert chapter["translated_heading"] == "Глава"
    assert (chapter["translation_status"], chapter["proofread_status"], chapter["needs_regen"]) == (
        "translated", "pending", 0)
    assert chapter["final_prose"] == (chapter["draft_prose"] if no_review else None)
    assert chapter["final_alignment"] == (chapter["draft_alignment"] if no_review else None)
    assert meta["content_version"] == (2 if no_review else 0)
    assert meta["chapters_since_backup"] == (2 if no_review else 0)
    assert meta["published_version"] == meta["content_version"]
    assert meta["run_state"] == "idle"
    assert meta["cheap_model"] == MODEL
    assert meta["last_error_stage"] is None
    assert meta["last_error_message"] is None
    assert meta["last_error_log_path"] is None
    assert result.chapters_translated == 2
    assert result.published is no_review
    assert paths.output_txt_path("ru").exists() is no_review
    assert len(worker.schema_paths) == 2
    assert len(set(worker.schema_paths)) == 1
    if no_review:
        assert "Глава\n\nПеревод abcdefghij" in paths.output_txt_path("ru").read_text(encoding="utf-8")
        assert paths.glossary_path.read_text(encoding="utf-8") == ""
        assert meta["overrides_sha256"] == store.compute_overrides_sha256(paths.overrides_path)
    else:
        assert not paths.glossary_path.exists()


@pytest.mark.parametrize("failures", [2, 3])
def test_only_offending_section_retried_and_exhaustion_halts(tmp_path, failures):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_book(tmp_path, paragraphs=("abcdefghij", "klmnopqrst"))
    worker = RecordedWorker(paths, invalid_alignments=failures)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        if failures == 3:
            with pytest.raises(RunnerHaltError) as caught:
                run_translation(paths.book_path, client=client,
                                sectioner=lambda source: [[source[0]], [source[1]]])
            assert caught.value.stage == "alignment"
            meta = read_row(paths, "book_meta")
            assert meta["run_state"] == "halted"
            assert meta["last_error_stage"] == "alignment"
            assert "omitted source quotes" in meta["last_error_message"]
            chapter = read_row(paths, "chapters")
            assert chapter["draft_prose"] is None
            assert chapter["final_prose"] is None
            assert chapter["translation_status"] == "pending"
            assert meta["content_version"] == 0
        else:
            result = run_translation(paths.book_path, client=client,
                                     sectioner=lambda source: [[source[0]], [source[1]]])
            assert result.chapters_translated == 1
            chapter = read_row(paths, "chapters")
            assert json.loads(chapter["draft_prose"]) == [
                "Перевод abcdefghij", "Перевод klmnopqrst"]
    assert worker.drafts == {("abcdefghij",): 1, ("klmnopqrst",): 3}
    second_payload = worker.payloads[1]
    assert second_payload.find("./source/chapter_heading") is None
    assert second_payload.find("./preceding_draft/paragraph").text == "Перевод abcdefghij"


@pytest.mark.parametrize("malformed", [2, 3])
def test_draft_format_failure_retries_before_commit(tmp_path, malformed):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_book(tmp_path)
    worker = RecordedWorker(paths, malformed_drafts=malformed)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        if malformed == 3:
            with pytest.raises(RunnerHaltError, match="paragraph IDs"):
                run_translation(paths.book_path, client=client)
            assert read_row(paths, "book_meta")["last_error_stage"] == "draft"
            assert read_row(paths, "chapters")["draft_prose"] is None
        else:
            assert run_translation(paths.book_path, client=client).chapters_translated == 1
    assert worker.drafts == {("abcdefghij",): 3}


def test_worker_identity_failure_persists_raw_log_and_halts(tmp_path):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_book(tmp_path)
    worker = RecordedWorker(paths, wrong_identity=True)
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(paths.book_path, client=client, no_review=True)
    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == caught.value.stage == "draft"
    assert "identity" in meta["last_error_message"]
    log_path = Path(meta["last_error_log_path"])
    assert log_path == caught.value.log_path
    assert log_path.parent == paths.logs_dir
    assert b'"provider": "wrong"' in log_path.read_bytes()
    assert chapter["draft_prose"] is None
    assert chapter["final_prose"] is None
    assert meta["content_version"] == 0
    assert not paths.output_txt_path("ru").exists()


def install_worker(monkeypatch, worker):
    import retranslator.runner as runner_module

    real_client = OmpClient

    def factory(*args, **kwargs):
        kwargs.setdefault("subprocess_runner", worker)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(runner_module, "OmpClient", factory)


def review_rows(paths):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT chapter_num, para_seq, issue_type, severity, source_stage, status, reason "
            "FROM review_queue ORDER BY issue_id").fetchall()


def insert_committed_chapter(paths, chapter_num, *, origin="generated",
                             source_text="abcdefghij", final_paras=("abcdefghij",)):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "INSERT INTO chapters (chapter_num, original_heading, origin, "
            "translation_status, final_prose) VALUES (?, ?, ?, 'translated', ?)",
            (chapter_num, f"Chapter {chapter_num}", origin,
             json.dumps(final_paras, ensure_ascii=False)))
        conn.execute(
            "INSERT INTO source_paragraphs (chapter_num, seq, text, is_scene_break) "
            "VALUES (?, 1, ?, 0)", (chapter_num, source_text))


def empty_workspace(tmp_path):
    paths = make_book(tmp_path, count=1)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute("DELETE FROM source_paragraphs")
        conn.execute("DELETE FROM chapters")
    return paths


def test_compute_char_ratio_uses_non_whitespace_characters():
    from retranslator.runner import compute_char_ratio

    assert compute_char_ratio(["ab cd"], ["x y z"]) == pytest.approx(0.75)
    assert compute_char_ratio(["  \n "], ["x"]) is None


def test_evaluate_char_ratio_ignores_seed_and_requires_three_baselines(tmp_path):
    from retranslator.runner import evaluate_char_ratio_diagnostic

    paths = empty_workspace(tmp_path)
    for chapter_num in (1, 2, 3):
        insert_committed_chapter(paths, chapter_num, origin="seed",
                                 source_text="a" * 10, final_paras=["b" * 100])
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        assert evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["x" * 18]) is None

    for chapter_num in (4, 5):
        insert_committed_chapter(paths, chapter_num)
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        assert evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["x" * 18]) is None

    insert_committed_chapter(paths, 6)
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        high = evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["x" * 18])
        low = evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["xxxxx"])
        in_range = evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["abcdefghijkl"])
    assert high is not None and high.ratio == pytest.approx(1.8)
    assert high.baseline_median == pytest.approx(1.0)
    assert high.relative_ratio == pytest.approx(1.8)
    assert low is not None and low.relative_ratio == pytest.approx(0.5)
    assert in_range is None


def test_evaluate_char_ratio_caps_baseline_to_latest_twenty_generated_chapters(tmp_path):
    from retranslator.runner import evaluate_char_ratio_diagnostic

    paths = empty_workspace(tmp_path)
    for chapter_num in range(1, 22):
        insert_committed_chapter(paths, chapter_num, source_text="a" * 10,
                                 final_paras=["b" * 100])
    for chapter_num in range(22, 42):
        insert_committed_chapter(paths, chapter_num)
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        diagnostic = evaluate_char_ratio_diagnostic(
            conn, chapter_num=42, source_texts=["abcdefghij"], target_texts=["x" * 18])
    assert diagnostic is not None
    assert diagnostic.baseline_median == pytest.approx(1.0)
    assert diagnostic.relative_ratio == pytest.approx(1.8)


@pytest.mark.parametrize(("fourth_target", "expected_rows"),
                         [("x" * 18, 1), ("xxxxx", 1), ("abcdefghijkl", 0)])
def test_advisory_char_ratio_logged_without_blocking_publication(
        tmp_path, fourth_target, expected_rows):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=4)
    worker = RecordedWorker(paths, texts=iter(
        ["abcdefghij", "abcdefghij", "abcdefghij", fourth_target]))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True)
    rows = review_rows(paths)
    meta = read_row(paths, "book_meta")
    assert result.chapters_translated == 4
    assert result.published is True
    assert result.diagnostics_logged == expected_rows
    assert meta["content_version"] == 4
    assert meta["published_version"] == 4
    assert paths.output_txt_path("ru").exists()
    assert fourth_target in paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert len(rows) == expected_rows
    if expected_rows:
        row = rows[0]
        assert tuple(row)[:6] == (
            4, None, "char_ratio_outlier", "advisory", "diagnostic", "open")
        assert row["reason"]


def test_advisory_char_ratio_silent_for_first_three_extreme_chapters(tmp_path):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=3)
    worker = RecordedWorker(paths, texts=iter(["x" * 30, "xxxxx", "x" * 30]))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True)
    assert result.chapters_translated == 3
    assert result.diagnostics_logged == 0
    assert review_rows(paths) == []


def test_locked_export_target_keeps_chapter_and_continues(tmp_path, monkeypatch):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=2)
    worker = RecordedWorker(paths)
    real_export = export.export_book
    calls = []

    def flaky_export(book_path):
        calls.append(book_path)
        if len(calls) == 1:
            raise PermissionError("target locked")
        return real_export(book_path)

    monkeypatch.setattr(export, "export_book", flaky_export)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True)
    meta = read_row(paths, "book_meta")
    assert len(calls) == 2
    assert result.chapters_translated == 2
    assert result.published is True
    assert meta["content_version"] == 2
    assert meta["published_version"] == 2
    assert paths.output_txt_path("ru").exists()
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is not None


def test_tx1_default_mode_does_not_write_char_ratio_diagnostic(tmp_path):
    from retranslator.runner import translate_chapter

    paths = make_book(tmp_path, count=4)
    worker = RecordedWorker(paths, texts=iter(
        ["abcdefghij", "abcdefghij", "abcdefghij", "x" * 30]))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        for chapter_num in range(1, 4):
            translate_chapter(
                paths, chapter_num=chapter_num, client=client,
                translation_model=MODEL, cheap_model=MODEL,
                target_lang="ru", no_review=True,
            )
        result = translate_chapter(
            paths, chapter_num=4, client=client,
            translation_model=MODEL, cheap_model=MODEL,
            target_lang="ru", no_review=False,
        )
    assert result.diagnostic is None
    assert review_rows(paths) == []


def test_locked_export_target_leaves_newer_content_unpublished(tmp_path, monkeypatch, caplog):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=1)
    worker = RecordedWorker(paths)

    def locked_export(book_path):
        raise PermissionError("target locked")

    monkeypatch.setattr(export, "export_book", locked_export)
    with (
        caplog.at_level("WARNING", logger="retranslator.runner"),
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
    ):
        result = run_translation(paths.book_path, client=client, no_review=True)
    meta = read_row(paths, "book_meta")
    assert result.chapters_translated == 1
    assert result.published is False
    assert result.txt_path is None
    assert meta["content_version"] == 1
    assert meta["published_version"] == 0
    assert meta["run_state"] == "idle"
    assert read_row(paths, "chapters")["final_prose"] is not None
    assert str(paths.output_txt_path("ru")) in caplog.text


def test_translate_uses_cheap_model_for_alignment_and_persists_settings(tmp_path):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=1)
    worker = RecordedWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(
            paths.book_path, translation_model="provider/draft-model:high",
            cheap_model="provider/cheap-model:low", client=client)
    meta = read_row(paths, "book_meta")
    assert worker.models == ["provider/draft-model:high", "provider/cheap-model:low"]
    assert meta["translation_model"] == "provider/draft-model:high"
    assert meta["cheap_model"] == "provider/cheap-model:low"


def test_cli_translate_new_book_checkpoints_and_defaults_cheap_model(
        tmp_path, monkeypatch, capsys):
    book = tmp_path / "story.txt"
    book.write_text("Chapter 1\n\nabcdefghij\n", encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, RecordedWorker(paths))
    assert main(["translate", str(book), "--translation-model", MODEL]) == 0
    out = capsys.readouterr().out
    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert "Translated 1 chapters" in out
    assert meta["translation_model"] == MODEL
    assert meta["cheap_model"] == MODEL
    assert meta["run_state"] == "idle"
    assert meta["content_version"] == 0
    assert chapter["translation_status"] == "translated"
    assert chapter["draft_prose"] is not None
    assert chapter["final_prose"] is None
    assert not paths.output_txt_path("ru").exists()


def test_cli_translate_no_review_publishes_and_logs_advisory(
        tmp_path, monkeypatch, capsys):
    paths = make_book(tmp_path, count=4)
    worker = RecordedWorker(paths, texts=iter(
        ["abcdefghij", "abcdefghij", "abcdefghij", "x" * 18]))
    install_worker(monkeypatch, worker)
    assert main([
        "translate", str(paths.book_path), "--translation-model", MODEL, "--no-review",
    ]) == 0
    out = capsys.readouterr().out
    meta = read_row(paths, "book_meta")
    rows = review_rows(paths)
    assert "Translated 4 chapters" in out
    assert meta["cheap_model"] == MODEL
    assert meta["no_review"] == 1
    assert meta["content_version"] == 4
    assert meta["published_version"] == 4
    assert meta["overrides_sha256"] == store.compute_overrides_sha256(paths.overrides_path)
    assert "x" * 18 in paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert paths.glossary_path.exists()
    assert len(rows) == 1 and rows[0]["chapter_num"] == 4


def test_cli_translate_to_english_uses_generic_prompt(tmp_path, monkeypatch):
    paths = make_book(tmp_path, count=1)
    worker = RecordedWorker(paths)
    install_worker(monkeypatch, worker)
    assert main([
        "translate", str(paths.book_path), "--translation-model", MODEL,
        "--to", "en", "--no-review",
    ]) == 0
    assert "Literary translation" in worker.prompts[0]
    assert "Литературный перевод" not in worker.prompts[0]
    assert paths.output_txt_path("en").exists()
    assert "Перевод abcdefghij" in paths.output_txt_path("en").read_text(encoding="utf-8")
    assert not paths.output_txt_path("ru").exists()
    assert read_row(paths, "book_meta")["target_lang"] == "en"


def test_cli_translate_preserves_saved_target_lang_when_to_omitted(tmp_path, monkeypatch):
    book = tmp_path / "story.txt"
    book.write_text("Chapter 1\n\nabcdefghij\n", encoding="utf-8")
    prepare_book(book, manual_encoding="utf-8", target_lang="de",
                 translation_model=MODEL)
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, RecordedWorker(paths))
    assert main(["translate", str(book), "--translation-model", MODEL, "--no-review"]) == 0
    meta = read_row(paths, "book_meta")
    assert meta["target_lang"] == "de"
    assert paths.output_txt_path("de").exists()


def test_cli_translate_uses_saved_no_review_when_flag_omitted(tmp_path, monkeypatch):
    book = tmp_path / "story.txt"
    book.write_text("Chapter 1\n\nabcdefghij\n", encoding="utf-8")
    prepare_book(book, manual_encoding="utf-8", translation_model=MODEL, no_review=True)
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, RecordedWorker(paths))
    assert main(["translate", str(book), "--translation-model", MODEL]) == 0
    assert read_row(paths, "book_meta")["published_version"] == 1
    assert paths.output_txt_path("ru").exists()
