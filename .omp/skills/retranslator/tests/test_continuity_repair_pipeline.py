import json
import sqlite3
from contextlib import closing
from pathlib import Path

from _proofread_harness import (
    FakeWorker,
    empty_memory,
    install_worker,
    query_rows,
    read_row,
    write_book,
)

from retranslator import store
from retranslator.__main__ import main
from retranslator.omp_client import OmpClient
from retranslator.prepare import prepare_book

DRAFT_MODEL = "provider/draft-model:high"
EDITOR_MODEL = "provider/editor-model:high"
CHEAP_MODEL = "provider/cheap-model:low"


class PipelineWorker(FakeWorker):
    def __init__(
        self,
        paths,
        *,
        draft_responder=None,
        proofread_responder=None,
        memory_responder=None,
        focused_review_responder=None,
        repair_responder=None,
        alignment_responder=None,
        output_tokens=12,
    ):
        super().__init__()
        self.paths = paths
        self.draft_responder = draft_responder
        self.proofread_responder = proofread_responder
        self.memory_responder = memory_responder
        self.focused_review_responder = focused_review_responder
        self.repair_responder = repair_responder
        self.alignment_responder = alignment_responder
        self.output_tokens = output_tokens
        self.prompts = []

    def _before_call(self, argv):
        # Fail if the runner holds a DB transaction open across a worker call.
        with sqlite3.connect(self.paths.db_path, timeout=0.05, autocommit=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE book_meta SET title = title")
            conn.execute("COMMIT")
        self.prompts.append(
            Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        )

    def _memory_data(self, root):
        if self.memory_responder is not None:
            return self.memory_responder(root)
        return empty_memory()

    def _focused_review_data(self, root):
        if self.focused_review_responder is not None:
            return self.focused_review_responder(root)
        return {"decisions": []}

    def _repair_data(self, root):
        if self.repair_responder is not None:
            return self.repair_responder(root)
        return {
            "action": "KEEP",
            "reason": "Already correct",
            "replacement_paragraphs": [],
            "alters_memory": False,
        }

    def _proofread_action(self, root):
        if self.proofread_responder is not None:
            return self.proofread_responder(root)
        return None

    def _draft_text(self, root):
        if self.draft_responder is not None:
            text = self.draft_responder(root)
        else:
            source = root.findall("./source/paragraph")
            text = "\n\n".join("Перевод " + (item.text or "") for item in source)
        if root.find("./source/chapter_heading") is not None and "<chapter_heading>" not in text:
            text = "<chapter_heading>Глава</chapter_heading>\n\n" + text
        return text

    def _alignment_data(self, root, missing_source_quotes=()):
        if self.alignment_responder is not None:
            return self.alignment_responder(root)
        return FakeWorker._alignment_data(root, missing_source_quotes)


def revised_text(root, *, transform=lambda text: text):
    paragraphs = [
        transform(node.text or "")
        for node in root.findall("./draft_chapter/target_draft/paragraph")
    ]
    heading = root.find("./draft_chapter/draft_heading")
    if heading is not None and (heading.text or "").strip():
        paragraphs.insert(0, heading.text)
    return "\n\n".join(paragraphs)


def request_chapter(root):
    if root.tag in {
        "memory_request",
        "focused_review_request",
        "repair_request",
        "proofread_request",
    }:
        return int(root.findtext("./chapter_number") or "0")
    return int(root.findtext("./book/chapter_number") or "0")


def memory_targets(root):
    return [node.text or "" for node in root.findall("./target_paragraphs/paragraph")]


def alignment_targets(root):
    return [node.text or "" for node in root.findall("./target_paragraphs/paragraph")]


def confirm_all(root):
    decisions = []
    for node in root.findall("./findings/finding"):
        decisions.append(
            {
                "finding_id": node.attrib["id"],
                "confirmed": True,
                "provenance": node.findtext("provenance") or "retrieval_miss",
                "reason": "Confirmed localized defect",
                "expected_target": node.findtext("expected_target") or None,
            }
        )
    return {"decisions": decisions}


def reject_all(root, *, confirmed=False):
    decisions = []
    for node in root.findall("./findings/finding"):
        decisions.append(
            {
                "finding_id": node.attrib["id"],
                "confirmed": confirmed,
                "provenance": node.findtext("provenance") or "retrieval_miss",
                "reason": "Reviewed",
                "expected_target": None,
            }
        )
    return {"decisions": decisions}


def make_paths(
    tmp_path,
    chapters,
    *,
    translation_model=DRAFT_MODEL,
    editor_model=EDITOR_MODEL,
    cheap_model=CHEAP_MODEL,
):
    book = write_book(tmp_path, chapters)
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=translation_model,
        editor_model=editor_model,
        cheap_model=cheap_model,
    )
    return store.WorkspacePaths.for_book(book)


