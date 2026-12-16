import json
import subprocess
from pathlib import Path
from xml.etree import ElementTree

import pytest

from retranslator.alignment import SectionAlignmentSlice
from retranslator.constants import (
    CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    MAX_REPAIR_CALLS_PER_CHAPTER,
    REPAIR_CONTEXT_PARAGRAPHS,
    REPAIR_MODEL_INPUT_BUDGET_TOKENS,
)
from retranslator.continuity import (
    ConfirmedDefect,
    EligibleDialogueRecord,
    EligibleEvidence,
    EligibleTerm,
)
from retranslator.contracts import AlignmentOut, AlignmentRow, MemoryOut
from retranslator.omp_client import OmpClient, WorkerInvocationError
from retranslator.repair import (
    RepairBudgetExceededError,
    RepairOutcome,
    RepairWindow,
    WindowRepairRecord,
    batch_repair_windows,
    build_repair_user_payload,
    run_targeted_repair,
)
from retranslator.sectioning import estimate_tokens
from retranslator.translation import SourceParagraph

EDITOR_MODEL = "opencode-go/deepseek-v4.1-flash:high"
CHEAP_MODEL = "opencode-go/deepseek-v4.1-flash:low"


def structured_stream(data):
    message = {
        "role": "assistant",
        "provider": "opencode-go",
        "model": "deepseek-v4.1-flash",
        "stopReason": "toolUse",
        "content": [{"type": "text", "text": ""}],
        "usage": {"output": 17},
    }
    events = [
        {"type": "message_end", "message": message},
        {
            "type": "tool_execution_end",
            "toolName": "yield",
            "isError": False,
            "result": {
                "details": {
                    "status": "success",
                    "type": "result",
                    "data": data,
                    "schemaOverridden": False,
                }
            },
        },
        {"type": "agent_end", "isTerminal": True},
    ]
    return "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")


def valid_alignment_data(root):
    sources = root.findall("./source_paragraphs/paragraph")
    targets = root.findall("./target_paragraphs/paragraph")
    source_count = len(sources)
    target_count = len(targets)
    rows = []
    if target_count >= source_count:
        for seq in range(1, source_count):
            rows.append({"source_seq": seq, "target_seqs": [seq]})
        if source_count:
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


