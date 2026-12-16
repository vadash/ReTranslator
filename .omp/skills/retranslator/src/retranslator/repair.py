from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import as_file
from typing import Literal
from xml.etree import ElementTree

from retranslator import get_package_resource
from retranslator.alignment import (
    AlignmentInvariantError,
    SectionAlignmentSlice,
    align_chapter,
)
from retranslator.constants import (
    CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    MAX_REPAIR_CALLS_PER_CHAPTER,
    REPAIR_CONTEXT_PARAGRAPHS,
    REPAIR_MODEL_INPUT_BUDGET_TOKENS,
)
from retranslator.continuity import (
    AdvisoryConflictItem,
    AdvisoryReviewItem,
    ConfirmedDefect,
    EligibleDialogueRecord,
    EligibleEvidence,
    EligibleTerm,
)
from retranslator.contracts import AlignmentOut, MemoryOut, RepairOut
from retranslator.export import normalize_source_key
from retranslator.glossary import match_terms_in_text
from retranslator.omp_client import OmpClient, WorkerError
from retranslator.sectioning import estimate_tokens
from retranslator.translation import SourceParagraph

RecordAction = Literal["KEEP", "REPLACE", "ESCALATE", "REJECTED", "CAPPED"]
_DIALOGUE_MARKERS = ("—", "«", "»", '"')


class RepairBudgetExceededError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RepairWindow:
    window_index: int
    start_seq: int
    end_seq: int
    defects: tuple[ConfirmedDefect, ...]


@dataclass(frozen=True, slots=True)
class WindowRepairRecord:
    window_index: int
    start_seq: int
    end_seq: int
    action: RecordAction
    accepted: bool
    reason: str
    defect_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RepairOutcome:
    target_paragraphs: tuple[str, ...]
    alignment: AlignmentOut
    records: tuple[WindowRepairRecord, ...]
    advisory_reviews: tuple[AdvisoryReviewItem, ...]
    advisory_conflicts: tuple[AdvisoryConflictItem, ...]
    repair_calls_made: int
    accepted_replacements: int
    needs_memory_refresh: bool


def batch_repair_windows(
    defects: Sequence[ConfirmedDefect],
    *,
    paragraph_count: int,
    context_paragraphs: int = REPAIR_CONTEXT_PARAGRAPHS,
) -> list[RepairWindow]:
    if paragraph_count <= 0 or not defects:
        return []
    context = max(0, context_paragraphs)
    entries: list[tuple[int, int, int, ConfirmedDefect]] = []
    for order, defect in enumerate(defects):
        valid_seqs = [
            seq for seq in defect.target_para_seqs if 1 <= seq <= paragraph_count
        ]
        if valid_seqs:
            low = min(valid_seqs)
            high = max(valid_seqs)
        else:
            low = high = 1
        entries.append(
            (
                max(1, low - context),
                min(paragraph_count, high + context),
                order,
                defect,
            )
        )
    entries.sort(key=lambda entry: (entry[0], entry[1], entry[2]))

    merged: list[tuple[int, int, list[ConfirmedDefect]]] = []
    current_start: int | None = None
    current_end = 0
    current_defects: list[ConfirmedDefect] = []
    for start, end, _order, defect in entries:
        if current_start is None:
            current_start, current_end, current_defects = start, end, [defect]
            continue
        if start <= current_end + 1:
            current_end = max(current_end, end)
            current_defects.append(defect)
            continue
        merged.append((current_start, current_end, current_defects))
        current_start, current_end, current_defects = start, end, [defect]
    if current_start is not None:
        merged.append((current_start, current_end, current_defects))

    return [
        RepairWindow(
            window_index=index,
            start_seq=start,
            end_seq=end,
            defects=tuple(window_defects),
        )
        for index, (start, end, window_defects) in enumerate(merged, 1)
    ]


def _source_seqs_for_targets(alignment: AlignmentOut, target_seqs: Sequence[int]) -> list[int]:
    target_set = set(target_seqs)
    if not target_set:
        return []
    return sorted(
        {
            row.source_seq
            for row in alignment.alignments
            if any(target in target_set for target in row.target_seqs)
        }
    )


