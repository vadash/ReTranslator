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
    book.write_text(
        "\n\n".join(
            f"Chapter {number}\n\n" + "\n\n".join(paragraphs) for number in range(1, count + 1)
        ),
        encoding="utf-8",
    )
    prepare_book(book, manual_encoding="utf-8", translation_model=MODEL)
    return store.WorkspacePaths.for_book(book)


def read_row(paths, table, where="", params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(f"SELECT * FROM {table} {where}", params).fetchone()


def execute(paths, sql, params=()):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(sql, params)


def stream(
    text,
    *,
    data=None,
    wrong_identity=False,
    provider="opencode-go",
    model="deepseek-v4.1-flash",
    stop_reason=None,
    output_tokens=12,
):
    message = {
        "role": "assistant",
        "provider": "wrong" if wrong_identity else provider,
        "model": model,
        "stopReason": stop_reason or ("toolUse" if data is not None else "stop"),
        "content": [{"type": "text", "text": text}],
    }
    if output_tokens is not None:
        message["usage"] = {"output": output_tokens}
    events = [{"type": "message_end", "message": message}]
    if data is not None:
        events.append(
            {
                "type": "tool_execution_end",
                "toolName": "yield",
                "isError": False,
                "result": {"details": {"status": "success", "data": data}},
            }
        )
    events.append({"type": "agent_end", "isTerminal": True})
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode()


class RecordedWorker:
    def __init__(
        self,
        paths,
        *,
        texts=None,
        invalid_alignments=0,
        wrong_identity=False,
        malformed_drafts=0,
        truncated_drafts=None,
        alignment_truncations=0,
        output_tokens=12,
    ):
        self.paths = paths
        self.texts = iter(texts) if texts is not None else None
        self.invalid_alignments = invalid_alignments
        self.wrong_identity = wrong_identity
        self.malformed_drafts = malformed_drafts
        self.truncated_drafts = dict(truncated_drafts or {})
        self.alignment_truncations = alignment_truncations
        self.output_tokens = output_tokens
        self.drafts = Counter()
        self.schema_paths = []
        self.models = []
        self.prompts = []
        self.payloads = []
        self.alignment_calls = 0
        self.memory_calls = 0
        self.proofread_calls = 0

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
        self.prompts.append(
            Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        )
        if "--output-schema" in argv:
            self.schema_paths.append(argv[argv.index("--output-schema") + 1])
            if root.tag == "memory_request":
                self.memory_calls += 1
                output = stream(
                    "",
                    data={
                        "terms": [],
                        "aliases": [],
                        "character_facts": [],
                        "dialogue_records": [],
                        "chapter_entities": [],
                        "summary_l0": "Summary.",
                    },
                    provider=provider,
                    model=model_name,
                    output_tokens=self.output_tokens,
                )
                return subprocess.CompletedProcess(argv, 0, output, b"")
            self.alignment_calls += 1
            if self.alignment_truncations:
                self.alignment_truncations -= 1
                output = stream(
                    "",
                    provider=provider,
                    model=model_name,
                    stop_reason="length",
                    output_tokens=self.output_tokens,
                )
                return subprocess.CompletedProcess(argv, 0, output, b"")
            source = root.findall("./source_paragraphs/paragraph")
            target = root.findall("./target_paragraphs/paragraph")
            rows = [
                {"source_seq": i, "target_seqs": [min(i, len(target))]}
                for i in range(1, len(source) + 1)
            ]
            missing_quotes = []
            if self.invalid_alignments:
                self.invalid_alignments -= 1
                missing_quotes = [source[-1].text]
            output = stream(
                "",
                data={"alignments": rows, "missing_source_quotes": missing_quotes},
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        elif root.tag == "proofreading_request":
            self.proofread_calls += 1
            paragraphs = [
                node.text or "" for node in root.findall("./draft_chapter/target_draft/paragraph")
            ]
            heading = root.find("./draft_chapter/draft_heading")
            if heading is not None and (heading.text or "").strip():
                paragraphs.insert(0, heading.text)
            output = stream(
                "\n\n".join(paragraphs),
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        else:
            source = root.findall("./source/paragraph")
            key = tuple(item.text for item in source)
            self.drafts[key] += 1
            if self.truncated_drafts.get(key, 0) > 0:
                self.truncated_drafts[key] -= 1
                output = stream(
                    "",
                    wrong_identity=self.wrong_identity,
                    provider=provider,
                    model=model_name,
                    stop_reason="length",
                    output_tokens=self.output_tokens,
                )
                return subprocess.CompletedProcess(argv, 0, output, b"")
            heading = root.find("./source/chapter_heading")
            text = (
                next(self.texts)
                if self.texts is not None
                else "\n\n".join("Перевод " + (item.text or "") for item in source)
            )
            if heading is not None:
                text = "<chapter_heading>Глава</chapter_heading>\n\n" + text
            if self.malformed_drafts:
                self.malformed_drafts -= 1
                text = "[C1_P1] marked prose"
            output = stream(
                text,
                wrong_identity=self.wrong_identity,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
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
    execute(
        paths,
        "UPDATE book_meta SET last_error_stage = 'draft', "
        "last_error_message = 'old failure', last_error_log_path = 'logs/old.log'",
    )
    worker = RecordedWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=no_review, client=client, auto=True)
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 1")
    meta = read_row(paths, "book_meta")
    assert json.loads(chapter["draft_prose"]) == ["Перевод abcdefghij"]
    assert json.loads(chapter["draft_alignment"]) == {
        "alignments": [{"source_seq": 1, "target_seqs": [1]}],
        "missing_source_quotes": [],
    }
    assert chapter["translated_heading"] == "Глава"
    assert (chapter["translation_status"], chapter["proofread_status"], chapter["needs_regen"]) == (
        "translated",
        "completed" if not no_review else "pending",
        0,
    )
    assert chapter["final_prose"] == chapter["draft_prose"]
    assert chapter["final_alignment"] == chapter["draft_alignment"]
    assert meta["content_version"] == 2
    assert meta["chapters_since_backup"] == 2
    assert meta["published_version"] == 2
    assert meta["run_state"] == "idle"
    assert meta["cheap_model"] == MODEL
    assert meta["editor_model"] == MODEL
    assert meta["editor_input_budget"] == 24_000
    assert meta["last_error_stage"] is None
    assert meta["last_error_message"] is None
    assert meta["last_error_log_path"] is None
    assert result.chapters_translated == 2
    assert result.published is True
    assert paths.output_txt_path("ru").exists()
    assert len(worker.schema_paths) == (4 if no_review else 6)
    assert len(set(worker.schema_paths)) == 2
    assert worker.memory_calls == 2
    assert worker.proofread_calls == (0 if no_review else 2)
    assert "Глава\n\nПеревод abcdefghij" in paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert paths.glossary_path.read_text(encoding="utf-8") == ""
    assert meta["overrides_sha256"] == store.compute_overrides_sha256(paths.overrides_path)


@pytest.mark.parametrize("failures", [2, 3])
def test_only_offending_section_retried_and_exhaustion_halts(tmp_path, failures):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_book(tmp_path, paragraphs=("abcdefghij", "klmnopqrst"))
    worker = RecordedWorker(paths, invalid_alignments=failures)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        if failures == 3:
            with pytest.raises(RunnerHaltError) as caught:
                run_translation(
                    paths.book_path,
                    client=client,
                    sectioner=lambda source: [[source[0]], [source[1]]],
                    auto=True,
                )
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
            result = run_translation(
                paths.book_path,
                client=client,
                sectioner=lambda source: [[source[0]], [source[1]]],
                auto=True,
            )
            assert result.chapters_translated == 1
            chapter = read_row(paths, "chapters")
            assert json.loads(chapter["draft_prose"]) == [
                "Перевод abcdefghij",
                "Перевод klmnopqrst",
            ]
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
                run_translation(paths.book_path, client=client, auto=True)
            assert read_row(paths, "book_meta")["last_error_stage"] == "draft"
            assert read_row(paths, "chapters")["draft_prose"] is None
        else:
            result = run_translation(paths.book_path, client=client, auto=True)
            assert result.chapters_translated == 1
    assert worker.drafts == {("abcdefghij",): 3}


def test_worker_identity_failure_persists_raw_log_and_halts(tmp_path):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_book(tmp_path)
    worker = RecordedWorker(paths, wrong_identity=True)
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(paths.book_path, client=client, no_review=True, auto=True)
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
            "FROM review_queue ORDER BY issue_id"
        ).fetchall()


def insert_committed_chapter(
    paths, chapter_num, *, origin="generated", source_text="abcdefghij", final_paras=("abcdefghij",)
):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "INSERT INTO chapters (chapter_num, original_heading, origin, "
            "translation_status, final_prose) VALUES (?, ?, ?, 'translated', ?)",
            (
                chapter_num,
                f"Chapter {chapter_num}",
                origin,
                json.dumps(final_paras, ensure_ascii=False),
            ),
        )
        conn.execute(
            "INSERT INTO source_paragraphs (chapter_num, seq, text, is_scene_break) "
            "VALUES (?, 1, ?, 0)",
            (chapter_num, source_text),
        )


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
        insert_committed_chapter(
            paths, chapter_num, origin="seed", source_text="a" * 10, final_paras=["b" * 100]
        )
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        assert (
            evaluate_char_ratio_diagnostic(
                conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["x" * 18]
            )
            is None
        )

    for chapter_num in (4, 5):
        insert_committed_chapter(paths, chapter_num)
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        assert (
            evaluate_char_ratio_diagnostic(
                conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["x" * 18]
            )
            is None
        )

    insert_committed_chapter(paths, 6)
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        high = evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["x" * 18]
        )
        low = evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["xxxxx"]
        )
        in_range = evaluate_char_ratio_diagnostic(
            conn, chapter_num=7, source_texts=["abcdefghij"], target_texts=["abcdefghijkl"]
        )
    assert high is not None and high.ratio == pytest.approx(1.8)
    assert high.baseline_median == pytest.approx(1.0)
    assert high.relative_ratio == pytest.approx(1.8)
    assert low is not None and low.relative_ratio == pytest.approx(0.5)
    assert in_range is None