def log_records(paths):
    log_path = paths.logs_dir / "runner.log"
    if not log_path.is_file():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line]


def valid_alignment_data(root):
    source_count = len(root.findall("./source_paragraphs/paragraph"))
    target_count = len(root.findall("./target_paragraphs/paragraph"))
    rows = []
    if source_count:
        if target_count >= source_count:
            for seq in range(1, source_count):
                rows.append({"source_seq": seq, "target_seqs": [seq]})
            rows.append(
                {
                    "source_seq": source_count,
                    "target_seqs": list(range(source_count, target_count + 1)),
                }
            )
        else:
            for seq in range(1, source_count + 1):
                rows.append({"source_seq": seq, "target_seqs": [min(seq, target_count)]})
    return {"alignments": rows, "missing_source_quotes": []}


def identity_alignment_json(count):
    return json.dumps(
        {
            "alignments": [
                {"source_seq": index, "target_seqs": [index]}
                for index in range(1, count + 1)
            ],
            "missing_source_quotes": [],
        }
    )


def test_default_proofreading_repair_refreshes_memory_once_and_commits_tx2(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        (("Kaelen arrived at noon.",), ("Kae... Kaelen looked up.", "He looked around.", "Silence.", "The end.")),
    )
    memory_calls = []

    def memory_responder(root):
        chapter = request_chapter(root)
        memory_calls.append((chapter, memory_targets(root)))
        if chapter == 1:
            return empty_memory(
                terms=[{"source": "Kaelen", "target": "Каэлен", "type": "character"}],
                chapter_entities=["Kaelen"],
                summary_l0="Kaelen arrived.",
            )
        if len([call for call in memory_calls if call[0] == 2]) == 1:
            return empty_memory(summary_l0="Initial chapter two summary.")
        return empty_memory(summary_l0="Refreshed after repair.")

    def draft_responder(root):
        chapter = request_chapter(root)
        if chapter == 1:
            return "<chapter_heading>Глава 1</chapter_heading>\n\nКаэлен прибыл в полдень."
        return (
            "Черновик К… Каэен поднял голову.\n\nЧерновик Он осмотрелся.\n\n"
            "Черновик Тишина.\n\nЧерновик Конец."
        )

    def proofread_responder(root):
        chapter = request_chapter(root)
        if chapter == 1:
            return revised_text(root)
        return revised_text(root, transform=lambda text: text.replace("Черновик ", "Финал "))

    def focused_responder(root):
        assert request_chapter(root) == 2
        findings = root.findall("./findings/finding")
        assert len(findings) == 1
        node = findings[0]
        assert node.attrib["check_kind"] == "pause_spelling"
        assert node.findtext("provenance") == "ignored_prompt_evidence"
        source_paragraph = node.findtext("./source_passages/paragraph") or ""
        assert "Kaelen" in source_paragraph
        assert "Каэлен" in (node.findtext("prior_target_evidence") or "")
        return confirm_all(root)

    def repair_responder(root):
        assert request_chapter(root) == 2
        window = root.find("./window")
        assert (window.attrib["start_seq"], window.attrib["end_seq"]) == ("1", "3")
        assert [node.text for node in root.findall("./target_window/paragraph")] == [
            "Финал К… Каэен поднял голову.",
            "Финал Он осмотрелся.",
            "Финал Тишина.",
        ]
        return {
            "action": "REPLACE",
            "replacement_paragraphs": [
                "Финал К… Каэлен поднял голову.",
                "Финал Он осмотрелся.",
                "Финал Тишина.",
                "Дополнительная строка.",
            ],
            "reason": "Restored paused name spelling",
            "alters_memory": False,
        }

    worker = PipelineWorker(
        paths,
        draft_responder=draft_responder,
        proofread_responder=proofread_responder,
        memory_responder=memory_responder,
        focused_review_responder=focused_responder,
        repair_responder=repair_responder,
        alignment_responder=valid_alignment_data,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client)

    chapter = read_row(paths, "chapters", "WHERE chapter_num = 2")
    meta = read_row(paths, "book_meta")
    assert result.published is True
    assert result.chapters_translated == 2
    assert json.loads(chapter["draft_prose"]) == [
        "Черновик К… Каэен поднял голову.",
        "Черновик Он осмотрелся.",
        "Черновик Тишина.",
        "Черновик Конец.",
    ]
    assert json.loads(chapter["final_prose"]) == [
        "Финал К… Каэлен поднял голову.",
        "Финал Он осмотрелся.",
        "Финал Тишина.",
        "Дополнительная строка.",
        "Финал Конец.",
    ]
    assert chapter["proofread_status"] == "completed"
    assert chapter["summary_l0"] == "Refreshed after repair."
    assert meta["content_version"] == 2
    assert meta["published_version"] == 2
    assert paths.output_txt_path("ru").read_text(encoding="utf-8").endswith(
        "Финал К… Каэлен поднял голову.\n\nФинал Он осмотрелся.\n\nФинал Тишина.\n\n"
        "Дополнительная строка.\n\nФинал Конец.\n"
    )
    assert [request_chapter(root) for root in worker.focused_review_roots] == [2]
    assert worker.focused_review_models == [CHEAP_MODEL]
    assert [request_chapter(root) for root in worker.repair_roots] == [2]
    assert worker.repair_models == [EDITOR_MODEL]
    chapter_two_memory_calls = [call for call in memory_calls if call[0] == 2]
    assert len(chapter_two_memory_calls) == 2
    assert chapter_two_memory_calls[1][1] == [
        "Финал К… Каэлен поднял голову.",
        "Финал Он осмотрелся.",
        "Финал Тишина.",
        "Дополнительная строка.",
        "Финал Конец.",
    ]
    gate_alignments = [
        root
        for root in worker.alignment_roots
        if "Финал К… Каэлен поднял голову." in alignment_targets(root)
    ]
    assert len(gate_alignments) == 1
    alignment_dump = json.loads(chapter["final_alignment"])
    assert alignment_dump["alignments"][-1] == {"source_seq": 4, "target_seqs": [4, 5]}
    assert query_rows(paths, "SELECT * FROM review_queue") == []
    assert query_rows(paths, "SELECT * FROM glossary_conflicts") == []