class StructuredWorker:
    def __init__(self, repair_responder=None, alignment_responder=None):
        self.repair_responder = repair_responder
        self.alignment_responder = alignment_responder
        self.roots = []
        self.models = []
        self.prompt_names = []
        self.prompt_texts = []
        self.repair_calls = 0
        self.alignment_calls = 0

    def __call__(self, argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"])
        self.roots.append(root)
        self.models.append(argv[argv.index("--model") + 1])
        prompt_path = Path(argv[argv.index("--system-prompt") + 1])
        self.prompt_names.append(prompt_path.name)
        self.prompt_texts.append(prompt_path.read_text(encoding="utf-8"))
        if root.tag == "repair_request":
            self.repair_calls += 1
            data = self.repair_responder(root) if self.repair_responder else {}
        elif root.tag == "alignment_request":
            self.alignment_calls += 1
            data = (
                self.alignment_responder(root)
                if self.alignment_responder
                else valid_alignment_data(root)
            )
        else:
            raise AssertionError(f"Unexpected request root: {root.tag}")
        return subprocess.CompletedProcess(argv, 0, structured_stream(data), b"")


def identity_alignment(count):
    return AlignmentOut(
        alignments=[
            AlignmentRow(source_seq=index, target_seqs=[index])
            for index in range(1, count + 1)
        ],
        missing_source_quotes=[],
    )


def make_source(count):
    return [SourceParagraph(index, f"Source {index}.", False) for index in range(1, count + 1)]


def make_target(count):
    return [f"Target {index}." for index in range(1, count + 1)]


def make_defect(
    defect_id="continuity-1",
    *,
    stage="continuity",
    issue_type="pause_spelling",
    target_para_seqs=(2,),
    source_para_seqs=(2,),
    reason="Dropped consonant",
    expected_target="Каэлен",
    observed_target="Каэен",
    source_term="Kaelen",
    entity_id=7,
    provenance="retrieval_miss",
    affects_memory=True,
):
    return ConfirmedDefect(
        defect_id=defect_id,
        source_stage=stage,
        issue_type=issue_type,
        target_para_seqs=target_para_seqs,
        source_para_seqs=source_para_seqs,
        reason=reason,
        expected_target=expected_target,
        observed_target=observed_target,
        source_term=source_term,
        entity_id=entity_id,
        provenance=provenance,
        affects_memory=affects_memory,
    )


def surface_grammar_defect(para_seq=2, defect_id="surface-2-1"):
    return make_defect(
        defect_id,
        stage="surface",
        issue_type="grammar_agreement",
        target_para_seqs=(para_seq,),
        source_para_seqs=(para_seq,),
        reason="Agreement error",
        expected_target="",
        observed_target="Он пришли",
        source_term="",
        entity_id=None,
        provenance=None,
        affects_memory=False,
    )


def make_evidence():
    term = EligibleTerm(
        source_term="Kaelen",
        target_term="Каэлен",
        entity_type="character",
        entity_id=7,
        is_override=False,
        in_prompt=False,
    )
    unrelated = EligibleTerm(
        source_term="Other",
        target_term="Другой",
        entity_type="place",
        entity_id=8,
        is_override=False,
        in_prompt=False,
    )
    dialogue = EligibleDialogueRecord(
        chapter_num=1,
        speaker_key="alice",
        addressee_key="kaelen",
        source_speaker_form="Alice",
        source_addressee_form="Kaelen",
        speaker_entity_id=1,
        addressee_entity_id=7,
        register="vy",
        title_used=None,
        source_excerpt="Hello, Kaelen.",
        russian_excerpt="Здравствуй, Каэлен.",
        in_prompt=False,
    )
    return EligibleEvidence(
        chapter_num=3,
        terms_by_key={"kaelen": term, "other": unrelated},
        aliases_by_key={},
        dialogue_by_pair={("alice", "kaelen"): (dialogue,)},
        prompt_term_keys=frozenset(),
        prompt_dialogue_pairs=frozenset(),
    )


def test_batch_repair_windows_merges_touching_or_overlapping_and_clamps():
    defects = [
        make_defect("d1", target_para_seqs=(1,)),
        make_defect("d2", target_para_seqs=(5,)),
        make_defect("d3", target_para_seqs=(12,)),
    ]
    windows = batch_repair_windows(
        defects,
        paragraph_count=15,
        context_paragraphs=REPAIR_CONTEXT_PARAGRAPHS,
    )
    assert [(window.start_seq, window.end_seq) for window in windows] == [(1, 7), (10, 14)]
    assert windows[0].window_index == 1
    assert windows[0].defects == (defects[0], defects[1])
    assert [defect.defect_id for defect in windows[0].defects] == ["d1", "d2"]
    assert windows[1].window_index == 2
    assert windows[1].defects == (defects[2],)

    touching = batch_repair_windows(
        [
            make_defect("a", target_para_seqs=(1,)),
            make_defect("b", target_para_seqs=(6,)),
        ],
        paragraph_count=10,
        context_paragraphs=2,
    )
    assert len(touching) == 1
    assert (touching[0].start_seq, touching[0].end_seq) == (1, 8)

    assert batch_repair_windows([], paragraph_count=5) == []
    assert batch_repair_windows([make_defect()], paragraph_count=0) == []

    at_edges = batch_repair_windows(
        [make_defect("edge", target_para_seqs=(10,))],
        paragraph_count=10,
        context_paragraphs=2,
    )
    assert (at_edges[0].start_seq, at_edges[0].end_seq) == (8, 10)


def test_build_repair_user_payload_emits_xml_and_window_context():
    source = make_source(5)
    target = make_target(5)
    alignment = identity_alignment(5)
    defect = make_defect("d1", target_para_seqs=(3,), source_para_seqs=(3,))
    window = RepairWindow(1, 2, 4, (defect,))

    payload = build_repair_user_payload(
        chapter_num=3,
        target_lang="ru",
        window=window,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment,
        evidence=make_evidence(),
    )
    root = ElementTree.fromstring(payload)
    assert root.tag == "repair_request"
    assert root.findtext("chapter_number") == "3"
    assert root.findtext("target_language") == "ru"
    window_node = root.find("window")
    assert window_node is not None
    assert window_node.attrib == {"start_seq": "2", "end_seq": "4"}

    target_nodes = root.findall("./target_window/paragraph")
    assert [node.attrib["seq"] for node in target_nodes] == ["2", "3", "4"]
    assert [node.text for node in target_nodes] == ["Target 2.", "Target 3.", "Target 4."]
    assert "Target 1." not in payload
    assert "Target 5." not in payload

    source_nodes = root.findall("./source_context/paragraph")
    assert [node.attrib["seq"] for node in source_nodes] == ["2", "3", "4"]
    assert "Source 1." not in payload
    assert "Source 5." not in payload

    defect_nodes = root.findall("./confirmed_defects/defect")
    assert len(defect_nodes) == 1
    assert defect_nodes[0].attrib["id"] == "d1"
    assert defect_nodes[0].attrib["source_stage"] == "continuity"
    assert defect_nodes[0].attrib["issue_type"] == "pause_spelling"
    assert "Kaelen" in payload
    assert "Каэлен" in payload

    constraints = root.find("eligible_constraints")
    assert constraints is not None
    assert "Каэлен" in ElementTree.tostring(constraints, encoding="unicode")
    assert "Alice" in ElementTree.tostring(constraints, encoding="unicode")
    assert "Другой" not in payload

    without_evidence = build_repair_user_payload(
        chapter_num=3,
        target_lang="ru",
        window=window,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment,
    )
    assert ElementTree.fromstring(without_evidence).find("eligible_constraints") is None


def test_build_repair_payload_trims_constraints_then_rejects_impossible_budget():
    source = make_source(5)
    target = make_target(5)
    alignment = identity_alignment(5)
    defect = make_defect("d1", target_para_seqs=(3,), source_para_seqs=(3,))
    window = RepairWindow(1, 2, 4, (defect,))
    baseline = build_repair_user_payload(
        chapter_num=3,
        target_lang="ru",
        window=window,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment,
    )
    baseline_tokens = estimate_tokens(baseline)
    huge = EligibleEvidence(
        chapter_num=3,
        terms_by_key={
            "kaelen": EligibleTerm(
                source_term="Kaelen",
                target_term="T" * 5000,
                entity_type="character",
                entity_id=7,
                is_override=False,
                in_prompt=False,
            )
        },
        aliases_by_key={},
        dialogue_by_pair={},
        prompt_term_keys=frozenset(),
        prompt_dialogue_pairs=frozenset(),
    )
    trimmed = build_repair_user_payload(
        chapter_num=3,
        target_lang="ru",
        window=window,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment,
        evidence=huge,
        input_budget=baseline_tokens,
    )
    assert estimate_tokens(trimmed) <= baseline_tokens
    assert "TTTTTTTT" not in trimmed
    assert ElementTree.fromstring(trimmed).find("eligible_constraints") is None

    with pytest.raises(RepairBudgetExceededError):
        build_repair_user_payload(
            chapter_num=3,
            target_lang="ru",
            window=window,
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            input_budget=1,
        )
    with pytest.raises(ValueError):
        build_repair_user_payload(
            chapter_num=3,
            target_lang="ru",
            window=window,
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            input_budget=0,
        )


def test_build_repair_payload_trims_source_context_padding_before_failing():
    source = [
        SourceParagraph(1, "x" * 3000, False),
        SourceParagraph(2, "x" * 3000, False),
        SourceParagraph(3, "Source 3.", False),
        SourceParagraph(4, "x" * 3000, False),
        SourceParagraph(5, "x" * 3000, False),
    ]
    target = make_target(5)
    alignment = identity_alignment(5)
    defect = make_defect("d1", target_para_seqs=(3,), source_para_seqs=(3,))
    window = RepairWindow(1, 1, 5, (defect,))
    payload = build_repair_user_payload(
        chapter_num=3,
        target_lang="ru",
        window=window,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment,
        input_budget=1500,
    )
    root = ElementTree.fromstring(payload)
    assert estimate_tokens(payload) <= 1500
    assert "x" * 500 not in payload
    source_texts = [node.text for node in root.findall("./source_context/paragraph")]
    assert source_texts == ["Source 3."]
    assert "Source 3." in payload


def test_run_targeted_repair_without_defects_makes_no_calls():
    worker = StructuredWorker()
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[],
            memory=MemoryOut(),
        )
    assert isinstance(outcome, RepairOutcome)
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.alignment == alignment
    assert outcome.records == ()
    assert outcome.advisory_reviews == ()
    assert outcome.advisory_conflicts == ()
    assert outcome.repair_calls_made == 0
    assert outcome.accepted_replacements == 0
    assert outcome.needs_memory_refresh is False
    assert worker.repair_calls == 0
    assert worker.alignment_calls == 0