def test_evaluate_char_ratio_caps_baseline_to_latest_twenty_generated_chapters(tmp_path):
    from retranslator.runner import evaluate_char_ratio_diagnostic

    paths = empty_workspace(tmp_path)
    for chapter_num in range(1, 22):
        insert_committed_chapter(paths, chapter_num, source_text="a" * 10, final_paras=["b" * 100])
    for chapter_num in range(22, 42):
        insert_committed_chapter(paths, chapter_num)
    with closing(store.open_readonly(paths.db_path)) as conn, store.read_transaction(conn):
        diagnostic = evaluate_char_ratio_diagnostic(
            conn, chapter_num=42, source_texts=["abcdefghij"], target_texts=["x" * 18]
        )
    assert diagnostic is not None
    assert diagnostic.baseline_median == pytest.approx(1.0)
    assert diagnostic.relative_ratio == pytest.approx(1.8)


@pytest.mark.parametrize(
    ("fourth_target", "expected_rows"), [("x" * 18, 1), ("xxxxx", 1), ("abcdefghijkl", 0)]
)
def test_advisory_char_ratio_logged_without_blocking_publication(
    tmp_path, fourth_target, expected_rows
):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=4)
    worker = RecordedWorker(
        paths, texts=iter(["abcdefghij", "abcdefghij", "abcdefghij", fourth_target])
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)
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
        assert tuple(row)[:6] == (4, None, "char_ratio_outlier", "advisory", "diagnostic", "open")
        assert row["reason"]