def _relevant_constraints(
    window: RepairWindow,
    evidence: EligibleEvidence | None,
) -> tuple[list[EligibleTerm], list[EligibleDialogueRecord]]:
    if evidence is None:
        return [], []
    terms: list[EligibleTerm] = []
    dialogues: list[EligibleDialogueRecord] = []
    seen_terms: set[EligibleTerm] = set()
    seen_dialogues: set[EligibleDialogueRecord] = set()
    for defect in window.defects:
        key = normalize_source_key(defect.source_term) if defect.source_term.strip() else ""
        if not key:
            continue
        term = evidence.terms_by_key.get(key) or evidence.aliases_by_key.get(key)
        if term is not None and term not in seen_terms:
            seen_terms.add(term)
            terms.append(term)
        for pair_key in sorted(evidence.dialogue_by_pair):
            for record in evidence.dialogue_by_pair[pair_key]:
                record_forms = {
                    normalize_source_key(record.source_addressee_form),
                    normalize_source_key(record.source_speaker_form),
                }
                if key in record_forms and record not in seen_dialogues:
                    seen_dialogues.add(record)
                    dialogues.append(record)
    return terms, dialogues


def _render_repair_payload(
    *,
    chapter_num: int,
    target_lang: str,
    window: RepairWindow,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    source_seqs: Sequence[int],
    terms: Sequence[EligibleTerm],
    dialogues: Sequence[EligibleDialogueRecord],
    include_constraints: bool,
) -> str:
    root = ElementTree.Element("repair_request")
    ElementTree.SubElement(root, "chapter_number").text = str(chapter_num)
    ElementTree.SubElement(root, "target_language").text = target_lang.strip()
    ElementTree.SubElement(
        root,
        "window",
        {"start_seq": str(window.start_seq), "end_seq": str(window.end_seq)},
    )

    source_by_seq = {paragraph.seq: paragraph for paragraph in source_paragraphs}
    source_context = ElementTree.SubElement(root, "source_context")
    for seq in source_seqs:
        paragraph = source_by_seq.get(seq)
        if paragraph is None:
            continue
        ElementTree.SubElement(
            source_context, "paragraph", {"seq": str(seq)}
        ).text = paragraph.text

    target_window = ElementTree.SubElement(root, "target_window")
    for seq in range(window.start_seq, window.end_seq + 1):
        if 1 <= seq <= len(target_paragraphs):
            ElementTree.SubElement(
                target_window, "paragraph", {"seq": str(seq)}
            ).text = target_paragraphs[seq - 1]

    defects_node = ElementTree.SubElement(root, "confirmed_defects")
    for defect in window.defects:
        node = ElementTree.SubElement(
            defects_node,
            "defect",
            {
                "id": defect.defect_id,
                "source_stage": defect.source_stage,
                "issue_type": defect.issue_type,
            },
        )
        ElementTree.SubElement(node, "target_para_seqs").text = " ".join(
            str(seq) for seq in defect.target_para_seqs
        )
        ElementTree.SubElement(node, "source_para_seqs").text = " ".join(
            str(seq) for seq in defect.source_para_seqs
        )
        ElementTree.SubElement(node, "reason").text = defect.reason
        ElementTree.SubElement(node, "expected_target").text = defect.expected_target
        ElementTree.SubElement(node, "observed_target").text = defect.observed_target
        ElementTree.SubElement(node, "source_term").text = defect.source_term
        if defect.entity_id is not None:
            ElementTree.SubElement(node, "entity_id").text = str(defect.entity_id)
        if defect.provenance is not None:
            ElementTree.SubElement(node, "provenance").text = defect.provenance
        ElementTree.SubElement(node, "affects_memory").text = str(
            defect.affects_memory
        ).lower()

    if include_constraints and (terms or dialogues):
        constraints = ElementTree.SubElement(root, "eligible_constraints")
        for term in terms:
            attributes = {
                "source": term.source_term,
                "target": term.target_term,
                "type": term.entity_type,
                "override": str(term.is_override).lower(),
            }
            if term.entity_id is not None:
                attributes["entity_id"] = str(term.entity_id)
            ElementTree.SubElement(constraints, "term", attributes)
        for record in dialogues:
            attributes = {
                "speaker": record.source_speaker_form,
                "addressee": record.source_addressee_form,
                "register": record.register,
            }
            if record.title_used is not None and record.title_used.strip():
                attributes["title"] = record.title_used
            ElementTree.SubElement(constraints, "dialogue", attributes)

    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="unicode")


