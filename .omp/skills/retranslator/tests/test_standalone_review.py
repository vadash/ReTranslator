import json
import sqlite3
import subprocess
from contextlib import closing
from xml.etree import ElementTree

import pytest

from retranslator import export, store
from retranslator.__main__ import main
from retranslator.constants import MAX_STRUCTURAL_ATTEMPTS
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book

DRAFT_MODEL = "provider/draft-model:high"
OLD_EDITOR_MODEL = "provider/old-editor:high"
OLD_CHEAP_MODEL = "provider/old-cheap:low"
NEW_EDITOR_MODEL = "provider/new-editor:max"
NEW_CHEAP_MODEL = "provider/new-cheap:low"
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


def alignment_json(count):
    return json.dumps(
        {
            "alignments": [
                {"source_seq": index, "target_seqs": [index]} for index in range(1, count + 1)
            ],
            "missing_source_quotes": [],
        }
    )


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


def snapshot_memory(paths):
    tables = (
        "glossary",
        "glossary_aliases",
        "character_facts",
        "dialogue_records",
        "chapter_entities",
        "glossary_conflicts",
        "review_queue",
        "section_calibration",
    )
    snapshot = {}
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        for table in tables:
            rows = conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            snapshot[table] = [tuple(row) for row in rows]
    return snapshot


def install_worker(monkeypatch, worker):
    import retranslator.runner as runner_module

    real_client = OmpClient

    def factory(*args, **kwargs):
        kwargs.setdefault("subprocess_runner", worker)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(runner_module, "OmpClient", factory)


def prompt_chapter_number(root):
    if root.tag == "memory_request":
        return int(root.findtext("./chapter_number") or "0")
    return int(root.findtext("./book/chapter_number") or "0")