def test_keep_action_preserves_prose_without_advisory():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,))
    worker = StructuredWorker(
        repair_responder=lambda root: {"action": "KEEP", "reason": "Already correct"}
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.alignment == alignment
    assert len(outcome.records) == 1
    record = outcome.records[0]
    assert isinstance(record, WindowRepairRecord)
    assert record.action == "KEEP"
    assert record.accepted is True
    assert record.reason == "Already correct"
    assert record.defect_ids == ("d1",)
    assert outcome.advisory_reviews == ()
    assert outcome.advisory_conflicts == ()
    assert outcome.repair_calls_made == 1
    assert outcome.accepted_replacements == 0
    assert outcome.needs_memory_refresh is False
    assert worker.repair_calls == 1
    assert worker.alignment_calls == 0
    assert worker.models == [EDITOR_MODEL]
    assert worker.prompt_names == ["repair.md"]
    assert "KEEP" in worker.prompt_texts[0]
    assert "REPLACE" in worker.prompt_texts[0]
    assert "ESCALATE" in worker.prompt_texts[0]


def test_replace_accepted_uses_candidate_copy_and_cheap_alignment_refresh():
    source = make_source(3)
    target = make_target(3)
    original_target = list(target)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,), affects_memory=True)
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "REPLACE",
            "replacement_paragraphs": ["Fixed 1.", "Fixed 2.", "Fixed 3."],
            "reason": "Corrected paused spelling",
            "alters_memory": False,
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert target == original_target
    assert outcome.target_paragraphs == ("Fixed 1.", "Fixed 2.", "Fixed 3.")
    assert outcome.records[0].action == "REPLACE"
    assert outcome.records[0].accepted is True
    assert outcome.records[0].reason == "Corrected paused spelling"
    assert outcome.alignment == identity_alignment(3)
    assert outcome.repair_calls_made == 1
    assert outcome.accepted_replacements == 1
    assert outcome.needs_memory_refresh is True
    assert outcome.advisory_reviews == ()
    assert outcome.advisory_conflicts == ()
    assert worker.models == [EDITOR_MODEL, CHEAP_MODEL]
    assert [root.tag for root in worker.roots] == ["repair_request", "alignment_request"]
    assert worker.prompt_names == ["repair.md", "align.md"]


