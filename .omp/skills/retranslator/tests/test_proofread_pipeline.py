import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

import pytest

from retranslator import export, store
from retranslator.__main__ import main
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book
from retranslator.runner import RunnerHaltError

MODEL = "opencode-go/deepseek-v4.1-flash:high"
DRAFT_MODEL = "provider/draft-model:high"
EDITOR_MODEL = "provider/editor-model:high"
CHEAP_MODEL = "provider/cheap-model:low"
LENGTH = object()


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


def empty_memory(**overrides):
    data = {
        "terms": [],
        "aliases": [],
        "character_facts": [],
        "dialogue_records": [],
        "chapter_entities": [],
        "summary_l0": "",
    }
    data.update(overrides)
    return data


class PipelineWorker:
    def __init__(
        self,
        paths,
        *,
        draft_texts=None,
        draft_responder=None,
        proofread_actions=None,
        memory_data=None,
        memory_responder=None,
        wrong_identity_kinds=(),
        output_tokens=12,
    ):
        self.paths = paths
        self.draft_texts = iter(draft_texts) if draft_texts is not None else None
        self.draft_responder = draft_responder
        self.proofread_actions = list(proofread_actions) if proofread_actions is not None else None
        self.memory_data = list(memory_data) if memory_data is not None else None
        self.memory_responder = memory_responder
        self.wrong_identity_kinds = set(wrong_identity_kinds)
        self.output_tokens = output_tokens
        self.models = []
        self.draft_models = []
        self.proofread_models = []
        self.alignment_models = []
        self.memory_models = []
        self.draft_roots = []
        self.proofread_roots = []
        self.alignment_roots = []
        self.memory_roots = []
        self.prompts = []

    def __call__(self, argv, **kwargs):
        with sqlite3.connect(self.paths.db_path, timeout=0.05, autocommit=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE book_meta SET title = title")
            conn.execute("COMMIT")
        root = ElementTree.fromstring(kwargs["input"])
        model_selector = argv[argv.index("--model") + 1]
        self.models.append(model_selector)
        provider, _, model_part = model_selector.partition("/")
        model_name = model_part.split(":", 1)[0]
        self.prompts.append(
            Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        )
        if "--output-schema" in argv:
            if root.tag == "memory_request":
                kind = "memory"
                self.memory_models.append(model_selector)
                self.memory_roots.append(root)
            else:
                kind = "alignment"
                self.alignment_models.append(model_selector)
                self.alignment_roots.append(root)
        elif root.tag == "proofreading_request":
            kind = "proofread"
            self.proofread_models.append(model_selector)
            self.proofread_roots.append(root)
        else:
            kind = "draft"
            self.draft_models.append(model_selector)
            self.draft_roots.append(root)
        return subprocess.CompletedProcess(
            argv,
            0,
            self._output_for(kind, root, argv, provider, model_name),
            b"",
        )

    def _output_for(self, kind, root, argv, provider, model_name):
        wrong = kind in self.wrong_identity_kinds
        if kind == "alignment":
            source = root.findall("./source_paragraphs/paragraph")
            target = root.findall("./target_paragraphs/paragraph")
            rows = [
                {"source_seq": index, "target_seqs": [min(index, len(target))]}
                for index in range(1, len(source) + 1)
            ]
            return stream(
                "",
                data={"alignments": rows, "missing_source_quotes": []},
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if kind == "memory":
            if self.memory_responder is not None:
                data = self.memory_responder(root)
            elif self.memory_data:
                data = self.memory_data.pop(0)
            else:
                data = empty_memory()
            return stream(
                "",
                data=data,
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if kind == "proofread":
            action = None
            if self.proofread_actions is not None and self.proofread_actions:
                action = self.proofread_actions.pop(0)
            if callable(action):
                action = action(root)
            if action is LENGTH:
                return stream(
                    "",
                    wrong_identity=wrong,
                    provider=provider,
                    model=model_name,
                    stop_reason="length",
                    output_tokens=self.output_tokens,
                )
            if action is None:
                text = self._default_proofread_text(root)
            elif isinstance(action, (list, tuple)):
                text = "\n\n".join(action)
            else:
                text = str(action)
            return stream(
                text,
                wrong_identity=wrong,
                provider=provider,
                model=model_name,
                output_tokens=self.output_tokens,
            )
        if self.draft_responder is not None:
            text = self.draft_responder(root)
        elif self.draft_texts is not None:
            text = next(self.draft_texts)
        else:
            source = root.findall("./source/paragraph")
            text = "\n\n".join("Перевод " + (item.text or "") for item in source)
        if root.find("./source/chapter_heading") is not None and "<chapter_heading>" not in text:
            text = "<chapter_heading>Глава</chapter_heading>\n\n" + text
        return stream(
            text,
            wrong_identity=wrong,
            provider=provider,
            model=model_name,
            output_tokens=self.output_tokens,
        )

    @staticmethod
    def _default_proofread_text(root):
        paragraphs = [
            node.text or "" for node in root.findall("./draft_chapter/target_draft/paragraph")
        ]
        heading = root.find("./draft_chapter/draft_heading")
        if heading is not None and (heading.text or "").strip():
            paragraphs.insert(0, heading.text)
        return "\n\n".join(paragraphs)


def revised_text(root, *, heading=None, transform=lambda text: text):
    paragraphs = [
        transform(node.text or "")
        for node in root.findall("./draft_chapter/target_draft/paragraph")
    ]
    draft_heading = root.find("./draft_chapter/draft_heading")
    if draft_heading is not None and (draft_heading.text or "").strip():
        paragraphs.insert(0, heading if heading is not None else draft_heading.text)
    return "\n\n".join(paragraphs)


def write_book(tmp_path, chapters, *, name="novel.txt"):
    if isinstance(chapters, tuple) and chapters and isinstance(chapters[0], str):
        chapters = (chapters,)
    book = tmp_path / name
    book.write_text(
        "\n\n".join(
            f"Chapter {number}\n\n" + "\n\n".join(paragraphs)
            for number, paragraphs in enumerate(chapters, 1)
        ),
        encoding="utf-8",
    )
    return book


def make_paths(
    tmp_path,
    chapters=(("abcdefghij",),),
    *,
    name="novel.txt",
    translation_model=DRAFT_MODEL,
    editor_model=None,
    cheap_model=None,
):
    book = write_book(tmp_path, chapters, name=name)
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=translation_model,
        editor_model=editor_model,
        cheap_model=cheap_model,
    )
    return store.WorkspacePaths.for_book(book)


def read_row(paths, table, where="", params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(f"SELECT * FROM {table} {where}", params).fetchone()


def query_rows(paths, sql, params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def execute(paths, sql, params=()):
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(sql, params)


def calibration_rows(paths):
    return query_rows(
        paths,
        "SELECT model_id, role, source_units, reported_output_tokens "
        "FROM section_calibration ORDER BY sample_id",
    )


def log_records(paths):
    log_path = paths.logs_dir / "runner.log"
    if not log_path.is_file():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]


def install_worker(monkeypatch, worker):
    import retranslator.runner as runner_module

    real_client = OmpClient

    def factory(*args, **kwargs):
        kwargs.setdefault("subprocess_runner", worker)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(runner_module, "OmpClient", factory)


def cjk_chapter(offset=0, *, count=6, chars=100):
    return tuple(chr(0x4E00 + offset + index) * chars for index in range(count))


def test_default_two_pass_pipeline_commits_tx2_and_publishes(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        (("Alice wakes.", "Bob sleeps."),),
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    memory = empty_memory(
        terms=[
            {"source": "Alice", "target": "Алиса", "type": "character"},
            {"source": "Bob", "target": "Боб", "type": "character"},
        ],
        character_facts=[{"character_source": "Alice", "fact_text": "Alice woke."}],
        dialogue_records=[
            {
                "source_speaker_form": "Alice",
                "source_addressee_form": "Bob",
                "speaker_canonical_source": "Alice",
                "addressee_canonical_source": "Bob",
                "register": "ty",
                "source_excerpt": "Alice wakes.",
                "russian_excerpt": "Финал Alice wakes.",
            }
        ],
        chapter_entities=["Alice", "Bob"],
        summary_l0="Alice woke; Bob slept.",
    )
    worker = PipelineWorker(
        paths,
        draft_texts=["Черновик Alice wakes.\n\nЧерновик Bob sleeps."],
        proofread_actions=[
            lambda root: revised_text(
                root,
                heading="Глава (ред.)",
                transform=lambda text: text.replace("Черновик ", "Финал "),
            )
        ],
        memory_responder=lambda root: memory,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client)

    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert json.loads(chapter["draft_prose"]) == [
        "Черновик Alice wakes.",
        "Черновик Bob sleeps.",
    ]
    assert json.loads(chapter["final_prose"]) == [
        "Финал Alice wakes.",
        "Финал Bob sleeps.",
    ]
    assert chapter["translated_heading"] == "Глава (ред.)"
    assert chapter["draft_alignment"] is not None
    assert chapter["final_alignment"] is not None
    assert chapter["summary_l0"] == "Alice woke; Bob slept."
    assert (chapter["translation_status"], chapter["proofread_status"], chapter["needs_regen"]) == (
        "translated",
        "completed",
        0,
    )
    assert meta["content_version"] == 1
    assert meta["chapters_since_backup"] == 1
    assert meta["published_version"] == 1
    assert result.chapters_translated == 1
    assert result.published is True
    assert paths.output_txt_path("ru").read_text(encoding="utf-8") == (
        "Глава (ред.)\n\nФинал Alice wakes.\n\nФинал Bob sleeps.\n"
    )
    assert "Alice\tАлиса" in paths.glossary_path.read_text(encoding="utf-8")
    assert "Bob\tБоб" in paths.glossary_path.read_text(encoding="utf-8")
    glossary = query_rows(paths, "SELECT source, target FROM glossary ORDER BY source")
    assert [(row["source"], row["target"]) for row in glossary] == [
        ("Alice", "Алиса"),
        ("Bob", "Боб"),
    ]
    facts = query_rows(paths, "SELECT fact_text FROM character_facts")
    assert [row["fact_text"] for row in facts] == ["Alice woke."]
    dialogue = query_rows(paths, "SELECT russian_excerpt FROM dialogue_records")
    assert [row["russian_excerpt"] for row in dialogue] == ["Финал Alice wakes."]
    entities = query_rows(
        paths,
        "SELECT g.source FROM chapter_entities ce JOIN glossary g ON g.entity_id = ce.entity_id "
        "ORDER BY g.source",
    )
    assert [row["source"] for row in entities] == ["Alice", "Bob"]
    assert [
        node.text for node in worker.memory_roots[0].findall("./target_paragraphs/paragraph")
    ] == [
        "Финал Alice wakes.",
        "Финал Bob sleeps.",
    ]
    rows = calibration_rows(paths)
    assert any(
        row["model_id"] == DRAFT_MODEL
        and row["role"] == "draft"
        and row["reported_output_tokens"] == 12
        for row in rows
    )
    assert any(
        row["model_id"] == EDITOR_MODEL
        and row["role"] == "edit"
        and row["reported_output_tokens"] == 12
        for row in rows
    )
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.proofread_models == [EDITOR_MODEL]
    assert worker.alignment_models == [CHEAP_MODEL, CHEAP_MODEL]
    assert worker.memory_models == [CHEAP_MODEL]
    allowed_models = {DRAFT_MODEL, EDITOR_MODEL, CHEAP_MODEL}
    assert set(worker.models) <= allowed_models


def test_no_review_skips_proofreading_and_commits_single_transaction(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=True, client=client)

    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert worker.proofread_roots == []
    assert chapter["final_prose"] == chapter["draft_prose"]
    assert chapter["proofread_status"] == "pending"
    assert meta["content_version"] == 1
    assert meta["chapters_since_backup"] == 1
    assert result.published is True
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.alignment_models == [CHEAP_MODEL]
    assert worker.memory_models == [CHEAP_MODEL]


def test_unchanged_proofread_prose_completes_tx2_and_publishes(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (("abcdefghij",),))
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client)

    chapter = read_row(paths, "chapters")
    assert chapter["final_prose"] == chapter["draft_prose"]
    assert chapter["proofread_status"] == "completed"
    assert result.published is True
    assert paths.output_txt_path("ru").exists()
    assert paths.glossary_path.exists()
    assert len(worker.proofread_roots) == 1
    assert worker.memory_models


def test_cli_translate_defaults_editor_and_cheap_models_and_editor_input(tmp_path, monkeypatch):
    book = write_book(tmp_path, (("abcdefghij",),))
    paths = store.WorkspacePaths.for_book(book)
    worker = PipelineWorker(paths)
    install_worker(monkeypatch, worker)
    assert main(["translate", str(book), "--translation-model", DRAFT_MODEL]) == 0
    meta = read_row(paths, "book_meta")
    chapter = read_row(paths, "chapters")
    assert meta["translation_model"] == DRAFT_MODEL
    assert meta["editor_model"] == DRAFT_MODEL
    assert meta["cheap_model"] == DRAFT_MODEL
    assert meta["editor_input_budget"] == 24_000
    assert meta["no_review"] == 0
    assert meta["content_version"] == 1
    assert meta["published_version"] == 1
    assert chapter["proofread_status"] == "completed"
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.proofread_models == [DRAFT_MODEL]
    assert worker.alignment_models == [DRAFT_MODEL, DRAFT_MODEL]
    assert worker.memory_models == [DRAFT_MODEL]


def test_cli_translate_editor_model_defaults_cheap_model_to_editor(tmp_path, monkeypatch):
    book = write_book(tmp_path, (("abcdefghij",),))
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
                "--editor-model",
                EDITOR_MODEL,
            ]
        )
        == 0
    )
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == DRAFT_MODEL
    assert meta["editor_model"] == EDITOR_MODEL
    assert meta["cheap_model"] == EDITOR_MODEL
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.proofread_models == [EDITOR_MODEL]
    assert worker.alignment_models == [EDITOR_MODEL, EDITOR_MODEL]
    assert worker.memory_models == [EDITOR_MODEL]