class StandaloneReviewWorker:
    def __init__(
        self,
        paths,
        *,
        memory_responder=None,
        memory_data=None,
        proofread_responder=None,
        proofread_actions=None,
        fail_wrong_identity_kinds=(),
        invalid_alignments=0,
        on_proofread=None,
        output_tokens=12,
    ):
        self.paths = paths
        self.memory_responder = memory_responder
        self.memory_data = list(memory_data) if memory_data is not None else None
        self.proofread_responder = proofread_responder
        self.proofread_actions = list(proofread_actions) if proofread_actions is not None else None
        self.fail_wrong_identity_kinds = set(fail_wrong_identity_kinds)
        self.invalid_alignments = invalid_alignments
        self.on_proofread = on_proofread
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

    def __call__(self, argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"])
        model_selector = argv[argv.index("--model") + 1]
        self.models.append(model_selector)
        provider, _, model_part = model_selector.partition("/")
        model_name = model_part.split(":", 1)[0]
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
            if self.on_proofread is not None:
                self.on_proofread(root)
        else:
            kind = "draft"
            self.draft_models.append(model_selector)
            self.draft_roots.append(root)
        output = self._output_for(kind, root, provider, model_name)
        return subprocess.CompletedProcess(argv, 0, output, b"")

    def _output_for(self, kind, root, provider, model_name):
        wrong = kind in self.fail_wrong_identity_kinds
        if kind == "alignment":
            source = root.findall("./source_paragraphs/paragraph")
            target = root.findall("./target_paragraphs/paragraph")
            rows = [
                {"source_seq": index, "target_seqs": [min(index, len(target))]}
                for index in range(1, len(source) + 1)
            ]
            missing = []
            if self.invalid_alignments > 0:
                self.invalid_alignments -= 1
                missing = [source[-1].text]
            return stream(
                "",
                data={"alignments": rows, "missing_source_quotes": missing},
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
            if self.proofread_responder is not None:
                action = self.proofread_responder(root)
            elif self.proofread_actions is not None and self.proofread_actions:
                action = self.proofread_actions.pop(0)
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
        source = root.findall("./source/paragraph")
        chapter = root.findtext("./book/chapter_number") or "1"
        text = "\n\n".join("Черновик " + (item.text or "") for item in source)
        if root.find("./source/chapter_heading") is not None:
            text = f"<chapter_heading>Глава {chapter}</chapter_heading>\n\n" + text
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


def initial_library_memory(chapter_num):
    if chapter_num == 1:
        return empty_memory(
            terms=[
                {
                    "source": "Hero",
                    "target": "Герой",
                    "type": "character",
                    "notes": "hero-prior-note",
                    "gender": "m",
                    "speech": "formal",
                    "address_rules": "vy",
                },
                {"source": "Alice", "target": "Алиса", "type": "character"},
            ],
            aliases=[
                {
                    "source_alias": "Old Alias",
                    "target_alias": "Старый алиас",
                    "canonical_source": "Hero",
                }
            ],
            character_facts=[{"character_source": "Hero", "fact_text": "hero-fact-ch1"}],
            dialogue_records=[
                {
                    "source_speaker_form": "Hero",
                    "source_addressee_form": "Alice",
                    "speaker_canonical_source": "Hero",
                    "addressee_canonical_source": "Alice",
                    "register": "vy",
                    "source_excerpt": "hero-dialogue-ch1",
                    "russian_excerpt": "Реплика героя.",
                }
            ],
            chapter_entities=["Hero", "Alice"],
            summary_l0="summary-one",
        )
    if chapter_num == 2:
        return empty_memory(
            terms=[
                {"source": "Alice", "target": "Алиса", "type": "character"},
                {
                    "source": "Lamp",
                    "target": "Лампа",
                    "type": "item",
                    "notes": "lamp-own-note",
                },
            ],
            character_facts=[{"character_source": "Alice", "fact_text": "old-alice-fact-ch2"}],
            dialogue_records=[
                {
                    "source_speaker_form": "Alice",
                    "source_addressee_form": "Lamp",
                    "speaker_canonical_source": "Alice",
                    "addressee_canonical_source": "Lamp",
                    "register": "ty",
                    "source_excerpt": "old-dialogue-ch2",
                    "russian_excerpt": "Старая реплика.",
                }
            ],
            chapter_entities=["Alice", "Lamp"],
            summary_l0="summary-two",
        )
    return empty_memory(
        terms=[
            {
                "source": "Future",
                "target": "Будущее",
                "type": "character",
                "notes": "future-secret-note",
                "gender": "f",
                "speech": "cold",
                "address_rules": "vy",
            }
        ],
        character_facts=[{"character_source": "Future", "fact_text": "future-secret-fact"}],
        chapter_entities=["Future"],
        summary_l0="future-secret-summary",
    )


def test_cli_standalone_review_revises_no_review_book_and_uses_current_overlays(
    tmp_path, monkeypatch
):
    book = write_book(
        tmp_path,
        (
            ("Hero met Alice.",),
            ("Alice found Lamp.", "Hero met Future near Lamp."),
            ("Future returned.",),
        ),
    )
    paths = store.WorkspacePaths.for_book(book)
    initial_worker = StandaloneReviewWorker(
        paths,
        memory_responder=lambda root: initial_library_memory(prompt_chapter_number(root)),
    )
    install_worker(monkeypatch, initial_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--translation-model",
                DRAFT_MODEL,
                "--editor-model",
                OLD_EDITOR_MODEL,
                "--cheap-model",
                OLD_CHEAP_MODEL,
                "--no-review",
            ]
        )
        == 0
    )
    meta_before = read_row(paths, "book_meta")
    assert meta_before["no_review"] == 1
    assert meta_before["content_version"] == 3
    assert meta_before["published_version"] == 3
    assert meta_before["chapters_since_backup"] == 3
    assert initial_worker.proofread_models == []
    old_rows = {
        number: dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (number,)))
        for number in (1, 2, 3)
    }
    for number in (1, 2, 3):
        assert old_rows[number]["proofread_status"] == "pending"
        assert old_rows[number]["final_prose"] == old_rows[number]["draft_prose"]
        assert old_rows[number]["translated_heading"] == f"Глава {number}"
    assert "Алиса-правка" not in paths.glossary_path.read_text(encoding="utf-8")

    paths.style_path.write_text("Новый редакционный стиль.", encoding="utf-8")
    paths.overrides_path.write_text(
        "Alice\tАлиса-правка\tcharacter\toverride-alice-note\n"
        "Lamp\tЛампа-правка\titem\toverride-lamp-note\n",
        encoding="utf-8",
    )

    def review_memory(root):
        number = prompt_chapter_number(root)
        if number == 1:
            return empty_memory(
                terms=[
                    {
                        "source": "Hero",
                        "target": "Герой",
                        "type": "character",
                        "notes": "hero-prior-note",
                        "gender": "m",
                        "speech": "formal",
                        "address_rules": "vy",
                    },
                    {"source": "Alice", "target": "Алиса", "type": "character"},
                ],
                aliases=[
                    {
                        "source_alias": "Old Alias",
                        "target_alias": "Старый алиас",
                        "canonical_source": "Hero",
                    }
                ],
                character_facts=[{"character_source": "Hero", "fact_text": "hero-fact-ch1"}],
                dialogue_records=[
                    {
                        "source_speaker_form": "Hero",
                        "source_addressee_form": "Alice",
                        "speaker_canonical_source": "Hero",
                        "addressee_canonical_source": "Alice",
                        "register": "vy",
                        "source_excerpt": "hero-dialogue-ch1",
                        "russian_excerpt": "Реплика героя.",
                    }
                ],
                chapter_entities=["Hero", "Alice"],
                summary_l0="summary-one-revised",
            )
        if number == 2:
            return empty_memory(
                terms=[
                    {"source": "Alice", "target": "Алиса", "type": "character"},
                    {"source": "Lamp", "target": "Лампа", "type": "item"},
                    {"source": "NewTerm", "target": "Новый термин", "type": "concept"},
                ],
                character_facts=[
                    {"character_source": "Alice", "fact_text": "alice-fact-ch2-revised"}
                ],
                dialogue_records=[
                    {
                        "source_speaker_form": "Alice",
                        "source_addressee_form": "Lamp",
                        "speaker_canonical_source": "Alice",
                        "addressee_canonical_source": "Lamp",
                        "register": "ty",
                        "source_excerpt": "review-dialogue-ch2",
                        "russian_excerpt": "Новая реплика.",
                    }
                ],
                chapter_entities=["Alice", "Lamp", "NewTerm"],
                summary_l0="summary-two-revised",
            )
        return empty_memory(
            terms=[{"source": "Future", "target": "Будущее", "type": "character"}],
            chapter_entities=["Future"],
            summary_l0="summary-three-revised",
        )

    def review_proofread(root):
        number = prompt_chapter_number(root)
        drafts = [
            (node.text or "").replace("Черновик ", "Финал ")
            for node in root.findall("./draft_chapter/target_draft/paragraph")
        ]
        heading = f"Глава {number} (ред.)"
        if number == 2:
            return heading + "\n\n" + " ".join(drafts)
        return heading + "\n\n" + "\n\n".join(drafts)

    snapshots = {}

    def on_proofread(root):
        number = prompt_chapter_number(root)
        row = read_row(paths, "chapters", "WHERE chapter_num = ?", (number,))
        snapshots[number] = {
            "db_final_prose": row["final_prose"],
            "db_translated_heading": row["translated_heading"],
            "disk_txt": paths.output_txt_path("ru").read_text(encoding="utf-8"),
        }

    review_worker = StandaloneReviewWorker(
        paths,
        memory_responder=review_memory,
        proofread_responder=review_proofread,
        on_proofread=on_proofread,
    )
    install_worker(monkeypatch, review_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--review",
                "--editor-model",
                NEW_EDITOR_MODEL,
                "--cheap-model",
                NEW_CHEAP_MODEL,
            ]
        )
        == 0
    )

    for number in (1, 2, 3):
        assert snapshots[number]["db_final_prose"] == old_rows[number]["final_prose"]
        assert snapshots[number]["db_translated_heading"] == f"Глава {number}"
    assert "Глава 1 (ред.)" not in snapshots[1]["disk_txt"]
    assert "Глава 1\n\nЧерновик Hero met Alice." in snapshots[1]["disk_txt"]
    assert "Глава 2\n\nЧерновик Alice found Lamp." in snapshots[2]["disk_txt"]
    assert "Глава 2 (ред.)" not in snapshots[2]["disk_txt"]
    assert "Финал Alice found Lamp." not in snapshots[2]["disk_txt"]

    assert review_worker.draft_models == []
    assert DRAFT_MODEL not in review_worker.models
    assert review_worker.proofread_models == [NEW_EDITOR_MODEL] * 3
    assert review_worker.alignment_models == [NEW_CHEAP_MODEL] * 3
    assert review_worker.memory_models == [NEW_CHEAP_MODEL] * 3
    assert [prompt_chapter_number(root) for root in review_worker.proofread_roots] == [1, 2, 3]

    meta = read_row(paths, "book_meta")
    assert meta["translation_model"] == DRAFT_MODEL
    assert meta["editor_model"] == NEW_EDITOR_MODEL
    assert meta["cheap_model"] == NEW_CHEAP_MODEL
    assert meta["no_review"] == 0
    assert meta["content_version"] == 6
    assert meta["published_version"] == 6
    assert meta["chapters_since_backup"] == 3
    assert meta["run_state"] == "idle"
    assert meta["overrides_sha256"] == store.compute_overrides_sha256(paths.overrides_path)
    calibration = query_rows(
        paths,
        "SELECT model_id, role FROM section_calibration ORDER BY sample_id",
    )
    assert [(row["model_id"], row["role"]) for row in calibration] == [
        (DRAFT_MODEL, "draft")
    ] * 3 + [(NEW_EDITOR_MODEL, "edit")] * 3

    chapter1 = read_row(paths, "chapters", "WHERE chapter_num = 1")
    chapter2 = read_row(paths, "chapters", "WHERE chapter_num = 2")
    chapter3 = read_row(paths, "chapters", "WHERE chapter_num = 3")
    assert json.loads(chapter1["draft_prose"]) == json.loads(old_rows[1]["draft_prose"])
    assert json.loads(chapter1["final_prose"]) == ["Финал Hero met Alice."]
    assert chapter1["translated_heading"] == "Глава 1 (ред.)"
    assert chapter1["summary_l0"] == "summary-one-revised"
    assert json.loads(chapter2["draft_prose"]) == json.loads(old_rows[2]["draft_prose"])
    assert json.loads(chapter2["final_prose"]) == [
        "Финал Alice found Lamp. Финал Hero met Future near Lamp."
    ]
    assert chapter2["translated_heading"] == "Глава 2 (ред.)"
    assert chapter2["summary_l0"] == "summary-two-revised"
    assert chapter2["proofread_status"] == "completed"
    assert chapter2["draft_alignment"] == old_rows[2]["draft_alignment"]
    assert chapter2["final_alignment"] != old_rows[2]["final_alignment"]
    assert json.loads(chapter2["final_alignment"])["alignments"] == [
        {"source_seq": 1, "target_seqs": [1]},
        {"source_seq": 2, "target_seqs": [1]},
    ]
    assert json.loads(chapter3["final_prose"]) == ["Финал Future returned."]
    assert chapter3["translated_heading"] == "Глава 3 (ред.)"
    assert chapter3["summary_l0"] == "summary-three-revised"
    assert {chapter["proofread_status"] for chapter in (chapter1, chapter2, chapter3)} == {
        "completed"
    }

    root1 = next(root for root in review_worker.proofread_roots if prompt_chapter_number(root) == 1)
    root2 = next(root for root in review_worker.proofread_roots if prompt_chapter_number(root) == 2)
    assert root1.findtext("./source_chapter/chapter_heading") == "Chapter 1"
    assert root1.findtext("./draft_chapter/draft_heading") == "Глава 1"
    assert root2.findtext("./source_chapter/chapter_heading") == "Chapter 2"
    assert root2.findtext("./draft_chapter/draft_heading") == "Глава 2"
    assert [node.text for node in root2.findall("./source_chapter/target_source/paragraph")] == [
        "Alice found Lamp.",
        "Hero met Future near Lamp.",
    ]
    assert [node.text for node in root2.findall("./draft_chapter/target_draft/paragraph")] == [
        "Черновик Alice found Lamp.",
        "Черновик Hero met Future near Lamp.",
    ]
    assert root2.findtext("style") == "Новый редакционный стиль."
    entries = {entry.findtext("source"): entry for entry in root2.findall("./glossary/entry")}
    assert entries["Alice"].findtext("target") == "Алиса-правка"
    assert entries["Alice"].findtext("notes") == "override-alice-note"
    assert entries["Lamp"].findtext("target") == "Лампа-правка"
    assert entries["Lamp"].findtext("notes") == "override-lamp-note"
    assert entries["Hero"].findtext("target") == "Герой"
    assert entries["Hero"].findtext("notes") == "hero-prior-note"
    assert entries["Hero"].findtext("gender") == "m"
    assert entries["Hero"].findtext("facts/fact") == "hero-fact-ch1"
    future_entry = entries["Future"]
    assert future_entry.findtext("target") == "Будущее"
    assert future_entry.findtext("type") == "character"
    for tag in (
        "notes",
        "gender",
        "speech",
        "address_rules",
        "facts",
        "canonical_source",
        "canonical_target",
    ):
        assert future_entry.find(tag) is None
    prompt2_xml = ElementTree.tostring(root2, encoding="unicode")
    assert "future-secret-note" not in prompt2_xml
    assert "future-secret-fact" not in prompt2_xml
    assert "old-alice-fact-ch2" not in prompt2_xml

    memory2 = next(root for root in review_worker.memory_roots if prompt_chapter_number(root) == 2)
    assert [node.text for node in memory2.findall("./existing_glossary/term/source")] == [
        "Hero",
        "Alice",
    ]
    assert [node.text for node in memory2.findall("./existing_glossary/alias/source")] == [
        "Old Alias"
    ]
    assert [node.text for node in memory2.findall("./target_paragraphs/paragraph")] == [
        "Финал Alice found Lamp. Финал Hero met Future near Lamp."
    ]

    facts = query_rows(
        paths,
        "SELECT fact_text FROM character_facts WHERE chapter_num = 2 ORDER BY fact_text",
    )
    assert [row["fact_text"] for row in facts] == ["alice-fact-ch2-revised"]
    dialogue = query_rows(
        paths,
        "SELECT russian_excerpt FROM dialogue_records WHERE chapter_num = 2",
    )
    assert [row["russian_excerpt"] for row in dialogue] == ["Новая реплика."]
    glossary = query_rows(paths, "SELECT source, target FROM glossary ORDER BY source")
    glossary_pairs = [(row["source"], row["target"]) for row in glossary]
    assert ("Alice", "Алиса") in glossary_pairs
    assert ("Lamp", "Лампа") in glossary_pairs
    assert ("NewTerm", "Новый термин") in glossary_pairs

    published = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert published == (
        "Глава 1 (ред.)\n\nФинал Hero met Alice.\n\n"
        "Глава 2 (ред.)\n\nФинал Alice found Lamp. Финал Hero met Future near Lamp.\n\n"
        "Глава 3 (ред.)\n\nФинал Future returned.\n"
    )
    glossary_tsv = paths.glossary_path.read_text(encoding="utf-8")
    tsv_lines = glossary_tsv.splitlines()
    assert "Alice\tАлиса-правка\tcharacter\toverride-alice-note" in tsv_lines
    assert "Lamp\tЛампа-правка\titem\toverride-lamp-note" in tsv_lines
    assert any(line.startswith("NewTerm\tНовый термин\tconcept") for line in tsv_lines)
    assert any(line.startswith("Future\tБудущее\tcharacter") for line in tsv_lines)