def test_pure_grammar_surface_fix_does_not_refresh_memory_unless_flagged():
    source = make_source(3)
    target = ["Alpha.", "Он пришли домой.", "Gamma."]
    alignment = identity_alignment(3)
    defect = surface_grammar_defect(2)

    def run_with(alters_memory):
        worker = StructuredWorker(
            repair_responder=lambda root: {
                "action": "REPLACE",
                "replacement_paragraphs": ["Fixed 1.", "Он пришёл домой.", "Fixed 3."],
                "reason": "Fixed agreement",
                "alters_memory": alters_memory,
            }
        )
        with OmpClient(subprocess_runner=worker) as client:
            return run_targeted_repair(
                client=client,
                editor_model=EDITOR_MODEL,
                cheap_model=CHEAP_MODEL,
                chapter_num=3,
                target_lang="ru",
                source_paragraphs=source,
                target_paragraphs=target,
                alignment=alignment,
                confirmed_defects=[defect],
                memory=MemoryOut(),
            )

    plain = run_with(False)
    assert plain.records[0].action == "REPLACE"
    assert plain.accepted_replacements == 1
    assert plain.needs_memory_refresh is False
    flagged = run_with(True)
    assert flagged.needs_memory_refresh is True


def test_replace_rejected_by_fresh_alignment_gate_keeps_prose_and_logs_conflict():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,))
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "REPLACE",
            "replacement_paragraphs": ["T1.", "Bad replacement.", "T3."],
            "reason": "Attempted repair",
            "alters_memory": False,
        },
        alignment_responder=lambda root: {
            "alignments": valid_alignment_data(root)["alignments"],
            "missing_source_quotes": ["Source 2."],
        },
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.alignment == alignment
    assert outcome.records[0].action == "REJECTED"
    assert outcome.records[0].accepted is False
    assert "alignment" in outcome.records[0].reason.casefold()
    assert outcome.repair_calls_made == 1
    assert outcome.accepted_replacements == 0
    assert outcome.needs_memory_refresh is False
    assert len(outcome.advisory_reviews) == 1
    review = outcome.advisory_reviews[0]
    assert review.source_stage == "repair_escalated"
    assert review.issue_type == "pause_spelling"
    assert review.para_seq == 2
    assert len(outcome.advisory_conflicts) == 1
    conflict = outcome.advisory_conflicts[0]
    assert conflict.entity_id == 7
    assert conflict.source_term == "Kaelen"
    assert conflict.expected_target == "Каэлен"
    assert conflict.observed_target == "Каэен"
    assert worker.alignment_calls == 1