def test_cli_translate_explicit_cheap_model_and_editor_input_are_persisted(tmp_path, monkeypatch):
    book = write_book(tmp_path, (("abcdefghij",),))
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
                "--editor-model",
                EDITOR_MODEL,
                "--cheap-model",
                CHEAP_MODEL,
                "--editor-input",
                "16k",
            ]
        )
        == 0
    )
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == DRAFT_MODEL
    assert meta["editor_model"] == EDITOR_MODEL
    assert meta["cheap_model"] == CHEAP_MODEL
    assert meta["editor_input_budget"] == 16_000
    assert meta["no_review"] == 0
    assert worker.draft_models == [DRAFT_MODEL]
    assert worker.proofread_models == [EDITOR_MODEL]
    assert worker.alignment_models == [CHEAP_MODEL, CHEAP_MODEL]
    assert worker.memory_models == [CHEAP_MODEL]


def test_cli_rejects_mutually_exclusive_review_flags(tmp_path, capsys):
    book = write_book(tmp_path, (("abcdefghij",),))
    with pytest.raises(SystemExit) as caught:
        main(["translate", str(book), "--review", "--no-review"])
    assert caught.value.code == 2
    assert "not allowed" in capsys.readouterr().err
    with pytest.raises(SystemExit) as caught_prepare:
        main(["prepare", str(book), "--review", "--no-review"])
    assert caught_prepare.value.code == 2