@pytest.mark.parametrize("failure", ["proofread", "alignment", "memory"])
def test_standalone_review_failure_preserves_published_and_stored_state(
    tmp_path, monkeypatch, failure
):
    case_dir = tmp_path / failure
    case_dir.mkdir()
    book = write_book(case_dir, (("Alice meets Hero.",),), name="fail.txt")
    paths = store.WorkspacePaths.for_book(book)
    memory = empty_memory(
        terms=[
            {"source": "Hero", "target": "Герой", "type": "character"},
            {"source": "Alice", "target": "Алиса", "type": "character"},
        ],
        character_facts=[{"character_source": "Hero", "fact_text": "old hero fact"}],
        dialogue_records=[
            {
                "source_speaker_form": "Hero",
                "source_addressee_form": "Alice",
                "speaker_canonical_source": "Hero",
                "addressee_canonical_source": "Alice",
                "register": "ty",
                "source_excerpt": "Old line.",
                "russian_excerpt": "Старая реплика.",
            }
        ],
        chapter_entities=["Hero", "Alice"],
        summary_l0="old summary",
    )
    initial_worker = StandaloneReviewWorker(paths, memory_responder=lambda root: memory)
    install_worker(monkeypatch, initial_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--translation-model",
                DRAFT_MODEL,
                "--editor-model",
                OLD_EDITOR_MODEL,
                "--cheap-model",
                OLD_CHEAP_MODEL,
                "--no-review",
            ]
        )
        == 0
    )
    chapter_before = dict(read_row(paths, "chapters"))
    meta_before = dict(read_row(paths, "book_meta"))
    memory_before = snapshot_memory(paths)
    txt_before = paths.output_txt_path("ru").read_bytes()
    glossary_before = paths.glossary_path.read_bytes()
    assert chapter_before["final_prose"] is not None
    assert txt_before

    kwargs = {"memory_responder": lambda root: memory}
    if failure == "proofread":
        kwargs["fail_wrong_identity_kinds"] = ("proofread",)
    elif failure == "alignment":
        kwargs["invalid_alignments"] = MAX_STRUCTURAL_ATTEMPTS
    else:
        kwargs["fail_wrong_identity_kinds"] = ("memory",)
    review_worker = StandaloneReviewWorker(paths, **kwargs)
    install_worker(monkeypatch, review_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--review",
                "--editor-model",
                NEW_EDITOR_MODEL,
                "--cheap-model",
                NEW_CHEAP_MODEL,
            ]
        )
        == 1
    )

    chapter_after = dict(read_row(paths, "chapters"))
    for field in (
        "draft_prose",
        "draft_alignment",
        "final_prose",
        "final_alignment",
        "translated_heading",
        "summary_l0",
        "proofread_status",
        "translation_status",
        "needs_regen",
        "origin",
    ):
        assert chapter_after[field] == chapter_before[field]
    assert chapter_after["proofread_status"] == "pending"
    meta_after = dict(read_row(paths, "book_meta"))
    for field in ("content_version", "published_version", "chapters_since_backup"):
        assert meta_after[field] == meta_before[field]
    assert meta_after["run_state"] == "halted"
    assert meta_after["last_error_stage"] == failure
    assert snapshot_memory(paths) == memory_before
    assert paths.output_txt_path("ru").read_bytes() == txt_before
    assert paths.glossary_path.read_bytes() == glossary_before

    exported = export.export_book(paths.book_path)
    assert exported.chapter_count == 1
    assert paths.output_txt_path("ru").read_bytes() == txt_before
    assert read_row(paths, "chapters")["final_prose"] == chapter_before["final_prose"]


