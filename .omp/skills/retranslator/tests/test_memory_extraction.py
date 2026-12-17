import json
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

import pytest

from retranslator import export, glossary, store
from retranslator.contracts import (
    MemoryAlias,
    MemoryCharacterFact,
    MemoryDialogueRecord,
    MemoryOut,
    MemoryTerm,
)
from retranslator.memory import (
    SectionMemorySlice,
    build_memory_user_payload,
    extract_chapter_memory,
    merge_section_memories,
)
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book
from retranslator.runner import RunnerHaltError, run_translation, translate_chapter
from retranslator.translation import SourceParagraph

MODEL = "opencode-go/deepseek-v4.1-flash:high"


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


def empty_memory():
    return {
        "terms": [],
        "aliases": [],
        "character_facts": [],
        "dialogue_records": [],
        "chapter_entities": [],
        "summary_l0": "",
    }


class RecordingWorker:
    def __init__(
        self,
        *,
        draft_texts=None,
        memory_data=None,
        memory_responder=None,
        memory_truncations=0,
    ):
        self.draft_texts = iter(draft_texts) if draft_texts is not None else None
        self.memory_data = list(memory_data) if memory_data is not None else None
        self.memory_responder = memory_responder
        self.memory_truncations = memory_truncations
        self.payloads = []
        self.draft_payloads = []
        self.memory_payloads = []
        self.alignment_payloads = []
        self.prompts = []
        self.models = []
        self.draft_calls = 0
        self.alignment_calls = 0
        self.memory_calls = 0

    def __call__(self, argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"])
        self.payloads.append(root)
        model_selector = argv[argv.index("--model") + 1]
        self.models.append(model_selector)
        self.prompts.append(
            Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        )
        provider, _, model_part = model_selector.partition("/")
        model_name = model_part.split(":", 1)[0]
        if root.tag == "memory_request":
            self.memory_calls += 1
            self.memory_payloads.append(root)
            if self.memory_truncations > 0:
                self.memory_truncations -= 1
                output = stream(
                    "",
                    provider=provider,
                    model=model_name,
                    stop_reason="length",
                )
                return subprocess.CompletedProcess(argv, 0, output, b"")
            if self.memory_responder is not None:
                data = self.memory_responder(root)
            elif self.memory_data is not None:
                data = self.memory_data.pop(0)
            else:
                data = empty_memory()
            output = stream("", data=data, provider=provider, model=model_name)
            return subprocess.CompletedProcess(argv, 0, output, b"")
        if root.tag == "alignment_request":
            self.alignment_calls += 1
            self.alignment_payloads.append(root)
            source = root.findall("./source_paragraphs/paragraph")
            target = root.findall("./target_paragraphs/paragraph")
            rows = [
                {"source_seq": index, "target_seqs": [min(index, len(target))]}
                for index in range(1, len(source) + 1)
            ]
            output = stream(
                "",
                data={"alignments": rows, "missing_source_quotes": []},
                provider=provider,
                model=model_name,
            )
            return subprocess.CompletedProcess(argv, 0, output, b"")
        self.draft_calls += 1
        self.draft_payloads.append(root)
        source = root.findall("./source/paragraph")
        if self.draft_texts is not None:
            text = next(self.draft_texts)
        else:
            text = "\n\n".join("Перевод " + (item.text or "") for item in source)
        if root.find("./source/chapter_heading") is not None:
            text = "<chapter_heading>Глава</chapter_heading>\n\n" + text
        output = stream(text, provider=provider, model=model_name)
        return subprocess.CompletedProcess(argv, 0, output, b"")


def make_book(tmp_path, chapters, *, target_lang="ru", no_review=False):
    book = tmp_path / "novel.txt"
    book.write_text(
        "\n\n".join(
            f"Chapter {number}\n\n" + "\n\n".join(paragraphs)
            for number, paragraphs in enumerate(chapters, 1)
        ),
        encoding="utf-8",
    )
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=MODEL,
        cheap_model=MODEL,
        target_lang=target_lang,
        no_review=no_review,
    )
    return store.WorkspacePaths.for_book(book)


def create_workspace(tmp_path, chapter_paragraphs, *, target_lang="ru"):
    book = tmp_path / "novel.txt"
    book.write_text("placeholder", encoding="utf-8")
    paths = store.WorkspacePaths.for_book(book)
    paths.ensure_workspace_dir()
    with closing(store.open_writer(paths.db_path)) as conn:
        store.init_schema(conn)
        with store.write_transaction(conn):
            conn.execute(
                "INSERT INTO book_meta (id, target_lang, translation_model, cheap_model) "
                "VALUES (1, ?, ?, ?)",
                (target_lang, MODEL, MODEL),
            )
            for chapter_num in sorted(chapter_paragraphs):
                conn.execute(
                    "INSERT INTO chapters (chapter_num, original_heading) VALUES (?, ?)",
                    (chapter_num, f"Chapter {chapter_num}"),
                )
                for seq, text in enumerate(chapter_paragraphs[chapter_num], 1):
                    conn.execute(
                        "INSERT INTO source_paragraphs "
                        "(chapter_num, seq, text, is_scene_break) VALUES (?, ?, ?, 0)",
                        (chapter_num, seq, text),
                    )
    return paths