def test_cli_prepare_persists_editor_input_and_resolved_model_defaults(tmp_path):
    book = write_book(tmp_path, (("abcdefghij",),))
    assert (
        main(
            [
                "prepare",
                str(book),
                "--translation-model",
                DRAFT_MODEL,
                "--editor-input",
                "16k",
                "--no-review",
            ]
        )
        == 0
    )
    paths = store.WorkspacePaths.for_book(book)
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == DRAFT_MODEL
    assert meta["editor_model"] == DRAFT_MODEL
    assert meta["cheap_model"] == DRAFT_MODEL
    assert meta["editor_input_budget"] == 16_000
    assert meta["no_review"] == 1


def test_existing_book_resume_resolves_saved_model_precedence(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(
            paths.book_path,
            translation_model="provider/new-draft:low",
            client=client,
        )
    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == "provider/new-draft:low"
    assert meta["editor_model"] == EDITOR_MODEL
    assert meta["cheap_model"] == CHEAP_MODEL
    assert worker.draft_models == ["provider/new-draft:low"]
    assert worker.proofread_models == [EDITOR_MODEL]
    assert worker.alignment_models == [CHEAP_MODEL, CHEAP_MODEL]
    assert worker.memory_models == [CHEAP_MODEL]


def test_edit_calibration_tightens_edit_sections_independently_of_draft(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (cjk_chapter(0),), translation_model=MODEL)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        for _ in range(3):
            store.record_calibration_sample(
                conn,
                model_id=MODEL,
                role="edit",
                source_units=10.0,
                reported_output_tokens=400,
            )
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(paths.book_path, client=client)

    assert len(worker.draft_roots) == 1
    assert len(worker.proofread_roots) == 2
    assert [
        len(root.findall("./source_chapter/target_source/paragraph"))
        for root in worker.proofread_roots
    ] == [3, 3]
    rows = calibration_rows(paths)
    new_draft = [row for row in rows[3:] if row["role"] == "draft"]
    new_edit = [row for row in rows[3:] if row["role"] == "edit"]
    assert len(new_draft) == 1
    assert len(new_edit) == 2
    assert all(row["model_id"] == MODEL for row in new_edit)
    assert [row["source_units"] for row in new_edit] == pytest.approx([300.0, 300.0])


def test_length_truncation_halves_edit_section_at_paragraph_boundary(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (("p1", "p2", "p3", "p4"),))
    worker = PipelineWorker(paths, proofread_actions=[LENGTH, None, None])
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client)

    assert len(worker.proofread_roots) == 3
    assert [
        len(root.findall("./source_chapter/target_source/paragraph"))
        for root in worker.proofread_roots
    ] == [4, 2, 2]
    chapter = read_row(paths, "chapters")
    assert json.loads(chapter["final_prose"]) == [
        "Перевод p1",
        "Перевод p2",
        "Перевод p3",
        "Перевод p4",
    ]
    assert chapter["proofread_status"] == "completed"
    assert result.published is True
    records = log_records(paths)
    assert any(
        record["stage"] == "proofread"
        and record["outcome"] == "halved"
        and record["reason"] == "length"
        for record in records
    )