def build_repair_user_payload(
    *,
    chapter_num: int,
    target_lang: str,
    window: RepairWindow,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    evidence: EligibleEvidence | None = None,
    input_budget: int = REPAIR_MODEL_INPUT_BUDGET_TOKENS,
) -> str:
    if input_budget <= 0:
        raise ValueError("input_budget must be greater than zero")
    window_target_seqs = list(range(window.start_seq, window.end_seq + 1))
    full_source_seqs = _source_seqs_for_targets(alignment, window_target_seqs)
    defect_target_seqs = sorted(
        {
            seq
            for defect in window.defects
            for seq in defect.target_para_seqs
            if window.start_seq <= seq <= window.end_seq
        }
    )
    minimal_source_seqs = (
        _source_seqs_for_targets(alignment, defect_target_seqs)
        if defect_target_seqs
        else full_source_seqs
    )
    terms, dialogues = _relevant_constraints(window, evidence)

    candidates = [
        _render_repair_payload(
            chapter_num=chapter_num,
            target_lang=target_lang,
            window=window,
            source_paragraphs=source_paragraphs,
            target_paragraphs=target_paragraphs,
            source_seqs=full_source_seqs,
            terms=terms,
            dialogues=dialogues,
            include_constraints=True,
        ),
        _render_repair_payload(
            chapter_num=chapter_num,
            target_lang=target_lang,
            window=window,
            source_paragraphs=source_paragraphs,
            target_paragraphs=target_paragraphs,
            source_seqs=full_source_seqs,
            terms=(),
            dialogues=(),
            include_constraints=False,
        ),
        _render_repair_payload(
            chapter_num=chapter_num,
            target_lang=target_lang,
            window=window,
            source_paragraphs=source_paragraphs,
            target_paragraphs=target_paragraphs,
            source_seqs=minimal_source_seqs,
            terms=(),
            dialogues=(),
            include_constraints=False,
        ),
    ]
    for candidate in candidates:
        if estimate_tokens(candidate) <= input_budget:
            return candidate
    raise RepairBudgetExceededError(
        f"Repair request for window {window.start_seq}..{window.end_seq} "
        f"exceeds input budget {input_budget}"
    )


def _shift_defect(defect: ConfirmedDefect, delta: int) -> ConfirmedDefect:
    if delta == 0:
        return defect
    return ConfirmedDefect(
        defect_id=defect.defect_id,
        source_stage=defect.source_stage,
        issue_type=defect.issue_type,
        target_para_seqs=tuple(seq + delta for seq in defect.target_para_seqs),
        source_para_seqs=defect.source_para_seqs,
        reason=defect.reason,
        expected_target=defect.expected_target,
        observed_target=defect.observed_target,
        source_term=defect.source_term,
        entity_id=defect.entity_id,
        provenance=defect.provenance,
        affects_memory=defect.affects_memory,
    )


def _advisory_items(
    defects: Sequence[ConfirmedDefect],
    *,
    reason: str,
) -> tuple[list[AdvisoryReviewItem], list[AdvisoryConflictItem]]:
    reviews: list[AdvisoryReviewItem] = []
    conflicts: list[AdvisoryConflictItem] = []
    for defect in defects:
        para_seq = defect.target_para_seqs[0] if defect.target_para_seqs else None
        item_reason = f"{reason}: {defect.reason}" if defect.reason else reason
        reviews.append(
            AdvisoryReviewItem(
                para_seq=para_seq,
                issue_type=defect.issue_type,
                source_stage="repair_escalated",
                reason=item_reason,
            )
        )
        if defect.source_term.strip() and defect.expected_target.strip():
            conflicts.append(
                AdvisoryConflictItem(
                    entity_id=defect.entity_id,
                    source_term=defect.source_term,
                    expected_target=defect.expected_target,
                    observed_target=defect.observed_target,
                    reason=item_reason,
                )
            )
    return reviews, conflicts