def run_chapter(
    paths,
    chapter_num,
    worker,
    *,
    no_review=True,
    sections=None,
    memory_input_budget=None,
    target_lang="ru",
):
    kwargs = {}
    if sections is not None:
        kwargs["sections"] = sections
    if memory_input_budget is not None:
        kwargs["memory_input_budget"] = memory_input_budget
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        return translate_chapter(
            paths,
            chapter_num=chapter_num,
            client=client,
            translation_model=MODEL,
            cheap_model=MODEL,
            target_lang=target_lang,
            no_review=no_review,
            **kwargs,
        )


def query_rows(paths, sql, params=()):
    with closing(store.open_readonly(paths.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(sql, params).fetchall()


def read_glossary_tsv(path):
    rows = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line:
            cells = line.split("\t")
            rows[cells[0]] = cells[1:]
    return rows


def review_rows(paths, chapter_num=None):
    if chapter_num is None:
        return query_rows(
            paths,
            "SELECT chapter_num, issue_type, severity, source_stage, status, reason "
            "FROM review_queue ORDER BY issue_id",
        )
    return query_rows(
        paths,
        "SELECT chapter_num, issue_type, severity, source_stage, status, reason "
        "FROM review_queue WHERE chapter_num = ? ORDER BY issue_id",
        (chapter_num,),
    )


def runner_log_records(paths):
    log_path = paths.logs_dir / "runner.log"
    if not log_path.exists():
        return []
    return [
        json.loads(line)
        for line in log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_build_memory_user_payload_xml_structure():
    payload = build_memory_user_payload(
        chapter_num=7,
        target_lang="ru",
        source_paragraphs=[SourceParagraph(1, "Alice <src> & Co", False)],
        target_paragraphs=["Алиса <цель> & Ко"],
        existing_terms=[("Alice", "Алиса", "character")],
        existing_aliases=[("Ali", "Эли")],
    )
    root = ElementTree.fromstring(payload)

    assert root.tag == "memory_request"
    assert [child.tag for child in root] == [
        "chapter_number",
        "target_language",
        "existing_glossary",
        "source_paragraphs",
        "target_paragraphs",
    ]
    assert root.findtext("chapter_number") == "7"
    assert root.findtext("target_language") == "ru"
    assert root.findtext("existing_glossary/term/source") == "Alice"
    assert root.findtext("existing_glossary/term/target") == "Алиса"
    assert root.findtext("existing_glossary/term/type") == "character"
    assert root.findtext("existing_glossary/alias/source") == "Ali"
    assert root.findtext("existing_glossary/alias/target") == "Эли"
    assert root.find("source_paragraphs/paragraph").attrib == {"seq": "1"}
    assert root.findtext("source_paragraphs/paragraph") == "Alice <src> & Co"
    assert root.find("target_paragraphs/paragraph").attrib == {"seq": "1"}
    assert root.findtext("target_paragraphs/paragraph") == "Алиса <цель> & Ко"

    plain = ElementTree.fromstring(
        build_memory_user_payload(
            chapter_num=1,
            target_lang="de",
            source_paragraphs=[],
            target_paragraphs=[],
        )
    )
    assert plain.find("existing_glossary") is None


def test_extract_chapter_memory_happy_path_returns_structured_memory():
    data = {
        "terms": [
            {
                "source": "Alice",
                "target": "Алиса",
                "type": "character",
                "notes": "main hero",
                "gender": "f",
            }
        ],
        "aliases": [{"source_alias": "Ali", "target_alias": "Эли", "canonical_source": "Alice"}],
        "character_facts": [{"character_source": "Alice", "fact_text": "Alice is brave."}],
        "dialogue_records": [
            {
                "source_speaker_form": "Alice",
                "source_addressee_form": "Bob",
                "speaker_canonical_source": "Alice",
                "register": "ty",
                "title_used": None,
                "source_excerpt": "Hello, Bob.",
                "russian_excerpt": "Привет, Боб.",
            }
        ],
        "chapter_entities": ["Alice"],
        "summary_l0": "Alice greets Bob.",
    }
    worker = RecordingWorker(memory_data=[data])
    with OmpClient(subprocess_runner=worker) as client:
        result = extract_chapter_memory(
            client=client,
            model_selector="provider/cheap-model:low",
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=[SourceParagraph(1, "Alice met Bob.", False)],
            target_paragraphs=["Алиса встретила Боба."],
            existing_terms=[("Alice", "Алиса", "character")],
            existing_aliases=[("Ali", "Эли")],
        )

    assert result == MemoryOut.model_validate(data)
    assert worker.memory_calls == 1
    assert worker.alignment_calls == 0
    assert worker.models == ["provider/cheap-model:low"]
    assert "MemoryOut" in worker.prompts[0]
    payload = worker.memory_payloads[0]
    assert payload.findtext("chapter_number") == "3"
    assert payload.findtext("existing_glossary/term/source") == "Alice"
    assert payload.findtext("source_paragraphs/paragraph") == "Alice met Bob."
    assert payload.findtext("target_paragraphs/paragraph") == "Алиса встретила Боба."


def test_extract_chapter_memory_falls_back_to_sections_on_input_budget_overflow():
    source = [
        SourceParagraph(1, "alpha", False),
        SourceParagraph(2, "beta", False),
    ]
    target = ["альфа", "бета"]
    slices = [
        SectionMemorySlice((source[0],), (target[0],)),
        SectionMemorySlice((source[1],), (target[1],)),
    ]

    def responder(root):
        texts = [node.text for node in root.findall("./source_paragraphs/paragraph")]
        if texts == ["alpha"]:
            return {
                "terms": [{"source": "Alpha", "target": "Альфа", "type": "character"}],
                "summary_l0": "One.",
            }
        return {
            "terms": [
                {
                    "source": "Alpha",
                    "target": "Другое",
                    "notes": "note",
                    "gender": "f",
                }
            ],
            "summary_l0": "One.",
        }

    worker = RecordingWorker(memory_responder=responder)
    fallbacks = []
    with OmpClient(subprocess_runner=worker) as client:
        result = extract_chapter_memory(
            client=client,
            model_selector="provider/cheap-model:low",
            chapter_num=1,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            section_slices=slices,
            input_budget=1,
            on_overflow_fallback=fallbacks.append,
        )

    assert len(fallbacks) == 1
    assert fallbacks[0].used_fallback is True
    assert fallbacks[0].fallback_reason == "input_budget"
    assert fallbacks[0].section_count == 2
    assert worker.memory_calls == 2
    assert all(
        len(payload.findall("./source_paragraphs/paragraph")) == 1
        for payload in worker.memory_payloads
    )
    assert result.terms == [
        MemoryTerm(
            source="Alpha",
            target="Альфа",
            type="character",
            notes="note",
            gender="f",
        )
    ]
    assert result.summary_l0 == "One."


def test_extract_chapter_memory_falls_back_to_sections_on_truncation():
    source = [
        SourceParagraph(1, "alpha", False),
        SourceParagraph(2, "beta", False),
    ]
    target = ["альфа", "бета"]
    slices = [
        SectionMemorySlice((source[0],), (target[0],)),
        SectionMemorySlice((source[1],), (target[1],)),
    ]

    def responder(root):
        texts = [node.text for node in root.findall("./source_paragraphs/paragraph")]
        if texts == ["alpha"]:
            return {
                "terms": [{"source": "Alpha", "target": "Альфа", "type": "character"}],
                "summary_l0": "Alpha.",
            }
        return {
            "terms": [{"source": "Beta", "target": "Бета", "type": "character"}],
            "summary_l0": "Beta.",
        }

    worker = RecordingWorker(memory_truncations=1, memory_responder=responder)
    fallbacks = []
    with OmpClient(subprocess_runner=worker) as client:
        result = extract_chapter_memory(
            client=client,
            model_selector="provider/cheap-model:low",
            chapter_num=1,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            section_slices=slices,
            input_budget=100_000,
            on_overflow_fallback=fallbacks.append,
        )

    assert worker.memory_calls == 3
    assert len(worker.memory_payloads[0].findall("./source_paragraphs/paragraph")) == 2
    assert len(fallbacks) == 1
    assert fallbacks[0].used_fallback is True
    assert fallbacks[0].fallback_reason == "truncation"
    assert fallbacks[0].section_count == 2
    assert [term.source for term in result.terms] == ["Alpha", "Beta"]
    assert result.summary_l0 == "Alpha. Beta."


def test_merge_section_memories_is_deterministic_and_deduplicates():
    first = MemoryOut(
        terms=[
            MemoryTerm(
                source="Alice",
                target="Алиса",
                type="character",
                notes=None,
                gender="",
            )
        ],
        aliases=[
            MemoryAlias(source_alias="Ali", target_alias="Эли"),
            MemoryAlias(
                source_alias="Bobby",
                target_alias="Бобби",
                canonical_source="Bob",
            ),
        ],
        character_facts=[
            MemoryCharacterFact(character_source="Alice", fact_text="Alice is brave.")
        ],
        dialogue_records=[
            MemoryDialogueRecord(
                source_speaker_form="Alice",
                source_addressee_form="Bob",
                speaker_canonical_source="Alice",
                addressee_canonical_source="Bob",
                register="ty",
                title_used="Sir",
                source_excerpt="Hello  Bob",
                russian_excerpt="Привет,  Боб",
            )
        ],
        chapter_entities=["Alice", "Bob"],
        summary_l0="  First summary.  ",
    )
    second = MemoryOut(
        terms=[
            MemoryTerm(
                source=" alice ",
                target="Элис",
                type="other",
                notes="Hero",
                gender="f",
                speech="warm",
                address_rules="ты",
            )
        ],
        aliases=[
            MemoryAlias(
                source_alias="ali",
                target_alias="Другое",
                canonical_source="Alice",
            ),
            MemoryAlias(
                source_alias="Bobby",
                target_alias="Другое",
                canonical_source="Other",
            ),
        ],
        character_facts=[
            MemoryCharacterFact(
                character_source="ALICE",
                fact_text="  Alice   is brave. ",
            ),
            MemoryCharacterFact(
                character_source="Alice",
                fact_text="Alice has a sword.",
            ),
        ],
        dialogue_records=[
            MemoryDialogueRecord(
                source_speaker_form="alice",
                source_addressee_form="BOB",
                register="ty",
                title_used=" sir ",
                source_excerpt="Hello Bob",
                russian_excerpt="Привет, Боб",
            ),
            MemoryDialogueRecord(
                source_speaker_form="Alice",
                source_addressee_form="Bob",
                register="vy",
                source_excerpt="Hello",
                russian_excerpt="Здравствуйте",
            ),
        ],
        chapter_entities=["alice", "Carol"],
        summary_l0="First summary.",
    )
    third = MemoryOut(
        terms=[
            MemoryTerm(
                source="ALICE",
                target="Ещё",
                type="place",
                notes="Other note",
                gender="m",
                address_rules="formal",
            )
        ],
        aliases=[
            MemoryAlias(
                source_alias="Ali",
                target_alias="Ещё",
                canonical_source="Someone",
            )
        ],
        character_facts=[
            MemoryCharacterFact(
                character_source="Alice",
                fact_text="Alice has a sword.",
            )
        ],
        chapter_entities=["CAROL"],
        summary_l0="Second summary.",
    )

    merged = merge_section_memories([first, second, third])
    repeated = merge_section_memories([first, second, third])

    assert merged == repeated
    assert len(merged.terms) == 1
    term = merged.terms[0]
    assert term.source == "Alice"
    assert term.target == "Алиса"
    assert term.type == "character"
    assert term.notes == "Hero"
    assert term.gender == "f"
    assert term.speech == "warm"
    assert term.address_rules == "ты"

    aliases = {alias.source_alias: alias for alias in merged.aliases}
    assert list(aliases) == ["Ali", "Bobby"]
    assert aliases["Ali"].target_alias == "Эли"
    assert aliases["Ali"].canonical_source == "Alice"
    assert aliases["Bobby"].target_alias == "Бобби"
    assert aliases["Bobby"].canonical_source == "Bob"

    assert [(fact.character_source, fact.fact_text) for fact in merged.character_facts] == [
        ("Alice", "Alice is brave."),
        ("Alice", "Alice has a sword."),
    ]
    assert [record.register for record in merged.dialogue_records] == ["ty", "vy"]
    assert merged.dialogue_records[0].source_excerpt == "Hello  Bob"
    assert merged.chapter_entities == ["Alice", "Bob", "Carol"]
    assert merged.summary_l0 == "First summary. Second summary."


def test_prompt_xml_orders_all_lanes_end_to_end(tmp_path):
    paths = make_book(tmp_path, [("Prior paragraph.",), ("Alice met Bob.", "Alice left.")])
    paths.style_path.write_text("Keep the tone spare.", encoding="utf-8")
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE book_meta SET title = 'Story', author = 'Writer', "
            "source_lang = 'en', target_lang = 'ru' WHERE id = 1"
        )
        cursor = conn.execute(
            "INSERT INTO glossary "
            "(type, source, target, notes, gender, speech, address_rules, "
            "first_seen_chapter, last_seen_chapter, occurrences, origin, origin_chapter_num) "
            "VALUES ('character', 'Alice', 'Алиса', 'archivist', 'f', 'warm', 'ты', "
            "1, 1, 1, 'seed', NULL)"
        )
        alice_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO chapter_entities (chapter_num, entity_id) VALUES (1, ?)",
            (alice_id,),
        )
        conn.execute(
            "INSERT INTO character_facts (entity_id, chapter_num, fact_text, origin) "
            "VALUES (?, 1, 'Alice keeps a key.', 'seed')",
            (alice_id,),
        )
        conn.execute(
            "INSERT INTO dialogue_records "
            "(chapter_num, source_speaker_form, source_addressee_form, "
            "speaker_entity_id, addressee_entity_id, register, title_used, "
            "source_excerpt, russian_excerpt, origin) "
            "VALUES (1, 'Alice', 'Bob', ?, NULL, 'vy', 'Herr', "
            "'Alice said hello.', 'Алиса поздоровалась.', 'seed')",
            (alice_id,),
        )
        conn.execute(
            "UPDATE chapters SET translated_heading = 'Глава 1', final_prose = ?, "
            "summary_l0 = 'Alice met Bob.', translation_status = 'translated', "
            "proofread_status = 'completed' WHERE chapter_num = 1",
            (json.dumps(["Ночь опустилась."], ensure_ascii=False),),
        )

    worker = RecordingWorker()
    sections = [
        [SourceParagraph(1, "Alice met Bob.", False)],
        [SourceParagraph(2, "Alice left.", False)],
    ]
    run_chapter(paths, 2, worker, sections=sections)

    assert len(worker.draft_payloads) == 2
    root = worker.draft_payloads[1]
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
    assert root.findtext("book/title") == "Story"
    assert root.findtext("book/author") == "Writer"
    assert root.findtext("book/source_language") == "en"
    assert root.findtext("book/target_language") == "ru"
    assert root.findtext("book/chapter_number") == "2"
    assert root.findtext("style") == "Keep the tone spare."
    assert root.findtext("glossary/entry/source") == "Alice"
    assert root.findtext("glossary/entry/target") == "Алиса"
    assert root.findtext("glossary/entry/type") == "character"
    assert root.findtext("glossary/entry/notes") == "archivist"
    assert root.findtext("glossary/entry/gender") == "f"
    assert root.findtext("glossary/entry/speech") == "warm"
    assert root.findtext("glossary/entry/address_rules") == "ты"
    assert root.findtext("glossary/entry/facts/fact") == "Alice keeps a key."
    for tag in ("history", "earlier_dialogue", "previous_translation", "preceding_draft"):
        assert root.find(tag).attrib == {"usage": "reference-only"}
    assert root.findtext("history/chapter") == "Alice met Bob."
    assert root.find("history/chapter").attrib["num"] == "1"
    assert root.findtext("earlier_dialogue/record/header") == "Alice → Bob [vy; Herr]"
    assert root.findtext("previous_translation/paragraph") == "Ночь опустилась."
    assert root.findtext("preceding_draft/paragraph") == "Перевод Alice met Bob."
    assert root.findtext("source/paragraph") == "Alice left."


def test_out_of_order_backfill_withholds_future_identity_and_stops_lanes(tmp_path):
    chapter_map = {
        78: ("Earlier chapter.",),
        79: ("Pending chapter.",),
        80: ("The Witch walked into the hall.",),
    }
    for chapter_num in range(101, 151):
        chapter_map[chapter_num] = (f"Future chapter {chapter_num}.",)
    paths = create_workspace(tmp_path, chapter_map)

    with closing(store.open_writer(paths.db_path)) as conn:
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
            with store.write_transaction(conn):
                glossary.apply_chapter_memory_replacement(
                    conn,
                    chapter_num=chapter_num,
                    memory=memory,
                )
        with store.write_transaction(conn):
            conn.execute(
                "UPDATE chapters SET final_prose = ?, translated_heading = ?, summary_l0 = ? "
                "WHERE chapter_num = 78",
                (
                    json.dumps(["Ранний финал."], ensure_ascii=False),
                    "Глава 78",
                    "Chapter 78 summary.",
                ),
            )

    worker = RecordingWorker()
    run_chapter(paths, 80, worker)

    assert len(worker.draft_payloads) == 1
    draft_root = worker.draft_payloads[0]
    assert draft_root.find("history") is None
    assert draft_root.find("previous_translation") is None
    assert draft_root.find("earlier_dialogue") is None
    entries = draft_root.findall("./glossary/entry")
    assert [entry.findtext("source") for entry in entries] == ["The Witch"]
    entry = entries[0]
    assert entry.findtext("target") == "Ведьма"
    assert entry.findtext("type") == "other"
    for tag in (
        "canonical_source",
        "canonical_target",
        "notes",
        "gender",
        "speech",
        "address_rules",
        "facts",
    ):
        assert entry.find(tag) is None
    assert "Morgana" not in ElementTree.tostring(draft_root, encoding="unicode")

    memory_root = worker.memory_payloads[0]
    term_sources = [node.text for node in memory_root.findall("./existing_glossary/term/source")]
    assert "Morgana" not in term_sources
    alias_sources = [node.text for node in memory_root.findall("./existing_glossary/alias/source")]
    assert "The Witch" in alias_sources


def test_overrides_and_style_reload_before_each_chapter_and_on_export(tmp_path):
    paths = make_book(tmp_path, [("Alice met OverrideOnly.",), ("Alice returned.",)])
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "INSERT INTO glossary "
            "(type, source, target, notes, origin) "
            "VALUES ('character', 'Alice', 'Алиса', 'db note', 'seed')"
        )
    paths.style_path.write_text("Style one.", encoding="utf-8")
    paths.overrides_path.write_text(
        "Alice\tАлиса-диск\tcharacter\toverride note\nOverrideOnly\tТолько\tconcept\tnew\n",
        encoding="utf-8",
    )

    first_worker = RecordingWorker()
    run_chapter(paths, 1, first_worker)

    first_root = first_worker.draft_payloads[0]
    assert first_root.findtext("style") == "Style one."
    first_entries = {
        entry.findtext("source"): entry for entry in first_root.findall("./glossary/entry")
    }
    assert first_entries["Alice"].findtext("target") == "Алиса-диск"
    assert first_entries["Alice"].findtext("notes") == "override note"
    assert first_entries["OverrideOnly"].findtext("target") == "Только"
    assert first_entries["OverrideOnly"].findtext("type") == "concept"
    assert first_entries["OverrideOnly"].findtext("notes") == "new"

    db_rows = query_rows(paths, "SELECT source, target, type, notes FROM glossary ORDER BY source")
    assert [tuple(row) for row in db_rows] == [("Alice", "Алиса", "character", "db note")]
    for table in ("glossary", "glossary_aliases"):
        columns = [row[1] for row in query_rows(paths, f"PRAGMA table_info({table})")]
        assert not any(column.startswith("base_") or column == "inactive" for column in columns)

    first_tsv = read_glossary_tsv(paths.glossary_path)
    assert first_tsv["Alice"][0] == "Алиса-диск"
    assert first_tsv["OverrideOnly"][:2] == ["Только", "concept"]

    paths.style_path.write_text("Style two.", encoding="utf-8")
    paths.overrides_path.unlink()
    second_worker = RecordingWorker()
    run_chapter(paths, 2, second_worker)

    second_root = second_worker.draft_payloads[0]
    assert second_root.findtext("style") == "Style two."
    second_entries = {
        entry.findtext("source"): entry for entry in second_root.findall("./glossary/entry")
    }
    assert list(second_entries) == ["Alice"]
    assert second_entries["Alice"].findtext("target") == "Алиса"
    assert second_entries["Alice"].findtext("notes") == "db note"
    second_tsv = read_glossary_tsv(paths.glossary_path)
    assert second_tsv["Alice"][0] == "Алиса"
    assert "OverrideOnly" not in second_tsv

    paths.overrides_path.write_text("Alice\tАлиса-экспорт\n", encoding="utf-8")
    export.export_book(paths.book_path)
    assert read_glossary_tsv(paths.glossary_path)["Alice"][0] == "Алиса-экспорт"
    db_rows = query_rows(paths, "SELECT source, target FROM glossary ORDER BY source")
    assert [tuple(row) for row in db_rows] == [("Alice", "Алиса")]

    paths.overrides_path.unlink()
    export.export_book(paths.book_path)
    final_tsv = read_glossary_tsv(paths.glossary_path)
    assert final_tsv["Alice"][0] == "Алиса"
    assert "OverrideOnly" not in final_tsv