def test_advisory_char_ratio_silent_for_first_three_extreme_chapters(tmp_path):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path, count=3)
    worker = RecordedWorker(paths, texts=iter(["x" * 30, "xxxxx", "x" * 30]))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)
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
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)
    meta = read_row(paths, "book_meta")
    assert len(calls) == 2
    assert result.chapters_translated == 2
    assert result.published is True
    assert meta["content_version"] == 2
    assert meta["published_version"] == 2
    assert paths.output_txt_path("ru").exists()
    assert read_row(paths, "chapters", "WHERE chapter_num = 1")["final_prose"] is not None


def test_default_pipeline_writes_char_ratio_diagnostic_on_tx2_final_commit(tmp_path):
    from retranslator.runner import translate_chapter

    paths = make_book(tmp_path, count=4)
    worker = RecordedWorker(paths, texts=iter(["abcdefghij", "abcdefghij", "abcdefghij", "x" * 30]))
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        for chapter_num in range(1, 4):
            translate_chapter(
                paths,
                chapter_num=chapter_num,
                client=client,
                translation_model=MODEL,
                cheap_model=MODEL,
                target_lang="ru",
                no_review=True,
            )
        result = translate_chapter(
            paths,
            chapter_num=4,
            client=client,
            translation_model=MODEL,
            cheap_model=MODEL,
            target_lang="ru",
            no_review=False,
        )
    assert result.diagnostic is not None
    rows = review_rows(paths)
    assert len(rows) == 1
    assert rows[0]["chapter_num"] == 4
    assert rows[0]["issue_type"] == "char_ratio_outlier"
    chapter = read_row(paths, "chapters", "WHERE chapter_num = 4")
    assert chapter["proofread_status"] == "completed"
    assert chapter["draft_prose"] is not None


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
        result = run_translation(paths.book_path, client=client, no_review=True, auto=True)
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
            paths.book_path,
            translation_model="provider/draft-model:high",
            editor_model="provider/editor-model:high",
            cheap_model="provider/cheap-model:low",
            client=client,
            auto=True,
        )
    meta = read_row(paths, "book_meta")
    assert worker.models == [
        "provider/draft-model:high",
        "provider/cheap-model:low",
        "provider/editor-model:high",
        "provider/cheap-model:low",
        "provider/cheap-model:low",
    ]
    assert meta["translation_model"] == "provider/draft-model:high"
    assert meta["editor_model"] == "provider/editor-model:high"
    assert meta["cheap_model"] == "provider/cheap-model:low"