def test_single_paragraph_proofread_length_truncation_halts_before_tx2(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (("only paragraph",),))
    worker = PipelineWorker(paths, proofread_actions=[LENGTH])
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        run_translation(paths.book_path, client=client)

    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert caught.value.stage == "proofread"
    assert chapter["draft_prose"] is not None
    assert chapter["final_prose"] is None
    assert chapter["proofread_status"] == "pending"
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] == "proofread"
    assert meta["content_version"] == 0
    assert meta["chapters_since_backup"] == 0
    assert not paths.output_txt_path("ru").exists()


def test_revision_duplication_retries_only_offending_edit_section(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (("s1", "s2", "s3", "s4"),))
    worker = PipelineWorker(
        paths,
        proofread_actions=[
            None,
            ["Перевод s2", "Перевод s3", "Перевод s4"],
            None,
        ],
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(
            paths.book_path,
            client=client,
            edit_sectioner=lambda source: [list(source[:2]), list(source[2:])],
        )

    section1_calls = [
        root
        for root in worker.proofread_roots
        if [node.text for node in root.findall("./source_chapter/target_source/paragraph")]
        == ["s1", "s2"]
    ]
    section2_calls = [
        root
        for root in worker.proofread_roots
        if [node.text for node in root.findall("./source_chapter/target_source/paragraph")]
        == ["s3", "s4"]
    ]
    assert len(section1_calls) == 1
    assert len(section2_calls) == 2
    assert len(worker.alignment_roots) == 3
    chapter = read_row(paths, "chapters")
    assert json.loads(chapter["final_prose"]) == [
        "Перевод s1",
        "Перевод s2",
        "Перевод s3",
        "Перевод s4",
    ]
    assert chapter["proofread_status"] == "completed"
    assert read_row(paths, "book_meta")["published_version"] == 1


def test_structural_retry_exhaustion_halts_before_tx2_without_publishing(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (("s1", "s2", "s3", "s4"),))
    duplicate = ["Перевод s2", "Перевод s3", "Перевод s4"]
    worker = PipelineWorker(paths, proofread_actions=[None, duplicate, duplicate, duplicate])
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError),
    ):
        run_translation(
            paths.book_path,
            client=client,
            edit_sectioner=lambda source: [list(source[:2]), list(source[2:])],
        )

    section1_calls = [
        root
        for root in worker.proofread_roots
        if [node.text for node in root.findall("./source_chapter/target_source/paragraph")]
        == ["s1", "s2"]
    ]
    section2_calls = [
        root
        for root in worker.proofread_roots
        if [node.text for node in root.findall("./source_chapter/target_source/paragraph")]
        == ["s3", "s4"]
    ]
    assert len(section1_calls) == 1
    assert len(section2_calls) == 3
    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert chapter["draft_prose"] is not None
    assert chapter["final_prose"] is None
    assert chapter["translation_status"] == "translated"
    assert chapter["proofread_status"] == "pending"
    assert meta["run_state"] == "halted"
    assert meta["last_error_stage"] is not None
    assert meta["last_error_message"]
    assert meta["content_version"] == 0
    assert meta["published_version"] == 0
    assert meta["chapters_since_backup"] == 0
    assert not paths.output_txt_path("ru").exists()