def test_replace_rejected_on_invalid_replacement_without_alignment_call():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,))
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "REPLACE",
            "replacement_paragraphs": ["Good.", "   "],
            "reason": "Invalid empty paragraph",
            "alters_memory": False,
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.records[0].action == "REJECTED"
    assert outcome.records[0].accepted is False
    assert outcome.accepted_replacements == 0
    assert len(outcome.advisory_reviews) == 1
    assert len(outcome.advisory_conflicts) == 1
    assert worker.alignment_calls == 0


def test_replace_rejected_when_alignment_worker_errors():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,))

    def failing_alignment(root):
        raise WorkerInvocationError("alignment worker failed")

    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "REPLACE",
            "replacement_paragraphs": ["T1.", "Candidate.", "T3."],
            "reason": "Attempted repair",
            "alters_memory": False,
        },
        alignment_responder=failing_alignment,
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.records[0].action == "REJECTED"
    assert outcome.records[0].accepted is False
    assert outcome.accepted_replacements == 0
    assert len(outcome.advisory_reviews) == 1
    assert len(outcome.advisory_conflicts) == 1


def test_escalate_records_advisory_and_glossary_conflict():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,))
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "ESCALATE",
            "reason": "Needs human review",
            "alters_memory": False,
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.alignment == alignment
    assert outcome.records[0].action == "ESCALATE"
    assert outcome.records[0].accepted is False
    assert outcome.records[0].reason == "Needs human review"
    assert outcome.accepted_replacements == 0
    assert outcome.needs_memory_refresh is False
    assert len(outcome.advisory_reviews) == 1
    assert outcome.advisory_reviews[0].source_stage == "repair_escalated"
    assert outcome.advisory_reviews[0].para_seq == 2
    assert len(outcome.advisory_conflicts) == 1
    assert worker.alignment_calls == 0