def test_cli_translate_new_book_checkpoints_and_defaults_cheap_model(tmp_path, monkeypatch, capsys):
    book = tmp_path / "story.txt"
    book.write_text("Chapter 1\n\nabcdefghij\n", encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, RecordedWorker(paths))
    assert main(["translate", str(book), "--translation-model", MODEL, "--auto"]) == 0
    out = capsys.readouterr().out
    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert "Translated 1 chapters" in out
    assert meta["translation_model"] == MODEL
    assert meta["editor_model"] == MODEL
    assert meta["cheap_model"] == MODEL
    assert meta["editor_input_budget"] == 24_000
    assert meta["no_review"] == 0
    assert meta["run_state"] == "idle"
    assert meta["content_version"] == 1
    assert meta["published_version"] == 1
    assert chapter["translation_status"] == "translated"
    assert chapter["proofread_status"] == "completed"
    assert chapter["draft_prose"] is not None
    assert chapter["final_prose"] == chapter["draft_prose"]
    assert paths.output_txt_path("ru").exists()
    assert paths.glossary_path.exists()
    assert "Глава\n\nПеревод abcdefghij" in paths.output_txt_path("ru").read_text(encoding="utf-8")


def test_cli_translate_no_review_publishes_and_logs_advisory(tmp_path, monkeypatch, capsys):
    paths = make_book(tmp_path, count=4)
    worker = RecordedWorker(paths, texts=iter(["abcdefghij", "abcdefghij", "abcdefghij", "x" * 18]))
    install_worker(monkeypatch, worker)
    assert (
        main(
            [
                "translate",
                str(paths.book_path),
                "--translation-model",
                MODEL,
                "--no-review",
                "--auto",
            ]
        )
        == 0
    )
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
    assert (
        main(
            [
                "translate",
                str(paths.book_path),
                "--translation-model",
                MODEL,
                "--to",
                "en",
                "--no-review",
                "--auto",
            ]
        )
        == 0
    )
    assert "Literary translation" in worker.prompts[0]
    assert "Литературный перевод" not in worker.prompts[0]
    assert paths.output_txt_path("en").exists()
    assert "Перевод abcdefghij" in paths.output_txt_path("en").read_text(encoding="utf-8")
    assert not paths.output_txt_path("ru").exists()
    assert read_row(paths, "book_meta")["target_lang"] == "en"