@pytest.mark.parametrize(
    ("overrides_text", "style_bytes", "expected_line", "expected_reason"),
    [
        ("Alice\t\n", None, 1, "target column must not be empty"),
        ("Alice\tАлиса\talien\n", None, 1, "unknown entity type"),
        ("Alice\tАлиса\n alice\tЭлис\n", None, 2, "conflicting duplicate"),
        (None, b"line one\n\xff\xfe\n", 2, "invalid UTF-8"),
    ],
)
def test_invalid_overlays_pause_without_touching_database(
    tmp_path, overrides_text, style_bytes, expected_line, expected_reason
):
    paths = make_book(tmp_path, [("Alice text.",)])
    if overrides_text is not None:
        paths.overrides_path.write_text(overrides_text, encoding="utf-8")
    if style_bytes is not None:
        paths.style_path.write_bytes(style_bytes)
    expected_path = paths.style_path if style_bytes is not None else paths.overrides_path
    snapshot = paths.db_path.read_bytes()
    worker = RecordingWorker()
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(export.OverridesValidationError) as caught,
    ):
        translate_chapter(
            paths,
            chapter_num=1,
            client=client,
            translation_model=MODEL,
            cheap_model=MODEL,
            target_lang="ru",
            no_review=True,
        )

    error = caught.value
    assert error.path == expected_path
    assert error.line_num == expected_line
    assert expected_reason in error.reason
    assert paths.db_path.read_bytes() == snapshot
    assert worker.payloads == []
    records = runner_log_records(paths)
    assert records
    last = records[-1]
    assert (last["stage"], last["outcome"]) == ("overrides", "paused")
    assert expected_reason in last["reason"]
    assert last["error_path"] == str(expected_path)
    assert last["error_line"] == expected_line