def test_standalone_review_memory_replacement_overlaps_without_pk_collisions_and_is_idempotent(
    tmp_path, monkeypatch
):
    book = write_book(
        tmp_path,
        (("Hero and OldPlace.",), ("Hero and Alice.",)),
        name="memory.txt",
    )
    paths = store.WorkspacePaths.for_book(book)

    def initial_memory(root):
        number = prompt_chapter_number(root)
        if number == 1:
            return empty_memory(
                terms=[
                    {
                        "source": "Hero",
                        "target": "Герой",
                        "type": "character",
                        "notes": "hero-first",
                        "gender": "f",
                        "speech": "warm",
                        "address_rules": "ты",
                    },
                    {
                        "source": "Alice",
                        "target": "Алиса",
                        "type": "character",
                        "notes": "alice-first",
                    },
                    {
                        "source": "OldPlace",
                        "target": "Старое место",
                        "type": "place",
                        "notes": "old-place-note",
                    },
                ],
                aliases=[
                    {
                        "source_alias": "Old Alias",
                        "target_alias": "Старый алиас",
                        "canonical_source": "Hero",
                    },
                    {
                        "source_alias": "Dropped Alias",
                        "target_alias": "Удалённый алиас",
                        "canonical_source": "OldPlace",
                    },
                ],
                character_facts=[
                    {"character_source": "Hero", "fact_text": "old-hero-fact"},
                    {"character_source": "OldPlace", "fact_text": "old-place-fact"},
                ],
                dialogue_records=[
                    {
                        "source_speaker_form": "Hero",
                        "source_addressee_form": "Alice",
                        "speaker_canonical_source": "Hero",
                        "addressee_canonical_source": "Alice",
                        "register": "ty",
                        "source_excerpt": "Old line.",
                        "russian_excerpt": "Старая реплика.",
                    }
                ],
                chapter_entities=["Hero", "Alice", "OldPlace"],
                summary_l0="old summary",
            )
        return empty_memory(
            terms=[
                {"source": "Hero", "target": "Герой", "type": "character"},
                {"source": "Alice", "target": "Алиса", "type": "character"},
            ],
            character_facts=[{"character_source": "Hero", "fact_text": "ch2 hero fact"}],
            chapter_entities=["Hero", "Alice"],
            summary_l0="ch2 summary",
        )

    initial_worker = StandaloneReviewWorker(paths, memory_responder=initial_memory)
    install_worker(monkeypatch, initial_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--translation-model",
                DRAFT_MODEL,
                "--editor-model",
                OLD_EDITOR_MODEL,
                "--cheap-model",
                OLD_CHEAP_MODEL,
                "--no-review",
            ]
        )
        == 0
    )
    execute(
        paths,
        "UPDATE chapters SET proofread_status = 'completed' WHERE chapter_num = 2",
    )
    old_alias = query_rows(
        paths,
        "SELECT alias_id FROM glossary_aliases WHERE source_alias = 'Old Alias'",
    )[0]
    meta_before = read_row(paths, "book_meta")
    assert meta_before["chapters_since_backup"] == 2

    review_memory = empty_memory(
        terms=[
            {"source": "Hero", "target": "Герой-новый", "type": "character"},
            {
                "source": "NewPlace",
                "target": "Новое место",
                "type": "place",
                "notes": "new-place-note",
            },
        ],
        aliases=[
            {
                "source_alias": "Old Alias",
                "target_alias": "Старый алиас",
                "canonical_source": "Hero",
            },
            {
                "source_alias": "New Alias",
                "target_alias": "Новый алиас",
                "canonical_source": "NewPlace",
            },
        ],
        character_facts=[
            {"character_source": "Hero", "fact_text": "review-hero-fact"},
            {"character_source": "NewPlace", "fact_text": "review-place-fact"},
        ],
        dialogue_records=[
            {
                "source_speaker_form": "Hero",
                "source_addressee_form": "Alice",
                "speaker_canonical_source": "Hero",
                "addressee_canonical_source": "Alice",
                "register": "vy",
                "title_used": "господин",
                "source_excerpt": "New line.",
                "russian_excerpt": "Новая реплика.",
            }
        ],
        chapter_entities=["Hero", "NewPlace"],
        summary_l0="reviewed summary",
    )

    def review_proofread(root):
        number = prompt_chapter_number(root)
        drafts = [
            (node.text or "").replace("Черновик ", "Финал ")
            for node in root.findall("./draft_chapter/target_draft/paragraph")
        ]
        return f"Глава {number} (ред.)\n\n" + "\n\n".join(drafts)

    def check_reviewed_state():
        chapter1 = read_row(paths, "chapters", "WHERE chapter_num = 1")
        assert chapter1["proofread_status"] == "completed"
        assert json.loads(chapter1["final_prose"]) == ["Финал Hero and OldPlace."]
        assert chapter1["translated_heading"] == "Глава 1 (ред.)"
        assert chapter1["summary_l0"] == "reviewed summary"
        glossary_rows = query_rows(
            paths,
            "SELECT source, target, notes FROM glossary ORDER BY source",
        )
        assert [(row["source"], row["target"]) for row in glossary_rows] == [
            ("Alice", "Алиса"),
            ("Hero", "Герой"),
            ("NewPlace", "Новое место"),
        ]
        hero = next(row for row in glossary_rows if row["source"] == "Hero")
        assert hero["notes"] == "hero-first"
        new_place = next(row for row in glossary_rows if row["source"] == "NewPlace")
        assert new_place["notes"] == "new-place-note"
        conflicts = query_rows(
            paths,
            "SELECT source_term, expected_target, observed_target, reason "
            "FROM glossary_conflicts WHERE chapter_num = 1",
        )
        assert [
            (
                row["source_term"],
                row["expected_target"],
                row["observed_target"],
                row["reason"],
            )
            for row in conflicts
        ] == [("Hero", "Герой", "Герой-новый", "target_mismatch")]
        aliases = query_rows(
            paths,
            "SELECT alias_id, entity_id, source_alias, target_alias, link_chapter_num "
            "FROM glossary_aliases ORDER BY source_alias",
        )
        assert [(row["source_alias"], row["target_alias"]) for row in aliases] == [
            ("New Alias", "Новый алиас"),
            ("Old Alias", "Старый алиас"),
        ]
        assert all(row["entity_id"] is not None for row in aliases)
        assert all(row["link_chapter_num"] == 1 for row in aliases)
        old_alias_row = next(row for row in aliases if row["source_alias"] == "Old Alias")
        assert old_alias_row["alias_id"] == old_alias["alias_id"]
        facts1 = query_rows(
            paths,
            "SELECT fact_text FROM character_facts WHERE chapter_num = 1 ORDER BY fact_text",
        )
        assert [row["fact_text"] for row in facts1] == [
            "review-hero-fact",
            "review-place-fact",
        ]
        facts2 = query_rows(
            paths,
            "SELECT fact_text FROM character_facts WHERE chapter_num = 2",
        )
        assert [row["fact_text"] for row in facts2] == ["ch2 hero fact"]
        dialogue = query_rows(
            paths,
            "SELECT source_excerpt, russian_excerpt, register, title_used "
            "FROM dialogue_records WHERE chapter_num = 1",
        )
        assert [
            (
                row["source_excerpt"],
                row["russian_excerpt"],
                row["register"],
                row["title_used"],
            )
            for row in dialogue
        ] == [("New line.", "Новая реплика.", "vy", "господин")]
        total_dialogue = query_rows(paths, "SELECT COUNT(*) AS n FROM dialogue_records")[0]["n"]
        assert total_dialogue == 1
        entities = query_rows(
            paths,
            "SELECT g.source FROM chapter_entities ce "
            "JOIN glossary g ON g.entity_id = ce.entity_id "
            "WHERE ce.chapter_num = 1 ORDER BY g.source",
        )
        assert [row["source"] for row in entities] == ["Alice", "Hero", "NewPlace"]
        entities2 = query_rows(
            paths,
            "SELECT g.source FROM chapter_entities ce "
            "JOIN glossary g ON g.entity_id = ce.entity_id "
            "WHERE ce.chapter_num = 2 ORDER BY g.source",
        )
        assert [row["source"] for row in entities2] == ["Alice", "Hero"]
        return [(row["alias_id"], row["source_alias"], row["target_alias"]) for row in aliases]

    review_worker = StandaloneReviewWorker(
        paths,
        memory_responder=lambda root: review_memory,
        proofread_responder=review_proofread,
    )
    install_worker(monkeypatch, review_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--review",
                "--editor-model",
                NEW_EDITOR_MODEL,
                "--cheap-model",
                NEW_CHEAP_MODEL,
            ]
        )
        == 0
    )
    assert [prompt_chapter_number(root) for root in review_worker.proofread_roots] == [1]
    assert review_worker.draft_models == []
    alias_snapshot = check_reviewed_state()
    meta = read_row(paths, "book_meta")
    assert meta["content_version"] == 3
    assert meta["chapters_since_backup"] == 2
    assert meta["no_review"] == 0

    execute(paths, "UPDATE chapters SET proofread_status = 'pending' WHERE chapter_num = 1")
    second_worker = StandaloneReviewWorker(
        paths,
        memory_responder=lambda root: review_memory,
        proofread_responder=review_proofread,
    )
    install_worker(monkeypatch, second_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--review",
                "--editor-model",
                NEW_EDITOR_MODEL,
                "--cheap-model",
                NEW_CHEAP_MODEL,
            ]
        )
        == 0
    )
    assert [prompt_chapter_number(root) for root in second_worker.proofread_roots] == [1]
    assert check_reviewed_state() == alias_snapshot
    meta_after = read_row(paths, "book_meta")
    assert meta_after["content_version"] == 4
    assert meta_after["chapters_since_backup"] == 2