def _dialogue_signature(text: str) -> tuple[int, ...]:
    return tuple(text.count(marker) for marker in _DIALOGUE_MARKERS)


def _replacement_alters_memory(
    *,
    repair_out: RepairOut,
    defects: Sequence[ConfirmedDefect],
    original_segment: Sequence[str],
    replacement: Sequence[str],
    evidence: EligibleEvidence | None,
    memory: MemoryOut,
) -> bool:
    if repair_out.alters_memory:
        return True
    if any(defect.affects_memory for defect in defects):
        return True
    if len(original_segment) != len(replacement):
        return True
    old_text = "\n".join(original_segment)
    new_text = "\n".join(replacement)
    if _dialogue_signature(old_text) != _dialogue_signature(new_text):
        return True
    target_forms: set[str] = set()
    if evidence is not None:
        target_forms.update(term.target_term for term in evidence.terms_by_key.values())
        target_forms.update(term.target_term for term in evidence.aliases_by_key.values())
    target_forms.update(term.target for term in memory.terms)
    target_forms.update(alias.target_alias for alias in memory.aliases)
    forms = sorted(form for form in target_forms if form.strip())
    if forms and sorted(match_terms_in_text(old_text, forms)) != sorted(
        match_terms_in_text(new_text, forms)
    ):
        return True
    return any(old_text.count(form) != new_text.count(form) for form in forms)