def test_run_translation_validates_overrides_before_writing_run_state(tmp_path):
    paths = make_book(tmp_path, [("Alice text.",)])
    paths.overrides_path.write_text(
        "Alice\tАлиса\textra\ttoo\tmany\n",
        encoding="utf-8",
    )
    snapshot = paths.db_path.read_bytes()
    worker = RecordingWorker()
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(export.OverridesValidationError),
    ):
        run_translation(paths.book_path, client=client, no_review=True, auto=True)

    assert paths.db_path.read_bytes() == snapshot
    assert worker.payloads == []
    meta = query_rows(paths, "SELECT run_state, last_error_stage FROM book_meta")[0]
    assert tuple(meta) == ("idle", None)
    records = runner_log_records(paths)
    assert records
    assert (records[-1]["stage"], records[-1]["outcome"]) == ("overrides", "paused")


def test_recommit_replaces_chapter_rows_preserves_referenced_entity_and_prunes_orphans(tmp_path):
    paths = make_book(tmp_path, [("Alice was here.",), ("Alice returned.",)])
    first_memory = {
        "terms": [
            {"source": "Alice", "target": "Алиса", "type": "character", "notes": "first"},
            {"source": "Obsolete", "target": "Устаревший", "type": "item"},
        ],
        "character_facts": [
            {"character_source": "Alice", "fact_text": "Alice arrived in chapter one."},
            {"character_source": "Obsolete", "fact_text": "Obsolete appeared."},
        ],
        "chapter_entities": ["Alice", "Obsolete"],
        "summary_l0": "First summary.",
    }
    second_memory = {
        "terms": [{"source": "Alice", "target": "Алиса", "type": "character"}],
        "character_facts": [{"character_source": "Alice", "fact_text": "Chapter two fact."}],
        "dialogue_records": [
            {
                "source_speaker_form": "Alice",
                "source_addressee_form": "Bob",
                "speaker_canonical_source": "Alice",
                "register": "ty",
                "source_excerpt": "Hi",
                "russian_excerpt": "Привет",
            }
        ],
        "chapter_entities": ["Alice"],
        "summary_l0": "Second summary.",
    }
    revised_memory = {
        "terms": [{"source": "Temp", "target": "Временный", "type": "place"}],
        "character_facts": [{"character_source": "Temp", "fact_text": "Temp fact."}],
        "chapter_entities": ["Temp"],
        "summary_l0": "Revised summary.",
    }

    run_chapter(paths, 1, RecordingWorker(memory_data=[first_memory]))
    run_chapter(paths, 2, RecordingWorker(memory_data=[second_memory]))
    run_chapter(paths, 1, RecordingWorker(memory_data=[revised_memory]))

    glossary_rows = query_rows(
        paths,
        "SELECT source, target, notes, occurrences, first_seen_chapter, "
        "last_seen_chapter FROM glossary ORDER BY source",
    )
    assert [(row["source"], row["target"]) for row in glossary_rows] == [
        ("Alice", "Алиса"),
        ("Temp", "Временный"),
    ]
    alice = next(row for row in glossary_rows if row["source"] == "Alice")
    assert alice["notes"] == "first"
    assert (alice["occurrences"], alice["first_seen_chapter"], alice["last_seen_chapter"]) == (
        1,
        2,
        2,
    )
    temp = next(row for row in glossary_rows if row["source"] == "Temp")
    assert (temp["occurrences"], temp["first_seen_chapter"], temp["last_seen_chapter"]) == (
        1,
        1,
        1,
    )
    obsolete = query_rows(paths, "SELECT COUNT(*) FROM glossary WHERE source = 'Obsolete'")
    assert obsolete[0][0] == 0

    chapter_facts = query_rows(
        paths,
        "SELECT f.chapter_num, g.source, f.fact_text FROM character_facts f "
        "JOIN glossary g ON g.entity_id = f.entity_id ORDER BY f.chapter_num",
    )
    assert [tuple(row) for row in chapter_facts] == [
        (1, "Temp", "Temp fact."),
        (2, "Alice", "Chapter two fact."),
    ]
    entities = query_rows(
        paths,
        "SELECT ce.chapter_num, g.source FROM chapter_entities ce "
        "JOIN glossary g ON g.entity_id = ce.entity_id ORDER BY ce.chapter_num, g.source",
    )
    assert [tuple(row) for row in entities] == [(1, "Temp"), (2, "Alice")]
    dialogue = query_rows(paths, "SELECT chapter_num, source_speaker_form FROM dialogue_records")
    assert [tuple(row) for row in dialogue] == [(2, "Alice")]
    summary = query_rows(paths, "SELECT summary_l0 FROM chapters WHERE chapter_num = 1")[0]
    assert summary["summary_l0"] == "Revised summary."