def test_no_review_q140_surface_defect_repairs_without_focused_review(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(tmp_path, (("One.", "Two.", "Three."),))
    rosenthal = "— Пойдём, — сказал он. —. Независимое предложение."
    memory_results = [
        empty_memory(
            continuity_check={
                "surface_defects": [
                    {
                        "para_seq": 1,
                        "defect_type": "grammar_agreement",
                        "excerpt": "Он пришли",
                        "reason": "Singular pronoun with plural verb",
                    },
                    {
                        "para_seq": 2,
                        "defect_type": "merged_dialogue",
                        "excerpt": rosenthal,
                        "reason": "Mistakenly flagged valid punctuation",
                    },
                ]
            },
            summary_l0="Draft summary.",
        )
    ]

    def memory_responder(root):
        return memory_results.pop(0) if memory_results else empty_memory()

    def draft_responder(root):
        return f"Он пришли домой.\n\n{rosenthal}\n\nФинал."

    repair_requests = []

    def repair_responder(root):
        repair_requests.append(root)
        assert [node.attrib["issue_type"] for node in root.findall("./confirmed_defects/defect")] == [
            "grammar_agreement"
        ]
        return {
            "action": "REPLACE",
            "replacement_paragraphs": ["Он пришёл домой.", rosenthal, "Финал."],
            "reason": "Fixed subject agreement",
            "alters_memory": False,
        }

    worker = PipelineWorker(
        paths,
        draft_responder=draft_responder,
        memory_responder=memory_responder,
        repair_responder=repair_responder,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=True, client=client)

    chapter = read_row(paths, "chapters")
    assert result.published is True
    assert worker.focused_review_roots == []
    assert len(repair_requests) == 1
    assert json.loads(chapter["draft_prose"]) == ["Он пришли домой.", rosenthal, "Финал."]
    assert json.loads(chapter["final_prose"]) == ["Он пришёл домой.", rosenthal, "Финал."]
    assert worker.repair_models == [EDITOR_MODEL]
    assert worker.memory_models == [CHEAP_MODEL]
    assert len(worker.alignment_models) == 2
    assert worker.alignment_models == [CHEAP_MODEL, CHEAP_MODEL]
    assert query_rows(paths, "SELECT * FROM review_queue") == []
    assert query_rows(paths, "SELECT * FROM glossary_conflicts") == []


def test_mixed_repair_windows_cap_and_rejected_gate_persist_advisories_and_fix(tmp_path):
    from retranslator.runner import run_translation

    paragraphs = tuple(f"p{index}" for index in range(1, 25))
    paths = make_paths(tmp_path, (paragraphs,))
    defects = [
        {
            "para_seq": 2,
            "defect_type": "corrupted_word",
            "excerpt": "bad2",
            "reason": "Corrupted word 2",
        },
        {
            "para_seq": 3,
            "defect_type": "grammar_agreement",
            "excerpt": "bad3",
            "reason": "Agreement error 3",
        },
        {
            "para_seq": 9,
            "defect_type": "grammar_agreement",
            "excerpt": "bad9",
            "reason": "Agreement error 9",
        },
        {
            "para_seq": 15,
            "defect_type": "grammar_agreement",
            "excerpt": "bad15",
            "reason": "Agreement error 15",
        },
        {
            "para_seq": 22,
            "defect_type": "grammar_agreement",
            "excerpt": "bad22",
            "reason": "Agreement error 22",
        },
    ]
    memory_calls = []

    def memory_responder(root):
        memory_calls.append(memory_targets(root))
        if len(memory_calls) == 1:
            return empty_memory(
                continuity_check={"surface_defects": defects},
                summary_l0="Initial summary.",
            )
        return empty_memory(summary_l0="Refreshed summary.")

    def draft_responder(root):
        return "\n\n".join(f"Черновик p{index}" for index in range(1, 25))

    repair_calls = []

    def repair_responder(root):
        window = root.find("./window")
        start = int(window.attrib["start_seq"])
        end = int(window.attrib["end_seq"])
        repair_calls.append((start, end, len(root.findall("./confirmed_defects/defect"))))
        if (start, end) == (1, 5):
            return {
                "action": "REPLACE",
                "replacement_paragraphs": [
                    "Исправлено 1.",
                    "Исправлено 2.",
                    "Исправлено 3.",
                    "Исправлено 4.",
                    "Исправлено 5.",
                ],
                "reason": "Fixed batched defects",
                "alters_memory": False,
            }
        if (start, end) == (7, 11):
            return {
                "action": "ESCALATE",
                "reason": "Needs human review",
                "replacement_paragraphs": [],
                "alters_memory": False,
            }
        if (start, end) == (13, 17):
            return {
                "action": "REPLACE",
                "replacement_paragraphs": [
                    "BAD 13.",
                    "BAD 14.",
                    "BAD 15.",
                    "BAD 16.",
                    "BAD 17.",
                ],
                "reason": "Broken replacement",
                "alters_memory": False,
            }
        raise AssertionError("Capped window must not call the repair model")

    def alignment_responder(root):
        targets = alignment_targets(root)
        if any(text.startswith("BAD ") for text in targets):
            source = [node.text or "" for node in root.findall("./source_paragraphs/paragraph")]
            data = FakeWorker._alignment_data(root)
            data["missing_source_quotes"] = [source[14]]
            return data
        return FakeWorker._alignment_data(root)

    worker = PipelineWorker(
        paths,
        draft_responder=draft_responder,
        memory_responder=memory_responder,
        repair_responder=repair_responder,
        alignment_responder=alignment_responder,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=True, client=client)

    chapter = read_row(paths, "chapters")
    assert result.published is True
    assert worker.focused_review_roots == []
    assert repair_calls == [(1, 5, 2), (7, 11, 1), (13, 17, 1)]
    assert len(memory_calls) == 2
    assert memory_calls[1][:3] == ["Исправлено 1.", "Исправлено 2.", "Исправлено 3."]
    final_prose = json.loads(chapter["final_prose"])
    assert len(final_prose) == 24
    assert final_prose[:5] == [
        "Исправлено 1.",
        "Исправлено 2.",
        "Исправлено 3.",
        "Исправлено 4.",
        "Исправлено 5.",
    ]
    assert final_prose[12:17] == [
        "Черновик p13",
        "Черновик p14",
        "Черновик p15",
        "Черновик p16",
        "Черновик p17",
    ]
    assert chapter["summary_l0"] == "Refreshed summary."
    assert [
        (root.find("./window").attrib["start_seq"], root.find("./window").attrib["end_seq"])
        for root in worker.repair_roots
    ] == [("1", "5"), ("7", "11"), ("13", "17")]
    advisories = query_rows(
        paths,
        "SELECT para_seq, issue_type, severity, source_stage, status FROM review_queue "
        "ORDER BY para_seq",
    )
    assert [(row["para_seq"], row["issue_type"], row["severity"], row["source_stage"], row["status"]) for row in advisories] == [
        (9, "grammar_agreement", "advisory", "repair_escalated", "open"),
        (15, "grammar_agreement", "advisory", "repair_escalated", "open"),
        (22, "grammar_agreement", "advisory", "repair_escalated", "open"),
    ]
    assert query_rows(paths, "SELECT * FROM glossary_conflicts") == []
    assert len(worker.alignment_models) == 3


def test_continuity_escalation_logs_advisory_conflict_deduped_and_keeps_prose(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        (("Kaelen arrived at noon.",), ("Kae... Kaelen looked up.",)),
    )
    memory_calls = []

    def memory_responder(root):
        chapter = request_chapter(root)
        memory_calls.append(chapter)
        if chapter == 1:
            return empty_memory(
                terms=[{"source": "Kaelen", "target": "Каэлен", "type": "character"}],
                chapter_entities=["Kaelen"],
                summary_l0="Kaelen arrived.",
            )
        return empty_memory(
            terms=[{"source": "Kaelen", "target": "Каэен", "type": "character"}],
            chapter_entities=["Kaelen"],
            summary_l0="Kaelen looked up.",
        )

    def draft_responder(root):
        chapter = request_chapter(root)
        if chapter == 1:
            return "<chapter_heading>Глава 1</chapter_heading>\n\nКаэлен прибыл в полдень."
        return "<chapter_heading>Глава 2</chapter_heading>\n\nЧерновик К… Каэен поднял голову."

    def proofread_responder(root):
        chapter = request_chapter(root)
        if chapter == 1:
            return revised_text(root)
        return revised_text(root, transform=lambda text: text.replace("Черновик ", "Финал "))

    def repair_responder(root):
        return {
            "action": "ESCALATE",
            "reason": "Needs human review",
            "replacement_paragraphs": [],
            "alters_memory": False,
        }

    worker = PipelineWorker(
        paths,
        draft_responder=draft_responder,
        proofread_responder=proofread_responder,
        memory_responder=memory_responder,
        focused_review_responder=confirm_all,
        repair_responder=repair_responder,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, client=client)

    chapter = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert result.published is True
    assert json.loads(chapter["final_prose"]) == ["Финал К… Каэен поднял голову."]
    assert chapter["proofread_status"] == "completed"
    assert memory_calls == [1, 2]
    assert len(worker.focused_review_roots) == 1
    assert len(worker.repair_roots) == 1
    advisories = query_rows(
        paths,
        "SELECT chapter_num, para_seq, issue_type, severity, source_stage, status "
        "FROM review_queue",
    )
    assert [
        (
            row["chapter_num"],
            row["para_seq"],
            row["issue_type"],
            row["severity"],
            row["source_stage"],
            row["status"],
        )
        for row in advisories
    ] == [(2, 1, "pause_spelling", "advisory", "repair_escalated", "open")]
    conflicts = query_rows(
        paths,
        "SELECT chapter_num, source_term, expected_target, observed_target, reason, status "
        "FROM glossary_conflicts",
    )
    assert [
        (
            row["chapter_num"],
            row["source_term"],
            row["expected_target"],
            row["observed_target"],
            row["reason"],
            row["status"],
        )
        for row in conflicts
    ] == [(2, "Kaelen", "Каэлен", "Каэен", "target_mismatch", "open")]


def test_prompt_evidence_provenance_covers_missing_retrieval_and_ignored(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        (
            ("Kaelen spoke with Alice.", "Hello."),
            ("Kae... Kaelen looked up.", "Mor... Morven spoke.", "— Are you ready?"),
        ),
    )
    memory_calls = []

    def memory_responder(root):
        chapter = request_chapter(root)
        memory_calls.append(chapter)
        if chapter == 1:
            return empty_memory(
                terms=[{"source": "Kaelen", "target": "Каэлен", "type": "character"}],
                dialogue_records=[
                    {
                        "source_speaker_form": "Alice",
                        "source_addressee_form": "Bob",
                        "register": "vy",
                        "source_excerpt": "Hello.",
                        "russian_excerpt": "Здравствуй.",
                    }
                ],
                chapter_entities=["Kaelen"],
                summary_l0="Chapter one.",
            )
        return empty_memory(
            terms=[{"source": "Morven", "target": "Морвен", "type": "character"}],
            dialogue_records=[
                {
                    "source_speaker_form": "Alice",
                    "source_addressee_form": "Bob",
                    "register": "ty",
                    "source_excerpt": "— Are you ready?",
                    "russian_excerpt": "— Ты готов?",
                }
            ],
            chapter_entities=["Morven"],
            summary_l0="Chapter two.",
        )

    def draft_responder(root):
        chapter = request_chapter(root)
        if chapter == 1:
            return (
                "<chapter_heading>Глава 1</chapter_heading>\n\n"
                "Каэлен говорил с Алисой.\n\nЗдравствуй."
            )
        return (
            "<chapter_heading>Глава 2</chapter_heading>\n\n"
            "К… Каэен поднял голову.\n\nМ… Морвэн заговорил.\n\n— Ты готов?"
        )

    observed = {}

    def focused_responder(root):
        for node in root.findall("./findings/finding"):
            observed[(node.attrib["check_kind"], node.findtext("source_term"))] = node.findtext(
                "provenance"
            )
        return reject_all(root, confirmed=False)

    worker = PipelineWorker(
        paths,
        draft_responder=draft_responder,
        memory_responder=memory_responder,
        focused_review_responder=focused_responder,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=True, client=client)

    chapter = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert result.published is True
    assert observed == {
        ("pause_spelling", "Kaelen"): "ignored_prompt_evidence",
        ("pause_spelling", "Morven"): "missing_evidence",
        ("register", "Bob"): "retrieval_miss",
    }
    assert worker.repair_roots == []
    assert json.loads(chapter["final_prose"]) == [
        "К… Каэен поднял голову.",
        "М… Морвэн заговорил.",
        "— Ты готов?",
    ]
    assert memory_calls == [1, 2]
    assert query_rows(paths, "SELECT * FROM review_queue") == []
    assert query_rows(paths, "SELECT * FROM glossary_conflicts") == []


def test_stem_lookback_candidates_are_not_promoted_to_glossary(tmp_path):
    from retranslator.runner import run_translation

    paths = make_paths(
        tmp_path,
        (("银望的钟声响起。", "旅人走进城门。", "他在银望城长大。"),),
    )
    memory_results = [
        empty_memory(
            terms=[{"source": "银望城", "target": "Серебряный город", "type": "place"}],
            chapter_entities=["银望城"],
            summary_l0="Город.",
        )
    ]

    def memory_responder(root):
        return memory_results.pop(0) if memory_results else empty_memory()

    def draft_responder(root):
        return "Иньван.\n\nПутник вошёл в ворота.\n\nСеребряный город."

    observed = {}

    def focused_responder(root):
        findings = root.findall("./findings/finding")
        assert len(findings) == 1
        node = findings[0]
        observed["kind"] = node.attrib["check_kind"]
        observed["source"] = node.findtext("source_term")
        observed["provenance"] = node.findtext("provenance")
        return reject_all(root, confirmed=False)

    worker = PipelineWorker(
        paths,
        draft_responder=draft_responder,
        memory_responder=memory_responder,
        focused_review_responder=focused_responder,
    )
    with OmpClient(logs_dir=paths.logs_dir, subprocess_runner=worker) as client:
        result = run_translation(paths.book_path, no_review=True, client=client)

    assert result.published is True
    assert observed == {
        "kind": "stem_lookback",
        "source": "银望城",
        "provenance": "missing_evidence",
    }
    glossary_rows = query_rows(paths, "SELECT source FROM glossary ORDER BY source")
    assert [row["source"] for row in glossary_rows] == ["银望城"]
    assert query_rows(paths, "SELECT * FROM glossary_aliases") == []
    assert worker.repair_roots == []


def test_standalone_review_resumes_stored_draft_through_continuity_repair(tmp_path, monkeypatch):
    book = write_book(
        tmp_path,
        (("Kaelen arrived at noon.",), ("Kae... Kaelen looked up.",)),
    )
    prepare_book(
        book,
        manual_encoding="utf-8",
        translation_model=DRAFT_MODEL,
        editor_model=EDITOR_MODEL,
        cheap_model=CHEAP_MODEL,
    )
    paths = store.WorkspacePaths.for_book(book)
    with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
        conn.execute(
            "UPDATE chapters SET translation_status = 'translated', proofread_status = 'completed', "
            "draft_prose = ?, draft_alignment = ?, final_prose = ?, final_alignment = ?, "
            "translated_heading = ?, summary_l0 = ? WHERE chapter_num = 1",
            (
                json.dumps(["Каэлен прибыл в полдень."], ensure_ascii=False),
                identity_alignment_json(1),
                json.dumps(["Каэлен прибыл в полдень."], ensure_ascii=False),
                identity_alignment_json(1),
                "Глава 1",
                "Chapter one.",
            ),
        )
        conn.execute(
            "UPDATE chapters SET translation_status = 'translated', proofread_status = 'pending', "
            "needs_regen = 0, draft_prose = ?, draft_alignment = ?, final_prose = NULL, "
            "final_alignment = NULL, translated_heading = NULL WHERE chapter_num = 2",
            (
                json.dumps(["Черновик К… Каэен поднял голову."], ensure_ascii=False),
                identity_alignment_json(1),
            ),
        )
        conn.execute(
            "INSERT INTO glossary "
            "(type, source, target, first_seen_chapter, last_seen_chapter, occurrences, "
            "origin, origin_chapter_num) VALUES ('character', 'Kaelen', 'Каэлен', 1, 1, 1, 'auto', 1)"
        )
    memory_calls = []

    def memory_responder(root):
        memory_calls.append(memory_targets(root))
        if len(memory_calls) == 1:
            return empty_memory(summary_l0="Initial review summary.")
        return empty_memory(summary_l0="Refreshed review summary.")

    worker = PipelineWorker(
        paths,
        proofread_responder=lambda root: (
            "Глава 2 (ред.)\n\n"
            + revised_text(root, transform=lambda text: text.replace("Черновик ", "Финал "))
        ),
        memory_responder=memory_responder,
        focused_review_responder=confirm_all,
        repair_responder=lambda root: {
            "action": "REPLACE",
            "replacement_paragraphs": ["Финал К… Каэлен поднял голову."],
            "reason": "Restored paused name spelling",
            "alters_memory": False,
        },
    )
    install_worker(monkeypatch, worker)
    assert main(["translate", str(book), "--review"]) == 0

    chapter = read_row(paths, "chapters", "WHERE chapter_num = 2")
    assert worker.draft_roots == []
    assert len(worker.proofread_roots) == 1
    assert [request_chapter(root) for root in worker.focused_review_roots] == [2]
    assert [request_chapter(root) for root in worker.repair_roots] == [2]
    assert len(memory_calls) == 2
    assert json.loads(chapter["final_prose"]) == ["Финал К… Каэлен поднял голову."]
    assert chapter["summary_l0"] == "Refreshed review summary."
    assert chapter["proofread_status"] == "completed"
    assert read_row(paths, "book_meta")["published_version"] == 1