def test_editor_input_overflow_uses_windowed_context_and_logs_advisory(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = tuple(chr(0x0410 + index) + "ж" * 119 for index in range(20))
    paths = make_paths(tmp_path, (paragraphs,), translation_model=MODEL)
    worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(
            paths.book_path,
            editor_input_budget=2_500,
            client=client,
        )

    assert result.published is True
    chapter = read_row(paths, "chapters")
    meta = read_row(paths, "book_meta")
    assert chapter["final_prose"] is not None
    assert chapter["proofread_status"] == "completed"
    assert meta["content_version"] == 1
    meta_row = read_row(paths, "book_meta")
    assert meta_row["editor_input_budget"] == 2_500
    assert len(worker.proofread_roots) == 2
    first = worker.proofread_roots[0]
    source_chapter = first.find("source_chapter")
    assert source_chapter.find("source_before") is None
    assert len(source_chapter.findall("target_source/paragraph")) == 10
    assert len(source_chapter.findall("source_after/paragraph")) == 5
    draft_chapter = first.find("draft_chapter")
    assert draft_chapter.find("draft_before") is None
    assert len(draft_chapter.findall("target_draft/paragraph")) == 10
    assert len(draft_chapter.findall("draft_after/paragraph")) == 5
    advisories = [
        record
        for record in log_records(paths)
        if record["stage"] == "proofread" and record["outcome"] == "advisory"
    ]
    assert advisories
    assert any("windowed context" in record["message"] for record in advisories)
    assert any("5 surrounding paragraphs" in record["message"] for record in advisories)


def test_two_checkpoint_crash_recovery_exports_only_completed_and_resumes_without_draft(
    tmp_path, monkeypatch
):
    from retranslator.runner import run_translation, translate_chapter

    paths = make_paths(
        tmp_path,
        (("Первый.",), ("Второй.",)),
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    first_worker = PipelineWorker(paths)
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=first_worker) as client:
        translate_chapter(
            paths,
            chapter_num=1,
            client=client,
            translation_model=DRAFT_MODEL,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            target_lang="ru",
            no_review=False,
        )
    prior_text = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert "Первый." in prior_text
    assert "Второй." not in prior_text

    crash_worker = PipelineWorker(paths, wrong_identity_kinds={"proofread"})
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=crash_worker) as client,
        pytest.raises(RunnerHaltError),
    ):
        run_translation(paths.book_path, client=client)

    chapter2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    meta = read_row(paths, "book_meta")
    assert chapter2["translation_status"] == "translated"
    assert chapter2["proofread_status"] == "pending"
    assert chapter2["needs_regen"] == 0
    assert chapter2["draft_prose"] is not None
    assert chapter2["final_prose"] is None
    assert meta["run_state"] == "halted"
    assert meta["content_version"] == 1
    assert meta["chapters_since_backup"] == 1
    assert paths.output_txt_path("ru").read_text(encoding="utf-8") == prior_text
    exported = export.export_book(paths.book_path)
    assert exported.chapter_count == 1
    exported_text = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert exported_text == prior_text
    assert "Второй." not in exported_text
    assert "Перевод Второй." not in exported_text

    resume_worker = PipelineWorker(
        paths,
        proofread_actions=[
            lambda root: revised_text(
                root,
                heading="Глава (ред.)",
                transform=lambda text: text.replace("Перевод ", "Финал "),
            )
        ],
    )
    install_worker(monkeypatch, resume_worker)
    assert main(["translate", str(paths.book_path)]) == 0

    chapter2_after = read_row(paths, "chapters", "WHERE chapter_num = 2")
    meta_after = read_row(paths, "book_meta")
    assert resume_worker.draft_roots == []
    assert DRAFT_MODEL not in resume_worker.models
    assert resume_worker.proofread_models == [EDITOR_MODEL]
    assert resume_worker.alignment_models == [CHEAP_MODEL]
    assert resume_worker.memory_models == [CHEAP_MODEL]
    assert json.loads(chapter2_after["draft_prose"]) == ["Перевод Второй."]
    assert json.loads(chapter2_after["final_prose"]) == ["Финал Второй."]
    assert chapter2_after["translated_heading"] == "Глава (ред.)"
    assert chapter2_after["proofread_status"] == "completed"
    assert meta_after["content_version"] == 2
    assert meta_after["chapters_since_backup"] == 2
    assert meta_after["published_version"] == 2
    assert meta_after["run_state"] == "idle"
    published = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert "Первый." in published
    assert "Финал Второй." in published
    assert "Перевод Второй." not in published