def test_recommit_preserves_char_ratio_diagnostic_after_memory_replacement(tmp_path):
    paths = make_book(tmp_path, [("abcdefghij",)] * 4)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        for chapter_num in (1, 2, 3):
            conn.execute(
                "UPDATE chapters SET final_prose = ?, translation_status = 'translated' "
                "WHERE chapter_num = ?",
                (json.dumps(["abcdefghij"]), chapter_num),
            )

    first_memory = {"terms": [{"source": "Temp", "target": "Временный"}]}
    revised_memory = {"terms": [{"source": "Other", "target": "Другой"}]}
    run_chapter(
        paths,
        4,
        RecordingWorker(draft_texts=["x" * 30], memory_data=[first_memory]),
    )
    first_rows = review_rows(paths, chapter_num=4)
    assert len(first_rows) == 1
    assert first_rows[0]["issue_type"] == "char_ratio_outlier"
    assert first_rows[0]["severity"] == "advisory"

    run_chapter(
        paths,
        4,
        RecordingWorker(draft_texts=["x" * 30], memory_data=[revised_memory]),
    )
    second_rows = review_rows(paths, chapter_num=4)
    assert len(second_rows) == 1
    assert second_rows[0]["issue_type"] == "char_ratio_outlier"
    assert second_rows[0]["reason"] == first_rows[0]["reason"]
    sources = [row["source"] for row in query_rows(paths, "SELECT source FROM glossary")]
    assert sources == ["Other"]