def test_cli_translate_preserves_saved_target_lang_when_to_omitted(tmp_path, monkeypatch):
    book = tmp_path / "story.txt"
    book.write_text("Chapter 1\n\nabcdefghij\n", encoding="utf-8")
    prepare_book(book, manual_encoding="utf-8", target_lang="de", translation_model=MODEL)
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, RecordedWorker(paths))
    assert (
        main(
            ["translate", str(book), "--translation-model", MODEL, "--no-review", "--auto"]
        )
        == 0
    )
    meta = read_row(paths, "book_meta")
    assert meta["target_lang"] == "de"
    assert paths.output_txt_path("de").exists()


def test_cli_translate_uses_saved_no_review_when_flag_omitted(tmp_path, monkeypatch):
    book = tmp_path / "story.txt"
    book.write_text("Chapter 1\n\nabcdefghij\n", encoding="utf-8")
    prepare_book(book, manual_encoding="utf-8", translation_model=MODEL, no_review=True)
    paths = store.WorkspacePaths.for_book(book)
    install_worker(monkeypatch, RecordedWorker(paths))
    assert main(["translate", str(book), "--translation-model", MODEL, "--auto"]) == 0
    assert read_row(paths, "book_meta")["published_version"] == 1
    assert paths.output_txt_path("ru").exists()


def make_custom_book(tmp_path, chapters, *, output_budget=16_000, name="novel.txt"):
    book = tmp_path / name
    book.write_text(
        "\n\n".join(
            f"Chapter {number}\n\n" + "\n\n".join(paragraphs)
            for number, paragraphs in enumerate(chapters, 1)
        ),
        encoding="utf-8",
    )
    prepare_book(
        book, manual_encoding="utf-8", translation_model=MODEL, output_budget=output_budget
    )
    return store.WorkspacePaths.for_book(book)


def cjk_chapter(offset, *, count=12, chars=100):
    return tuple(chr(0x4E00 + offset + i) * chars for i in range(count))


def draft_payloads(worker):
    return [payload for payload in worker.payloads if payload.tag == "translation_request"]


def calibration_rows(paths):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            "SELECT model_id, role, source_units, reported_output_tokens "
            "FROM section_calibration ORDER BY sample_id"
        ).fetchall()


def test_default_sectioning_balances_cjk_chapter_with_heading_and_preceding_cap(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = cjk_chapter(0)
    paths = make_custom_book(tmp_path, [paragraphs])
    worker = RecordedWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, auto=True)

    payloads = draft_payloads(worker)
    assert len(payloads) == 2
    assert payloads[0].findtext("source/chapter_heading") == "Chapter 1"
    assert payloads[1].find("source/chapter_heading") is None
    assert [len(payload.findall("./source/paragraph")) for payload in payloads] == [6, 6]
    first_draft = ["Перевод " + paragraph for paragraph in paragraphs[:6]]
    preceding = [node.text for node in payloads[1].findall("./preceding_draft/paragraph")]
    assert preceding == first_draft[-5:]
    assert len(preceding) == 5

    chapter = read_row(paths, "chapters")
    assert chapter["translated_heading"] == "Глава"
    assert json.loads(chapter["draft_prose"]) == [
        "Перевод " + paragraph for paragraph in paragraphs
    ]
    rows = [row for row in calibration_rows(paths) if row["role"] == "draft"]
    assert len(rows) == 2
    assert all(row["source_units"] == pytest.approx(600.0) for row in rows)
    assert all(row["reported_output_tokens"] == 12 for row in rows)


def test_default_sectioning_keeps_english_chapter_as_one_section(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = tuple(chr(0x61 + i) * 400 for i in range(5))
    paths = make_custom_book(tmp_path, [paragraphs])
    worker = RecordedWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, auto=True)

    assert len(draft_payloads(worker)) == 1
    assert worker.drafts == {paragraphs: 1}
    assert len(json.loads(read_row(paths, "chapters")["draft_prose"])) == 5