def test_standalone_review_without_chapters_selects_only_unreviewed_generated_and_noop_clean_exit(
    tmp_path, monkeypatch, capsys
):
    book = write_book(
        tmp_path,
        (
            ("Seed one.",),
            ("Done two.",),
            ("Exempt three.",),
            ("Pending four.",),
            ("Pending five.",),
        ),
        name="multi.txt",
    )
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=DRAFT_MODEL,
        editor_model=OLD_EDITOR_MODEL,
        cheap_model=OLD_CHEAP_MODEL,
        no_review=False,
    )
    paths = store.WorkspacePaths.for_book(book)
    alignment = alignment_json(1)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        rows = (
            (
                1,
                "seed",
                "translated",
                "exempt",
                '["Сидим."]',
                '["Сид 1."]',
                "Seed 1",
                "seed summary",
            ),
            (
                2,
                "generated",
                "translated",
                "completed",
                '["Черновик 2."]',
                '["Готово 2."]',
                "Глава 2",
                "completed summary",
            ),
            (
                3,
                "generated",
                "translated",
                "exempt",
                '["Черновик 3."]',
                '["Освобождено 3."]',
                "Глава 3",
                "exempt summary",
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
                    alignment,
                    final_prose,
                    alignment,
                    heading,
                    summary,
                    chapter_num,
                ),
            )
        conn.execute(
            "UPDATE book_meta SET content_version = 3, published_version = 3, "
            "chapters_since_backup = 3 WHERE id = 1"
        )

    def pending_memory(root):
        number = prompt_chapter_number(root)
        names = {4: ("Four", "Четыре"), 5: ("Five", "Пять")}
        source, target = names[number]
        return empty_memory(
            terms=[{"source": source, "target": target, "type": "other"}],
            chapter_entities=[source],
            summary_l0=f"summary {number}",
        )

    initial_worker = StandaloneReviewWorker(paths, memory_responder=pending_memory)
    install_worker(monkeypatch, initial_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--no-review",
                "--translation-model",
                DRAFT_MODEL,
                "--editor-model",
                OLD_EDITOR_MODEL,
                "--cheap-model",
                OLD_CHEAP_MODEL,
            ]
        )
        == 0
    )
    assert [prompt_chapter_number(root) for root in initial_worker.draft_roots] == [4, 5]
    assert initial_worker.proofread_models == []
    meta_before = read_row(paths, "book_meta")
    assert meta_before["no_review"] == 1
    assert meta_before["content_version"] == 5
    assert meta_before["published_version"] == 5
    assert meta_before["chapters_since_backup"] == 5
    rows_before = {
        number: dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (number,)))
        for number in (1, 2, 3)
    }

    def scoped_rows():
        scoped = {}
        for table in (
            "character_facts",
            "dialogue_records",
            "chapter_entities",
            "glossary_conflicts",
            "review_queue",
        ):
            rows = query_rows(
                paths,
                f"SELECT * FROM {table} WHERE chapter_num IN (1, 2, 3) ORDER BY 1",
            )
            scoped[table] = [tuple(row) for row in rows]
        return scoped

    scoped_before = scoped_rows()

    def review_memory(root):
        number = prompt_chapter_number(root)
        names = {4: ("Four", "Четыре"), 5: ("Five", "Пять")}
        source, target = names[number]
        return empty_memory(
            terms=[{"source": source, "target": target, "type": "other"}],
            chapter_entities=[source],
            summary_l0=f"summary {number} revised",
        )

    def review_proofread(root):
        number = prompt_chapter_number(root)
        drafts = [
            (node.text or "").replace("Черновик ", "Финал ")
            for node in root.findall("./draft_chapter/target_draft/paragraph")
        ]
        return f"Глава {number} (ред.)\n\n" + "\n\n".join(drafts)

    review_worker = StandaloneReviewWorker(
        paths,
        memory_responder=review_memory,
        proofread_responder=review_proofread,
    )
    install_worker(monkeypatch, review_worker)
    assert (
        main(
            [
                "translate",
                str(book),
                "--review",
                "--editor-model",
                NEW_EDITOR_MODEL,
                "--cheap-model",
                NEW_CHEAP_MODEL,
            ]
        )
        == 0
    )
    assert [prompt_chapter_number(root) for root in review_worker.proofread_roots] == [4, 5]
    assert review_worker.draft_models == []
    assert DRAFT_MODEL not in review_worker.models
    assert review_worker.proofread_models == [NEW_EDITOR_MODEL, NEW_EDITOR_MODEL]
    assert review_worker.alignment_models == [NEW_CHEAP_MODEL, NEW_CHEAP_MODEL]
    assert review_worker.memory_models == [NEW_CHEAP_MODEL, NEW_CHEAP_MODEL]

    for number in (1, 2, 3):
        assert (
            dict(read_row(paths, "chapters", "WHERE chapter_num = ?", (number,)))
            == rows_before[number]
        )
    assert scoped_rows() == scoped_before
    chapter4 = read_row(paths, "chapters", "WHERE chapter_num = 4")
    chapter5 = read_row(paths, "chapters", "WHERE chapter_num = 5")
    assert json.loads(chapter4["final_prose"]) == ["Финал Pending four."]
    assert chapter4["translated_heading"] == "Глава 4 (ред.)"
    assert chapter4["summary_l0"] == "summary 4 revised"
    assert chapter4["proofread_status"] == "completed"
    assert json.loads(chapter5["final_prose"]) == ["Финал Pending five."]
    assert chapter5["translated_heading"] == "Глава 5 (ред.)"
    assert chapter5["summary_l0"] == "summary 5 revised"
    assert chapter5["proofread_status"] == "completed"
    for number in (4, 5):
        assert (
            read_row(paths, "chapters", "WHERE chapter_num = ?", (number,))["draft_prose"]
            is not None
        )
    meta = read_row(paths, "book_meta")
    assert meta["no_review"] == 0
    assert meta["editor_model"] == NEW_EDITOR_MODEL
    assert meta["cheap_model"] == NEW_CHEAP_MODEL
    assert meta["content_version"] == 7
    assert meta["published_version"] == 7
    assert meta["chapters_since_backup"] == 5
    assert meta["run_state"] == "idle"
    published = paths.output_txt_path("ru").read_text(encoding="utf-8")
    assert published == (
        "Seed 1\n\nСид 1.\n\n"
        "Глава 2\n\nГотово 2.\n\n"
        "Глава 3\n\nОсвобождено 3.\n\n"
        "Глава 4 (ред.)\n\nФинал Pending four.\n\n"
        "Глава 5 (ред.)\n\nФинал Pending five.\n"
    )
    glossary_tsv = paths.glossary_path.read_text(encoding="utf-8")
    assert "Four\tЧетыре\tother\t" in glossary_tsv
    assert "Five\tПять\tother\t" in glossary_tsv

    txt_before_idle = paths.output_txt_path("ru").read_bytes()
    glossary_before_idle = paths.glossary_path.read_bytes()
    meta_before_idle = dict(read_row(paths, "book_meta"))
    idle_worker = StandaloneReviewWorker(paths)
    install_worker(monkeypatch, idle_worker)
    assert main(["translate", str(book), "--review"]) == 0
    assert idle_worker.models == []
    assert idle_worker.draft_roots == []
    assert idle_worker.proofread_roots == []
    assert idle_worker.alignment_roots == []
    assert idle_worker.memory_roots == []
    assert paths.output_txt_path("ru").read_bytes() == txt_before_idle
    assert paths.glossary_path.read_bytes() == glossary_before_idle
    meta_idle = read_row(paths, "book_meta")
    assert meta_idle["no_review"] == 0
    assert meta_idle["run_state"] == "idle"
    assert meta_idle["content_version"] == meta_before_idle["content_version"]
    assert meta_idle["published_version"] == meta_before_idle["published_version"]
    assert meta_idle["chapters_since_backup"] == meta_before_idle["chapters_since_backup"]
    captured = capsys.readouterr()
    assert "Translated 0 chapters" in captured.out