def test_memory_failure_halts_at_memory_with_zero_partial_state(tmp_path):
    paths = make_book(tmp_path, [("Alice text.",)])
    worker = RecordingWorker(memory_truncations=1)
    with (
        OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client,
        pytest.raises(RunnerHaltError) as caught,
    ):
        translate_chapter(
            paths,
            chapter_num=1,
            client=client,
            translation_model=MODEL,
            cheap_model=MODEL,
            target_lang="ru",
            no_review=True,
        )

    assert caught.value.stage == "memory"
    meta = query_rows(
        paths,
        "SELECT run_state, last_error_stage, content_version FROM book_meta",
    )[0]
    assert tuple(meta) == ("halted", "memory", 0)
    chapter = query_rows(
        paths,
        "SELECT draft_prose, final_prose, translation_status FROM chapters",
    )[0]
    assert tuple(chapter) == (None, None, "pending")
    assert not paths.output_txt_path("ru").exists()
    records = runner_log_records(paths)
    assert any(record["stage"] == "memory" and record["outcome"] == "halted" for record in records)


def test_translate_chapter_memory_budget_fallback_logs_and_merges_sections(tmp_path):
    paths = make_book(tmp_path, [("alpha", "beta")])

    def responder(root):
        texts = [node.text for node in root.findall("./source_paragraphs/paragraph")]
        if texts == ["alpha"]:
            return {
                "terms": [{"source": "Alpha", "target": "Альфа", "type": "character"}],
                "summary_l0": "Alpha.",
            }
        return {
            "terms": [{"source": "Beta", "target": "Бета", "type": "character"}],
            "summary_l0": "Beta.",
        }

    worker = RecordingWorker(memory_responder=responder)
    sections = [
        [SourceParagraph(1, "alpha", False)],
        [SourceParagraph(2, "beta", False)],
    ]
    run_chapter(paths, 1, worker, sections=sections, memory_input_budget=1)

    assert worker.memory_calls == 2
    terms = query_rows(paths, "SELECT source, target FROM glossary ORDER BY source")
    assert [tuple(row) for row in terms] == [("Alpha", "Альфа"), ("Beta", "Бета")]
    summary = query_rows(paths, "SELECT summary_l0 FROM chapters WHERE chapter_num = 1")[0]
    assert summary["summary_l0"] == "Alpha. Beta."
    fallback_records = [
        record
        for record in runner_log_records(paths)
        if record["stage"] == "memory" and record["outcome"] == "section_level_fallback"
    ]
    assert len(fallback_records) == 1
    assert fallback_records[0]["reason"] == "input_budget"
    assert fallback_records[0]["section_count"] == 2