def test_calibration_lifecycle_tightens_cap_and_records_committed_draft_sections(tmp_path):
    from retranslator.runner import run_translation

    chapters = [cjk_chapter(index * 12) for index in range(3)]
    paths = make_custom_book(tmp_path, chapters)
    worker = RecordedWorker(paths, output_tokens=24_000)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, auto=True)

    groups = []
    for payload in draft_payloads(worker):
        if payload.find("source/chapter_heading") is not None:
            groups.append([payload])
        else:
            groups[-1].append(payload)
    assert [len(group) for group in groups] == [2, 2, 4]
    assert [len(payload.findall("./source/paragraph")) for payload in groups[2]] == [3, 3, 3, 3]

    rows = [row for row in calibration_rows(paths) if row["role"] == "draft"]
    assert len(rows) == 8
    assert all(row["model_id"] == MODEL and row["role"] == "draft" for row in rows)
    assert [row["source_units"] for row in rows[:4]] == pytest.approx([600.0] * 4)
    assert [row["source_units"] for row in rows[4:]] == pytest.approx([300.0] * 4)
    assert all(row["reported_output_tokens"] == 24_000 for row in rows)


def test_calibration_samples_isolated_by_model_and_role(tmp_path):
    from retranslator.runner import run_translation

    paths = make_custom_book(tmp_path, [cjk_chapter(0)])
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        for _ in range(3):
            store.record_calibration_sample(
                conn,
                model_id="other/model",
                role="draft",
                source_units=1.0,
                reported_output_tokens=100,
            )
            store.record_calibration_sample(
                conn,
                model_id=MODEL,
                role="edit",
                source_units=1.0,
                reported_output_tokens=100,
            )
    worker = RecordedWorker(paths, output_tokens=24_000)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, auto=True)

    assert len(draft_payloads(worker)) == 2
    rows = calibration_rows(paths)
    new_rows = rows[6:]
    new_draft = [row for row in new_rows if row["role"] == "draft"]
    new_edit = [row for row in new_rows if row["role"] == "edit"]
    assert all(row["model_id"] == MODEL for row in new_draft)
    assert [row["source_units"] for row in new_draft] == pytest.approx([600.0, 600.0])
    assert len(new_edit) == 10
    assert all(row["model_id"] == MODEL and row["role"] == "edit" for row in new_edit)


@pytest.mark.parametrize("tokens", [None, 0])
def test_calibration_skips_missing_or_nonpositive_output_tokens(tmp_path, tokens):
    from retranslator.runner import run_translation

    paths = make_book(tmp_path)
    worker = RecordedWorker(paths, output_tokens=tokens)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client, auto=True)

    assert read_row(paths, "chapters")["draft_prose"] is not None
    assert calibration_rows(paths) == []


def test_halted_chapter_records_zero_calibration_samples(tmp_path):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_custom_book(tmp_path, [cjk_chapter(0)])
    worker = RecordedWorker(paths, wrong_identity=True)
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError),
    ):
        run_translation(paths.book_path, client=client, auto=True)

    assert calibration_rows(paths) == []
    assert read_row(paths, "chapters")["draft_prose"] is None