def test_standalone_review_selects_unreviewed_generated_chapters_and_preserves_backup_counter(
    tmp_path,
):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        (("s1",), ("s2",), ("s3",), ("s4",)),
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    alignment_json = json.dumps(
        {
            "alignments": [{"source_seq": 1, "target_seqs": [1]}],
            "missing_source_quotes": [],
        }
    )
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        rows = (
            (
                1,
                "generated",
                "translated",
                "completed",
                '["Черновик 1."]',
                '["Финал 1."]',
                "Глава 1",
                "old one",
            ),
            (
                2,
                "generated",
                "translated",
                "pending",
                '["Черновик 2."]',
                '["Старый финал 2."]',
                "Старый 2",
                "old two",
            ),
            (
                3,
                "seed",
                "translated",
                "pending",
                '["Черновик 3."]',
                '["Seed 3."]',
                "Seed 3",
                "old three",
            ),
            (
                4,
                "generated",
                "translated",
                "exempt",
                '["Черновик 4."]',
                '["Финал 4."]',
                "Глава 4",
                "old four",
            ),
        )
        for (
            chapter_num,
            origin,
            translation_status,
            proofread_status,
            draft_prose,
            final_prose,
            heading,
            summary,
        ) in rows:
            conn.execute(
                "UPDATE chapters SET origin = ?, translation_status = ?, proofread_status = ?, "
                "needs_regen = 0, draft_prose = ?, draft_alignment = ?, final_prose = ?, "
                "final_alignment = ?, translated_heading = ?, summary_l0 = ? "
                "WHERE chapter_num = ?",
                (
                    origin,
                    translation_status,
                    proofread_status,
                    draft_prose,
                    alignment_json,
                    final_prose,
                    alignment_json,
                    heading,
                    summary,
                    chapter_num,
                ),
            )
        conn.execute(
            "UPDATE book_meta SET content_version = 5, published_version = 5, "
            "chapters_since_backup = 5, no_review = 0 WHERE id = 1"
        )
    new_editor = "provider/new-editor:max"
    new_cheap = "provider/new-cheap:low"
    worker = PipelineWorker(
        paths,
        proofread_actions=[
            lambda root: revised_text(
                root,
                heading="Новый 2",
                transform=lambda text: text.replace("Черновик ", "Новый финал "),
            )
        ],
        memory_data=[empty_memory(summary_l0="Новый summary.")],
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        run_translation(
            paths.book_path,
            editor_model=new_editor,
            cheap_model=new_cheap,
            client=client,
        )

    assert worker.draft_roots == []
    assert len(worker.proofread_roots) == 1
    assert [
        node.text
        for node in worker.proofread_roots[0].findall("./source_chapter/target_source/paragraph")
    ] == ["s2"]
    assert worker.proofread_models == [new_editor]
    assert worker.alignment_models == [new_cheap]
    assert worker.memory_models == [new_cheap]
    chapter1 = read_row(paths, "chapters", "WHERE chapter_num = 1")
    chapter2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    chapter3 = read_row(paths, "chapters", "WHERE chapter_num = 3")
    chapter4 = read_row(paths, "chapters", "WHERE chapter_num = 4")
    meta = read_row(paths, "book_meta")
    assert chapter1["final_prose"] == '["Финал 1."]'
    assert chapter3["final_prose"] == '["Seed 3."]'
    assert chapter4["final_prose"] == '["Финал 4."]'
    assert json.loads(chapter2["draft_prose"]) == ["Черновик 2."]
    assert json.loads(chapter2["final_prose"]) == ["Новый финал 2."]
    assert chapter2["translated_heading"] == "Новый 2"
    assert chapter2["summary_l0"] == "Новый summary."
    assert chapter2["proofread_status"] == "completed"
    assert meta["content_version"] == 6
    assert meta["published_version"] == 6
    assert meta["chapters_since_backup"] == 5
    assert meta["editor_model"] == new_editor
    assert meta["cheap_model"] == new_cheap


def test_update_book_budgets_persists_editor_input_and_validates(tmp_path):
    paths = make_paths(tmp_path)
    with closing(store.open_writer(paths.db_path)) as conn:
        store.update_book_budgets(conn, editor_input_budget=12_000)
        assert (
            conn.execute("SELECT editor_input_budget FROM book_meta WHERE id = 1").fetchone()[0]
            == 12_000
        )
        with pytest.raises(ValueError, match="editor_input_budget"):
            store.update_book_budgets(conn, editor_input_budget=0)