def test_surface_escalation_without_expected_target_logs_review_only():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = surface_grammar_defect(2)
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "ESCALATE",
            "reason": "Needs human review",
            "alters_memory": False,
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
        )
    assert len(outcome.advisory_reviews) == 1
    assert outcome.advisory_reviews[0].issue_type == "grammar_agreement"
    assert outcome.advisory_conflicts == ()


def test_repair_cap_prevents_fourth_editor_call_and_records_capped():
    source = make_source(20)
    target = make_target(20)
    alignment = identity_alignment(20)
    defects = [
        make_defect("d1", target_para_seqs=(1,)),
        make_defect("d2", target_para_seqs=(7,)),
        make_defect("d3", target_para_seqs=(13,)),
        make_defect("d4", target_para_seqs=(19,)),
    ]
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "KEEP",
            "reason": "Already correct",
            "alters_memory": False,
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=defects,
            memory=MemoryOut(),
        )
    assert MAX_REPAIR_CALLS_PER_CHAPTER == 3
    assert [record.action for record in outcome.records] == [
        "KEEP",
        "KEEP",
        "KEEP",
        "CAPPED",
    ]
    assert outcome.repair_calls_made == 3
    assert worker.repair_calls == 3
    assert outcome.records[3].accepted is False
    assert outcome.records[3].defect_ids == ("d4",)
    assert "cap" in outcome.records[3].reason.casefold()
    assert len(outcome.advisory_reviews) == 1
    assert outcome.advisory_reviews[0].source_stage == "repair_escalated"
    assert outcome.advisory_reviews[0].para_seq == 19
    assert len(outcome.advisory_conflicts) == 1


def test_mixed_outcomes_retain_accepted_fix_and_adjust_later_window_offsets():
    source = make_source(20)
    target = make_target(20)
    alignment = identity_alignment(20)
    defects = [
        make_defect("d1", target_para_seqs=(1,), source_para_seqs=(1,)),
        make_defect("d2", target_para_seqs=(7,), source_para_seqs=(7,)),
        surface_grammar_defect(13, "d3"),
        make_defect("d4", target_para_seqs=(19,), source_para_seqs=(19,)),
    ]

    def respond(root):
        defect_id = root.find("./confirmed_defects/defect").attrib["id"]
        if defect_id == "d1":
            return {
                "action": "REPLACE",
                "replacement_paragraphs": [
                    "Fixed 1a.",
                    "Fixed 1b.",
                    "Target 2.",
                    "Target 3.",
                ],
                "reason": "Split merged dialogue",
                "alters_memory": False,
            }
        if defect_id == "d2":
            return {
                "action": "ESCALATE",
                "reason": "Needs human review",
                "alters_memory": False,
            }
        if defect_id == "d3":
            return {
                "action": "REPLACE",
                "replacement_paragraphs": [
                    "Target 11.",
                    "Target 12.",
                    "Fixed 13.",
                    "Target 14.",
                    "Target 15.",
                ],
                "reason": "Fixed agreement",
                "alters_memory": False,
            }
        raise AssertionError("Fourth window must not call editor")

    worker = StructuredWorker(repair_responder=respond)
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=defects,
            memory=MemoryOut(),
        )

    assert [record.action for record in outcome.records] == [
        "REPLACE",
        "ESCALATE",
        "REPLACE",
        "CAPPED",
    ]
    assert outcome.repair_calls_made == 3
    assert worker.repair_calls == 3
    assert worker.alignment_calls == 2
    assert outcome.accepted_replacements == 2
    assert outcome.needs_memory_refresh is True
    assert len(outcome.target_paragraphs) == 21
    assert outcome.target_paragraphs[:4] == (
        "Fixed 1a.",
        "Fixed 1b.",
        "Target 2.",
        "Target 3.",
    )
    assert outcome.target_paragraphs[13] == "Fixed 13."
    assert outcome.target_paragraphs[11] == "Target 11."
    assert outcome.target_paragraphs[12] == "Target 12."
    assert outcome.target_paragraphs[16] == "Target 16."
    assert outcome.target_paragraphs[-1] == "Target 20."
    assert "Fixed 13." in outcome.target_paragraphs
    assert "Target 13." not in outcome.target_paragraphs
    assert len(outcome.advisory_reviews) == 2
    assert [item.para_seq for item in outcome.advisory_reviews] == [7, 19]
    assert all(item.source_stage == "repair_escalated" for item in outcome.advisory_reviews)
    assert len(outcome.advisory_conflicts) == 2
    assert worker.roots[-1].tag == "alignment_request"