def test_length_truncation_halves_recursively_without_retrying_original_size(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = ("abcdefghij", "klmnopqrst", "uvwxyzabcd", "efghijklmn")
    paths = make_custom_book(tmp_path, [paragraphs])
    worker = RecordedWorker(
        paths,
        truncated_drafts={paragraphs: 1, paragraphs[:2]: 1},
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, auto=True)

    assert result.chapters_translated == 1
    assert worker.drafts == {
        paragraphs: 1,
        paragraphs[:2]: 1,
        (paragraphs[0],): 1,
        (paragraphs[1],): 1,
        paragraphs[2:]: 1,
    }
    payloads = draft_payloads(worker)
    assert len(payloads) == 5
    single_first = payloads[2]
    assert single_first.findtext("source/chapter_heading") == "Chapter 1"
    assert single_first.findtext("source/paragraph") == paragraphs[0]
    single_second = payloads[3]
    assert single_second.find("source/chapter_heading") is None
    assert [node.text for node in single_second.findall("./preceding_draft/paragraph")] == [
        "Перевод " + paragraphs[0],
    ]
    right_half = payloads[4]
    assert right_half.find("source/chapter_heading") is None
    assert [node.text for node in right_half.findall("./preceding_draft/paragraph")] == [
        "Перевод " + paragraphs[0],
        "Перевод " + paragraphs[1],
    ]

    chapter = read_row(paths, "chapters")
    assert chapter["translated_heading"] == "Глава"
    assert json.loads(chapter["draft_prose"]) == [
        "Перевод " + paragraph for paragraph in paragraphs
    ]
    rows = [row for row in calibration_rows(paths) if row["role"] == "draft"]
    assert [row["source_units"] for row in rows] == pytest.approx([2.5, 2.5, 5.0])


def test_single_paragraph_length_truncation_halts_before_commit(tmp_path):
    from retranslator.runner import RunnerHaltError, run_translation

    paths = make_custom_book(tmp_path, [("only paragraph",)])
    worker = RecordedWorker(paths, truncated_drafts={("only paragraph",): 1})
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(paths.book_path, client=client, auto=True)

    assert caught.value.stage == "draft"
    assert worker.drafts[("only paragraph",)] == 1
    meta = read_row(paths, "book_meta")
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == "draft"
    assert "length" in meta["last_error_message"]
    assert Path(meta["last_error_log_path"]).is_file()
    chapter = read_row(paths, "chapters")
    assert chapter["draft_prose"] is None
    assert chapter["final_prose"] is None
    assert chapter["translation_status"] == "pending"
    assert meta["content_version"] == 0
    assert calibration_rows(paths) == []


def test_alignment_retry_after_halving_redrafts_only_offending_live_section(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = ("abcdefghij", "klmnopqrst", "uvwxyzabcd", "efghijklmn")
    paths = make_custom_book(tmp_path, [paragraphs])
    worker = RecordedWorker(
        paths,
        truncated_drafts={paragraphs: 1},
        invalid_alignments=1,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, auto=True)

    assert result.chapters_translated == 1
    assert worker.drafts[paragraphs] == 1
    assert worker.drafts[paragraphs[:2]] == 1
    assert worker.drafts[paragraphs[2:]] == 2
    assert worker.alignment_calls == 3
    retried_payload = draft_payloads(worker)[3]
    assert retried_payload.find("source/chapter_heading") is None
    assert [node.text for node in retried_payload.findall("./preceding_draft/paragraph")] == [
        "Перевод " + paragraphs[0],
        "Перевод " + paragraphs[1],
    ]
    assert json.loads(read_row(paths, "chapters")["draft_prose"]) == [
        "Перевод " + paragraph for paragraph in paragraphs
    ]


def test_runner_falls_back_to_section_level_alignment_on_input_budget_overflow(tmp_path):
    from retranslator.alignment import validate_alignment
    from retranslator.contracts import AlignmentOut
    from retranslator.runner import translate_chapter
    from retranslator.translation import SourceParagraph

    paragraphs = cjk_chapter(50)
    paths = make_custom_book(tmp_path, [paragraphs])
    worker = RecordedWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = translate_chapter(
            paths,
            chapter_num=1,
            client=client,
            translation_model=MODEL,
            cheap_model=MODEL,
            target_lang="ru",
            no_review=False,
            alignment_input_budget=1,
        )

    assert result.paragraph_count == 12
    assert len(draft_payloads(worker)) == 2
    assert worker.alignment_calls == 4
    chapter = read_row(paths, "chapters")
    prose = json.loads(chapter["draft_prose"])
    alignment_data = json.loads(chapter["draft_alignment"])
    assert [row["source_seq"] for row in alignment_data["alignments"]] == list(range(1, 13))
    assert [row["target_seqs"] for row in alignment_data["alignments"]] == [
        [index] for index in range(1, 13)
    ]
    with closing(store.open_readonly(paths.db_path)) as conn:
        source_rows = conn.execute(
            "SELECT seq, text, is_scene_break FROM source_paragraphs "
            "WHERE chapter_num = 1 ORDER BY seq"
        ).fetchall()
    validate_alignment(
        AlignmentOut.model_validate(alignment_data),
        [SourceParagraph(seq, text, bool(scene)) for seq, text, scene in source_rows],
        prose,
    )
    records = [
        json.loads(line)
        for line in (paths.logs_dir / "runner.log").read_text(encoding="utf-8").splitlines()
    ]
    fallbacks = [record for record in records if record["outcome"] == "section_level_fallback"]
    assert len(fallbacks) == 2
    assert all(record["reason"] == "input_budget" for record in fallbacks)
    assert all(record["section_count"] == 2 for record in fallbacks)


def test_runner_falls_back_to_section_level_alignment_on_chapter_truncation(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = cjk_chapter(70)
    paths = make_custom_book(tmp_path, [paragraphs])
    worker = RecordedWorker(paths, alignment_truncations=1)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client, auto=True)

    assert result.chapters_translated == 1
    assert len(draft_payloads(worker)) == 2
    assert worker.alignment_calls == 4
    chapter = read_row(paths, "chapters")
    alignment_data = json.loads(chapter["draft_alignment"])
    assert [row["source_seq"] for row in alignment_data["alignments"]] == list(range(1, 13))
    assert [row["target_seqs"] for row in alignment_data["alignments"]] == [
        [index] for index in range(1, 13)
    ]
    log_text = (paths.logs_dir / "runner.log").read_text(encoding="utf-8")
    assert "section-level alignment" in log_text
    assert "reason=truncation" in log_text


def test_runner_observability_logs_sectioning_halving_and_fallback(tmp_path, caplog):
    from retranslator.runner import run_translation

    paragraphs = cjk_chapter(90, count=6)
    paths = make_custom_book(tmp_path, [paragraphs])
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        for _ in range(3):
            store.record_calibration_sample(
                conn,
                model_id=MODEL,
                role="draft",
                source_units=10.0,
                reported_output_tokens=400,
            )
    worker = RecordedWorker(
        paths,
        truncated_drafts={paragraphs[:3]: 1},
        alignment_truncations=1,
    )
    with (
        caplog.at_level("INFO", logger="retranslator.runner"),
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
    ):
        result = run_translation(paths.book_path, client=client, auto=True)

    assert result.chapters_translated == 1
    log_path = paths.logs_dir / "runner.log"
    log_text = log_path.read_text(encoding="utf-8")
    records = [json.loads(line) for line in log_text.splitlines() if line.strip()]
    assert records
    for record in records:
        for key in (
            "timestamp",
            "book_slug",
            "active_range",
            "chapter_num",
            "stage",
            "outcome",
            "reason",
        ):
            assert key in record
        assert record["book_slug"] == "novel"
        assert record["chapter_num"] == 1
    outcomes = [record["outcome"] for record in records]
    assert "planned" in outcomes
    assert "started" in outcomes
    assert "halved" in outcomes
    assert "section_level_fallback" in outcomes
    assert "committed" in outcomes
    committed = next(record for record in records if record["outcome"] == "committed")
    assert committed["stage"] == "commit"
    assert committed["paragraph_count"] == 6
    planned = next(record for record in records if record["outcome"] == "planned")
    assert planned["section_count"] == 2
    assert planned["cap_units"] == 300
    assert planned["adjusted"] is True
    halved = next(record for record in records if record["outcome"] == "halved")
    assert halved["reason"] == "length"
    assert halved["paragraph_count"] == 3
    fallback = next(record for record in records if record["outcome"] == "section_level_fallback")
    assert fallback["reason"] == "truncation"
    assert fallback["section_count"] == 3

    for phrase in (
        "planned 2 section(s)",
        "calibration cap adjusted 600 -> 300 units",
        "length truncation on section 1",
        "halving 3 paragraphs at paragraph boundary 1",
        "alignment overflow fallback (reason=truncation) to section-level alignment across 3 sections",
    ):
        assert phrase in log_text
        assert phrase in caplog.text