def run_targeted_repair(
    *,
    client: OmpClient,
    editor_model: str,
    cheap_model: str,
    chapter_num: int,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    confirmed_defects: Sequence[ConfirmedDefect],
    memory: MemoryOut,
    evidence: EligibleEvidence | None = None,
    section_slices: Sequence[SectionAlignmentSlice] = (),
    repair_input_budget: int = REPAIR_MODEL_INPUT_BUDGET_TOKENS,
    alignment_input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    context_paragraphs: int = REPAIR_CONTEXT_PARAGRAPHS,
    max_repair_calls: int = MAX_REPAIR_CALLS_PER_CHAPTER,
) -> RepairOutcome:
    if not confirmed_defects:
        return RepairOutcome(
            target_paragraphs=tuple(target_paragraphs),
            alignment=alignment,
            records=(),
            advisory_reviews=(),
            advisory_conflicts=(),
            repair_calls_made=0,
            accepted_replacements=0,
            needs_memory_refresh=False,
        )
    windows = batch_repair_windows(
        confirmed_defects,
        paragraph_count=len(target_paragraphs),
        context_paragraphs=context_paragraphs,
    )
    current_targets = list(target_paragraphs)
    current_alignment = alignment
    records: list[WindowRepairRecord] = []
    advisory_reviews: list[AdvisoryReviewItem] = []
    advisory_conflicts: list[AdvisoryConflictItem] = []
    offset_delta = 0
    repair_calls_made = 0
    accepted_replacements = 0
    needs_memory_refresh = False
    # section_slices partition the pre-repair paragraph indices and become stale after a splice.
    _ = section_slices

    with as_file(get_package_resource("prompts", "repair.md")) as prompt_path:
        for window in windows:
            defect_ids = tuple(defect.defect_id for defect in window.defects)
            if repair_calls_made >= max_repair_calls:
                reason = (
                    f"Repair call cap of {max_repair_calls} reached for this chapter"
                )
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="CAPPED",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue

            adjusted_start = window.start_seq + offset_delta
            adjusted_end = window.end_seq + offset_delta
            payload_window = RepairWindow(
                window_index=window.window_index,
                start_seq=adjusted_start,
                end_seq=adjusted_end,
                defects=tuple(
                    _shift_defect(defect, offset_delta) for defect in window.defects
                ),
            )
            try:
                payload = build_repair_user_payload(
                    chapter_num=chapter_num,
                    target_lang=target_lang,
                    window=payload_window,
                    source_paragraphs=source_paragraphs,
                    target_paragraphs=current_targets,
                    alignment=current_alignment,
                    evidence=evidence,
                    input_budget=repair_input_budget,
                )
            except RepairBudgetExceededError as exc:
                reason = f"Repair request exceeded input budget: {exc}"
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="ESCALATE",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue

            repair_calls_made += 1
            try:
                result = client.call_structured(
                    model_selector=editor_model,
                    system_prompt_path=prompt_path,
                    user_prompt=payload,
                    schema_model=RepairOut,
                    stage="repair",
                )
            except WorkerError as exc:
                reason = f"Repair worker failed: {exc}"
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="ESCALATE",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue

            repair_out = result.data
            if repair_out.action == "KEEP":
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="KEEP",
                        accepted=True,
                        reason=repair_out.reason,
                        defect_ids=defect_ids,
                    )
                )
                continue
            if repair_out.action == "ESCALATE":
                reason = repair_out.reason
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="ESCALATE",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue

            replacement = list(repair_out.replacement_paragraphs)
            if not replacement or any(not paragraph.strip() for paragraph in replacement):
                reason = (
                    "Rejected replacement: replacement_paragraphs must be non-empty paragraphs"
                )
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="REJECTED",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue
            if (
                adjusted_start < 1
                or adjusted_end > len(current_targets)
                or adjusted_start > adjusted_end
            ):
                reason = (
                    f"Rejected replacement: window {adjusted_start}..{adjusted_end} "
                    "is outside the chapter paragraphs"
                )
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="REJECTED",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue

            original_segment = current_targets[adjusted_start - 1 : adjusted_end]
            candidate_targets = [
                *current_targets[: adjusted_start - 1],
                *replacement,
                *current_targets[adjusted_end:],
            ]
            try:
                new_alignment = align_chapter(
                    client=client,
                    model_selector=cheap_model,
                    source_paragraphs=source_paragraphs,
                    target_paragraphs=candidate_targets,
                    input_budget=alignment_input_budget,
                )
            except (AlignmentInvariantError, WorkerError) as exc:
                reason = f"Rejected replacement by alignment gate: {exc}"
                records.append(
                    WindowRepairRecord(
                        window_index=window.window_index,
                        start_seq=window.start_seq,
                        end_seq=window.end_seq,
                        action="REJECTED",
                        accepted=False,
                        reason=reason,
                        defect_ids=defect_ids,
                    )
                )
                reviews, conflicts = _advisory_items(window.defects, reason=reason)
                advisory_reviews.extend(reviews)
                advisory_conflicts.extend(conflicts)
                continue

            original_length = len(original_segment)
            current_targets = candidate_targets
            current_alignment = new_alignment
            offset_delta += len(replacement) - original_length
            accepted_replacements += 1
            if _replacement_alters_memory(
                repair_out=repair_out,
                defects=window.defects,
                original_segment=original_segment,
                replacement=replacement,
                evidence=evidence,
                memory=memory,
            ):
                needs_memory_refresh = True
            records.append(
                WindowRepairRecord(
                    window_index=window.window_index,
                    start_seq=window.start_seq,
                    end_seq=window.end_seq,
                    action="REPLACE",
                    accepted=True,
                    reason=repair_out.reason,
                    defect_ids=defect_ids,
                )
            )

    return RepairOutcome(
        target_paragraphs=tuple(current_targets),
        alignment=current_alignment,
        records=tuple(records),
        advisory_reviews=tuple(advisory_reviews),
        advisory_conflicts=tuple(advisory_conflicts),
        repair_calls_made=repair_calls_made,
        accepted_replacements=accepted_replacements,
        needs_memory_refresh=needs_memory_refresh,
    )