def test_editor_worker_error_escalates_window_and_later_window_repairs():
    source = make_source(20)
    target = make_target(20)
    alignment = identity_alignment(20)
    defects = [
        make_defect("d1", target_para_seqs=(1,)),
        make_defect("d2", target_para_seqs=(7,)),
        make_defect("d3", target_para_seqs=(13,)),
    ]

    def respond(root):
        defect_id = root.find("./confirmed_defects/defect").attrib["id"]
        if defect_id == "d1":
            raise WorkerInvocationError("editor worker failed")
        if defect_id == "d2":
            return {
                "action": "REPLACE",
                "replacement_paragraphs": [
                    "Target 5.",
                    "Target 6.",
                    "Fixed 7.",
                    "Target 8.",
                    "Target 9.",
                ],
                "reason": "Repaired window",
                "alters_memory": False,
            }
        return {"action": "KEEP", "reason": "Already correct", "alters_memory": False}

    worker = StructuredWorker(repair_responder=respond)
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=defects,
            memory=MemoryOut(),
        )
    assert [record.action for record in outcome.records] == ["ESCALATE", "REPLACE", "KEEP"]
    assert outcome.repair_calls_made == 3
    assert outcome.accepted_replacements == 1
    assert outcome.target_paragraphs[6] == "Fixed 7."
    assert len(outcome.advisory_reviews) == 1
    assert outcome.advisory_reviews[0].para_seq == 1
    assert len(outcome.advisory_conflicts) == 1


def test_repair_budget_exceeded_escalates_without_calling_editor():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    defect = make_defect("d1", target_para_seqs=(2,))
    worker = StructuredWorker()
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
            repair_input_budget=1,
        )
    assert outcome.target_paragraphs == tuple(target)
    assert outcome.records[0].action == "ESCALATE"
    assert outcome.records[0].accepted is False
    assert outcome.repair_calls_made == 0
    assert worker.repair_calls == 0
    assert len(outcome.advisory_reviews) == 1
    assert len(outcome.advisory_conflicts) == 1


def test_stale_section_slices_do_not_break_candidate_alignment():
    source = make_source(3)
    target = make_target(3)
    alignment = identity_alignment(3)
    slices = [SectionAlignmentSlice(tuple(source[:2]), tuple(target[:2]))]
    defect = make_defect("d1", target_para_seqs=(2,))
    worker = StructuredWorker(
        repair_responder=lambda root: {
            "action": "REPLACE",
            "replacement_paragraphs": ["Target 1.", "Fixed 2.", "Target 3."],
            "reason": "Fixed name",
            "alters_memory": False,
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        outcome = run_targeted_repair(
            client=client,
            editor_model=EDITOR_MODEL,
            cheap_model=CHEAP_MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment,
            confirmed_defects=[defect],
            memory=MemoryOut(),
            section_slices=slices,
        )
    assert outcome.target_paragraphs == ("Target 1.", "Fixed 2.", "Target 3.")
    assert outcome.records[0].action == "REPLACE"
    assert outcome.alignment == identity_alignment(3)
    assert worker.alignment_calls == 1


def test_repair_defaults_match_constants():
    assert REPAIR_MODEL_INPUT_BUDGET_TOKENS == 8000
    assert REPAIR_CONTEXT_PARAGRAPHS == 2
    assert CHEAP_MODEL_INPUT_BUDGET_TOKENS == 32000
