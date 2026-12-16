import re
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from importlib.resources import as_file
from pathlib import Path
from typing import cast
from xml.etree import ElementTree

from retranslator import get_package_resource
from retranslator.constants import (
    CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    CONTINUITY_ALPHA_STEM_MIN_TOKEN_LENGTH,
    CONTINUITY_ALPHA_STEM_MIN_TOKENS,
    CONTINUITY_CJK_STEM_MIN_LENGTH,
    CONTINUITY_CJK_STEM_PREFIX_LENGTH,
    CONTINUITY_EXPLICIT_ADDRESS_WINDOW_CHARS,
    CONTINUITY_INFLECTION_MIN_CANONICAL_LENGTH,
    CONTINUITY_INFLECTION_PREFIX_SLACK,
    CONTINUITY_INFLECTION_SUFFIX_MARGIN,
    CONTINUITY_LOOSE_PREFIX_MIN,
    CONTINUITY_LOOSE_PREFIX_SLACK,
    CONTINUITY_PAUSE_MIN_NAME_LENGTH,
    CONTINUITY_PRIOR_EVIDENCE_LIMIT,
    CONTINUITY_RELATED_ALLOWANCE_DIVISOR,
    CONTINUITY_RELATED_ALLOWANCE_MIN,
    CONTINUITY_RELATED_PREFIX_MIN,
    DIALOGUE_REGISTERS,
    FOCUSED_REVIEW_PAYLOAD_TRUNCATION_CHARS,
)
from retranslator.contracts import (
    AlignmentOut,
    DialogueRegister,
    FocusedReviewDecision,
    FocusedReviewOut,
    MemoryDialogueRecord,
    MemoryOut,
    ProvenanceKind,
    SurfaceDefect,
)
from retranslator.export import load_glossary_overrides, normalize_source_key
from retranslator.glossary import (
    clean_optional_text,
    contains_cjk,
    load_alias_records,
    load_glossary_records,
    match_terms_in_text,
)
from retranslator.omp_client import OmpClient
from retranslator.sectioning import estimate_tokens
from retranslator.translation import SourceParagraph, is_russian_target

_SOURCE_PAUSE_PATTERN = r"(?:\s*(?:…+|\.{2,}|·{2,}|--)\s*)"
_TARGET_PAUSE_RE = re.compile(r"(?:…+|\.{2,}|·{2,}|--)")
_TOKEN_RE = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*", re.UNICODE)
_EXPLICIT_ADDRESS_CHANGE_PATTERNS = (
    re.compile(
        rf"(?:перейд[её]м?|переход[иь]|обращайся|говори|называй|зови)"
        rf"[^.!?…]{{0,{CONTINUITY_EXPLICIT_ADDRESS_WINDOW_CHARS}}}"
        r"(?:на\s+)?[«\"']?(?:ты|вы)[»\"']?",
        re.IGNORECASE,
    ),
    re.compile(r"\bна\s+[«\"']?(?:ты|вы)[»\"']?", re.IGNORECASE),
    re.compile(
        r"switch\s+to\s+(?:ты|you|your\s+first\s+name|informal|formal)"
        r"|call\s+me\b|address\s+me\s+as\b|first[- ]name\s+(?:basis|terms)"
        r"|drop\s+the\s+formalit|no\s+need\s+for\s+titles",
        re.IGNORECASE,
    ),
    re.compile(r"(?:называй|зови)\s+меня\b", re.IGNORECASE),
    re.compile(r"(?:叫我|称呼我|改口|不必称|不用称|不要称|就叫)"),
)
_ROSENTHAL_DIALOGUE_PATTERNS = (
    re.compile(r"^\s*[«\"]?—[^—\n]*—\.\s+\S", re.MULTILINE),
    re.compile(r"^\s*[«\"]?—[^—\n]*—[^—\n]*—\.\s+\S", re.MULTILINE),
    re.compile(
        r"^\s*[«\"]?—[^—\n]*—\s*[а-яёa-z][^—\n]*[.!?…]\s*—\s*\.?\s*[А-ЯЁA-Z«\"]",
        re.MULTILINE,
    ),
)


@dataclass(frozen=True, slots=True)
class EligibleTerm:
    source_term: str
    target_term: str
    entity_type: str
    entity_id: int | None
    is_override: bool
    in_prompt: bool


@dataclass(frozen=True, slots=True)
class EligibleDialogueRecord:
    chapter_num: int
    speaker_key: str
    addressee_key: str
    source_speaker_form: str
    source_addressee_form: str
    speaker_entity_id: int | None
    addressee_entity_id: int | None
    register: DialogueRegister
    title_used: str | None
    source_excerpt: str
    russian_excerpt: str
    in_prompt: bool


@dataclass(frozen=True, slots=True)
class EligibleEvidence:
    chapter_num: int
    terms_by_key: Mapping[str, EligibleTerm]
    aliases_by_key: Mapping[str, EligibleTerm]
    dialogue_by_pair: Mapping[tuple[str, str], tuple[EligibleDialogueRecord, ...]]
    prompt_term_keys: frozenset[str]
    prompt_dialogue_pairs: frozenset[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class CandidateStemLink:
    full_source: str
    stem_source: str
    entity_type: str
    earlier_source_seq: int
    full_source_seq: int
    earlier_target_seqs: tuple[int, ...]
    full_target_seqs: tuple[int, ...]
    earlier_target_excerpt: str
    full_target_excerpt: str


@dataclass(frozen=True, slots=True)
class ContinuityFinding:
    finding_id: str
    check_kind: str
    source_para_seqs: tuple[int, ...]
    target_para_seqs: tuple[int, ...]
    source_excerpt: str
    target_excerpt: str
    prior_evidence: str
    expected_target: str
    observed_target: str
    source_term: str
    entity_id: int | None
    provenance_hint: ProvenanceKind
    reason: str


@dataclass(frozen=True, slots=True)
class ConfirmedDefect:
    defect_id: str
    source_stage: str
    issue_type: str
    target_para_seqs: tuple[int, ...]
    source_para_seqs: tuple[int, ...]
    reason: str
    expected_target: str
    observed_target: str
    source_term: str
    entity_id: int | None
    provenance: ProvenanceKind | None
    affects_memory: bool


@dataclass(frozen=True, slots=True)
class AdvisoryReviewItem:
    para_seq: int | None
    issue_type: str
    source_stage: str
    reason: str


@dataclass(frozen=True, slots=True)
class AdvisoryConflictItem:
    entity_id: int | None
    source_term: str
    expected_target: str
    observed_target: str
    reason: str


@dataclass(frozen=True, slots=True)
class ContinuityCheckResult:
    candidate_stem_links: list[CandidateStemLink]
    raw_findings: list[ContinuityFinding]
    focused_review_decisions: list[FocusedReviewDecision]
    confirmed_defects: list[ConfirmedDefect]
    advisory_reviews: list[AdvisoryReviewItem]
    advisory_conflicts: list[AdvisoryConflictItem]


def _normalize(value: str) -> str:
    return normalize_source_key(value)


def _lookup_term(evidence: EligibleEvidence, key: str) -> EligibleTerm | None:
    term = evidence.terms_by_key.get(key)
    if term is not None:
        return term
    return evidence.aliases_by_key.get(key)


def _term_provenance(
    key: str,
    eligible_term: EligibleTerm | None,
    evidence: EligibleEvidence,
) -> ProvenanceKind:
    if eligible_term is None:
        return "missing_evidence"
    if eligible_term.in_prompt or key in evidence.prompt_term_keys:
        return "ignored_prompt_evidence"
    return "retrieval_miss"


def _dialogue_provenance(
    records: Sequence[EligibleDialogueRecord],
    pair_keys: set[tuple[str, str]],
    evidence: EligibleEvidence,
) -> ProvenanceKind:
    if not records:
        return "missing_evidence"
    if any(record.in_prompt for record in records):
        return "ignored_prompt_evidence"
    if any(pair in evidence.prompt_dialogue_pairs for pair in pair_keys):
        return "ignored_prompt_evidence"
    return "retrieval_miss"


def load_eligible_evidence(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    overrides_path: Path,
    prompt_term_keys: Collection[str] = frozenset(),
    prompt_dialogue_pairs: Collection[tuple[str, str]] = frozenset(),
) -> EligibleEvidence:
    normalized_prompt_terms = frozenset(
        key for raw in prompt_term_keys if (key := _normalize(raw))
    )
    normalized_prompt_pairs = frozenset(
        (speaker_key, addressee_key)
        for speaker, addressee in prompt_dialogue_pairs
        if (speaker_key := _normalize(speaker))
        and (addressee_key := _normalize(addressee))
    )

    overrides = load_glossary_overrides(Path(overrides_path))
    override_keys = {_normalize(row.source) for row in overrides if row.source.strip()}
    override_keys.discard("")

    glossary_rows = load_glossary_records(conn)
    glossary_by_id = {record.entity_id: record for record in glossary_rows}
    terms_by_key: dict[str, EligibleTerm] = {}
    for record in glossary_rows:
        key = _normalize(record.source)
        if not key:
            continue
        known_before = (
            record.origin == "seed"
            or record.origin_chapter_num is None
            or record.origin_chapter_num < chapter_num
        )
        if not known_before:
            continue
        terms_by_key[key] = EligibleTerm(
            source_term=record.source,
            target_term=record.target,
            entity_type=record.entity_type,
            entity_id=record.entity_id,
            is_override=False,
            in_prompt=key in normalized_prompt_terms,
        )

    aliases_by_key: dict[str, EligibleTerm] = {}
    for alias in load_alias_records(conn):
        key = _normalize(alias.source_alias)
        if not key or key in override_keys:
            continue
        revealed = (
            alias.entity_id is not None
            and alias.link_chapter_num is not None
            and alias.link_chapter_num < chapter_num
        )
        canonical = glossary_by_id.get(alias.entity_id) if revealed and alias.entity_id else None
        aliases_by_key[key] = EligibleTerm(
            source_term=alias.source_alias,
            target_term=alias.target_alias,
            entity_type=canonical.entity_type if canonical is not None else "other",
            entity_id=alias.entity_id if revealed else None,
            is_override=False,
            in_prompt=key in normalized_prompt_terms,
        )

    for row in overrides:
        key = _normalize(row.source)
        if not key:
            continue
        terms_by_key[key] = EligibleTerm(
            source_term=row.source.strip(),
            target_term=row.target.strip(),
            entity_type=row.entity_type,
            entity_id=None,
            is_override=True,
            in_prompt=key in normalized_prompt_terms,
        )

    grouped_dialogue: dict[tuple[str, str], list[EligibleDialogueRecord]] = {}
    for (
        record_chapter,
        speaker_form,
        addressee_form,
        speaker_entity_id,
        addressee_entity_id,
        register,
        title_used,
        source_excerpt,
        russian_excerpt,
    ) in conn.execute(
        "SELECT chapter_num, source_speaker_form, source_addressee_form, "
        "speaker_entity_id, addressee_entity_id, register, title_used, "
        "source_excerpt, russian_excerpt FROM dialogue_records WHERE chapter_num < ? "
        "ORDER BY chapter_num DESC, record_id DESC",
        (chapter_num,),
    ):
        speaker_key = _normalize(str(speaker_form))
        addressee_key = _normalize(str(addressee_form))
        pair = (speaker_key, addressee_key)
        register_text = str(register)
        register_value = (
            cast(DialogueRegister, register_text)
            if register_text in DIALOGUE_REGISTERS
            else cast(DialogueRegister, "unknown")
        )
        record = EligibleDialogueRecord(
            chapter_num=int(record_chapter),
            speaker_key=speaker_key,
            addressee_key=addressee_key,
            source_speaker_form=str(speaker_form),
            source_addressee_form=str(addressee_form),
            speaker_entity_id=(
                int(speaker_entity_id) if speaker_entity_id is not None else None
            ),
            addressee_entity_id=(
                int(addressee_entity_id) if addressee_entity_id is not None else None
            ),
            register=register_value,
            title_used=clean_optional_text(title_used),
            source_excerpt=str(source_excerpt),
            russian_excerpt=str(russian_excerpt),
            in_prompt=pair in normalized_prompt_pairs,
        )
        grouped_dialogue.setdefault(pair, []).append(record)

    return EligibleEvidence(
        chapter_num=chapter_num,
        terms_by_key=terms_by_key,
        aliases_by_key=aliases_by_key,
        dialogue_by_pair={
            pair: tuple(records) for pair, records in grouped_dialogue.items()
        },
        prompt_term_keys=normalized_prompt_terms,
        prompt_dialogue_pairs=normalized_prompt_pairs,
    )


def _target_seqs_by_source(alignment: AlignmentOut) -> dict[int, tuple[int, ...]]:
    return {
        row.source_seq: tuple(row.target_seqs) for row in alignment.alignments
    }


def _source_seqs_by_target(alignment: AlignmentOut) -> dict[int, tuple[int, ...]]:
    grouped: dict[int, list[int]] = {}
    for row in alignment.alignments:
        for target_seq in row.target_seqs:
            grouped.setdefault(target_seq, []).append(row.source_seq)
    return {target: tuple(sorted(set(sources))) for target, sources in grouped.items()}


def _target_excerpt(target_paragraphs: Sequence[str], seqs: Sequence[int]) -> str:
    return "\n".join(
        target_paragraphs[seq - 1]
        for seq in seqs
        if 1 <= seq <= len(target_paragraphs)
    )


def _fallback_target_seqs(
    mapping: Mapping[int, tuple[int, ...]],
    source_seq: int,
    target_paragraphs: Sequence[str],
) -> tuple[int, ...]:
    mapped = mapping.get(source_seq)
    if mapped:
        return mapped
    if 1 <= source_seq <= len(target_paragraphs):
        return (source_seq,)
    return ()


def _common_prefix_length(left: str, right: str) -> int:
    count = 0
    for left_char, right_char in zip(left, right, strict=False):
        if left_char != right_char:
            break
        count += 1
    return count


def _edit_distance(left: str, right: str) -> int:
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for left_index, left_char in enumerate(left, 1):
        current = [left_index]
        for right_index, right_char in enumerate(right, 1):
            cost = 0 if left_char == right_char else 1
            current.append(
                min(
                    previous[right_index] + 1,
                    current[right_index - 1] + 1,
                    previous[right_index - 1] + cost,
                )
            )
        previous = current
    return previous[-1]


def _is_inflection_of(candidate: str, canonical: str) -> bool:
    cand = candidate.casefold()
    canon = canonical.casefold()
    if not cand or not canon:
        return False
    if cand == canon:
        return True
    if len(canon) < CONTINUITY_INFLECTION_MIN_CANONICAL_LENGTH:
        return cand == canon
    if cand.startswith(canon):
        return len(cand) - len(canon) <= CONTINUITY_INFLECTION_SUFFIX_MARGIN
    prefix = _common_prefix_length(cand, canon)
    return (
        prefix >= len(canon) - CONTINUITY_INFLECTION_PREFIX_SLACK
        and len(cand) >= len(canon)
        and len(cand) - len(canon) <= CONTINUITY_INFLECTION_SUFFIX_MARGIN
    )


def _is_related_target(candidate: str, canonical: str) -> bool:
    if _is_inflection_of(candidate, canonical):
        return True
    cand = candidate.casefold()
    canon = canonical.casefold()
    if not cand or not canon:
        return False
    prefix = _common_prefix_length(cand, canon)
    if prefix < min(CONTINUITY_RELATED_PREFIX_MIN, len(canon)):
        return False
    allowance = max(
        CONTINUITY_RELATED_ALLOWANCE_MIN,
        len(canon) // CONTINUITY_RELATED_ALLOWANCE_DIVISOR,
    )
    return abs(len(cand) - len(canon)) <= allowance and _edit_distance(cand, canon) <= allowance


def _tokenize_words(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


def _loose_token_matches(left: str, right: str) -> bool:
    left_folded = left.casefold()
    right_folded = right.casefold()
    if left_folded == right_folded:
        return True
    if left_folded.startswith(right_folded) or right_folded.startswith(left_folded):
        return True
    prefix = _common_prefix_length(left_folded, right_folded)
    return prefix >= max(
        CONTINUITY_LOOSE_PREFIX_MIN,
        min(len(left_folded), len(right_folded)) - CONTINUITY_LOOSE_PREFIX_SLACK,
    )


def _contains_inflected_rendering(expected: str, text: str) -> bool:
    expected_clean = expected.strip()
    if not expected_clean:
        return True
    if contains_cjk(expected_clean):
        return expected_clean.casefold() in text.casefold()
    expected_tokens = _tokenize_words(expected_clean)
    if not expected_tokens:
        return expected_clean.casefold() in text.casefold()
    text_tokens = _tokenize_words(text)
    if len(expected_tokens) == 1:
        return any(_loose_token_matches(token, expected_tokens[0]) for token in text_tokens)
    window = len(expected_tokens)
    for start in range(len(text_tokens) - window + 1):
        if all(
            _loose_token_matches(text_tokens[start + offset], expected_tokens[offset])
            for offset in range(window)
        ):
            return True
    return False


def _term_occurs(text: str, form: str) -> bool:
    return bool(match_terms_in_text(text, [form]))


def _stem_for_full_name(source_term: str) -> str | None:
    if contains_cjk(source_term):
        if len(source_term) < CONTINUITY_CJK_STEM_MIN_LENGTH:
            return None
        return source_term[:CONTINUITY_CJK_STEM_PREFIX_LENGTH]
    tokens = _tokenize_words(source_term)
    if (
        len(tokens) < CONTINUITY_ALPHA_STEM_MIN_TOKENS
        or len(tokens[0]) < CONTINUITY_ALPHA_STEM_MIN_TOKEN_LENGTH
    ):
        return None
    return tokens[0]


def _full_name_candidates(
    memory: MemoryOut,
    evidence: EligibleEvidence,
) -> list[tuple[str, str, str, int | None]]:
    candidates: dict[str, tuple[str, str, str, int | None]] = {}
    for term in memory.terms:
        if term.type not in ("place", "organization"):
            continue
        key = _normalize(term.source)
        if not key:
            continue
        eligible = _lookup_term(evidence, key)
        expected = eligible.target_term if eligible is not None else term.target.strip()
        candidates[key] = (
            term.source.strip(),
            expected,
            term.type,
            eligible.entity_id if eligible is not None else None,
        )
    for mapping in (evidence.terms_by_key, evidence.aliases_by_key):
        for key, eligible in mapping.items():
            if eligible.entity_type not in ("place", "organization"):
                continue
            if key in candidates:
                source, _, entity_type, entity_id = candidates[key]
                candidates[key] = (
                    source,
                    eligible.target_term.strip(),
                    entity_type,
                    eligible.entity_id if eligible.entity_id is not None else entity_id,
                )
            else:
                candidates[key] = (
                    eligible.source_term.strip(),
                    eligible.target_term.strip(),
                    eligible.entity_type,
                    eligible.entity_id,
                )
    return list(candidates.values())


def detect_stem_lookback_conflicts(
    *,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    memory: MemoryOut,
    evidence: EligibleEvidence,
) -> tuple[list[CandidateStemLink], list[ContinuityFinding]]:
    links: list[CandidateStemLink] = []
    findings: list[ContinuityFinding] = []
    seen_links: set[tuple[str, str, int, int]] = set()
    target_by_source = _target_seqs_by_source(alignment)
    source_list = list(source_paragraphs)
    counter = 0

    for full_source, expected_target, entity_type, entity_id in _full_name_candidates(
        memory, evidence
    ):
        if not full_source or not expected_target:
            continue
        stem_source = _stem_for_full_name(full_source)
        if stem_source is None or stem_source == full_source:
            continue
        full_index: int | None = None
        for index, paragraph in enumerate(source_list):
            if _term_occurs(paragraph.text, full_source):
                full_index = index
                break
        if full_index is None:
            continue
        full_paragraph = source_list[full_index]
        full_target_seqs = _fallback_target_seqs(
            target_by_source, full_paragraph.seq, target_paragraphs
        )
        if not full_target_seqs:
            continue
        full_target_excerpt = _target_excerpt(target_paragraphs, full_target_seqs)
        full_key = _normalize(full_source)
        eligible = _lookup_term(evidence, full_key)
        provenance = _term_provenance(full_key, eligible, evidence)
        resolved_entity_id = (
            entity_id
            if entity_id is not None
            else (eligible.entity_id if eligible is not None else None)
        )

        for paragraph in source_list[:full_index]:
            if not _term_occurs(paragraph.text, stem_source):
                continue
            link_key = (full_source, stem_source, paragraph.seq, full_paragraph.seq)
            if link_key in seen_links:
                continue
            seen_links.add(link_key)
            earlier_target_seqs = _fallback_target_seqs(
                target_by_source, paragraph.seq, target_paragraphs
            )
            earlier_target_excerpt = _target_excerpt(target_paragraphs, earlier_target_seqs)
            links.append(
                CandidateStemLink(
                    full_source=full_source,
                    stem_source=stem_source,
                    entity_type=entity_type,
                    earlier_source_seq=paragraph.seq,
                    full_source_seq=full_paragraph.seq,
                    earlier_target_seqs=earlier_target_seqs,
                    full_target_seqs=full_target_seqs,
                    earlier_target_excerpt=earlier_target_excerpt,
                    full_target_excerpt=full_target_excerpt,
                )
            )
            consistent = any(
                candidate.strip()
                and _contains_inflected_rendering(candidate, earlier_target_excerpt)
                for candidate in (expected_target, full_target_excerpt)
            )
            observed_target = earlier_target_excerpt
            if consistent:
                continue
            counter += 1
            findings.append(
                ContinuityFinding(
                    finding_id=f"stem_lookback-{counter}",
                    check_kind="stem_lookback",
                    source_para_seqs=(paragraph.seq, full_paragraph.seq),
                    target_para_seqs=tuple(
                        dict.fromkeys((*earlier_target_seqs, *full_target_seqs))
                    ),
                    source_excerpt=f"{paragraph.text}\n{full_paragraph.text}",
                    target_excerpt=f"{earlier_target_excerpt}\n{full_target_excerpt}",
                    prior_evidence=expected_target,
                    expected_target=expected_target,
                    observed_target=observed_target,
                    source_term=full_source,
                    entity_id=resolved_entity_id,
                    provenance_hint=provenance,
                    reason=(
                        f"Earlier stem {stem_source!r} target rendering conflicts with "
                        f"full name {full_source!r}"
                    ),
                )
            )
    return links, findings


def _canonical_name_pairs(
    memory: MemoryOut,
    evidence: EligibleEvidence,
) -> list[tuple[str, str, str, int | None]]:
    entries: dict[str, tuple[str, str, str, int | None]] = {}
    for mapping in (evidence.terms_by_key, evidence.aliases_by_key):
        for key, eligible in mapping.items():
            entries[key] = (
                eligible.source_term.strip(),
                eligible.target_term.strip(),
                eligible.entity_type,
                eligible.entity_id,
            )
    for term in memory.terms:
        key = _normalize(term.source)
        if not key or key in entries:
            continue
        entries[key] = (term.source.strip(), term.target.strip(), term.type, None)
    for alias in memory.aliases:
        key = _normalize(alias.source_alias)
        if not key or key in entries:
            continue
        entries[key] = (alias.source_alias.strip(), alias.target_alias.strip(), "other", None)
    return list(entries.values())


def _find_source_pause_occurrences(text: str, name: str) -> list[tuple[int, int]]:
    if len(name) < CONTINUITY_PAUSE_MIN_NAME_LENGTH or not name.strip():
        return []
    cjk = contains_cjk(name)
    prefix_boundary = "" if cjk else r"(?<![A-Za-z0-9_])"
    suffix_boundary = "" if cjk else r"(?![A-Za-z0-9_])"
    spans: list[tuple[int, int]] = []
    for split_index in range(1, len(name)):
        prefix = re.escape(name[:split_index])
        suffix = re.escape(name[split_index:])
        full_restart = re.compile(
            prefix_boundary
            + prefix
            + _SOURCE_PAUSE_PATTERN
            + re.escape(name)
            + suffix_boundary,
            re.IGNORECASE,
        )
        split_pattern = re.compile(
            prefix_boundary + prefix + _SOURCE_PAUSE_PATTERN + suffix + suffix_boundary,
            re.IGNORECASE,
        )
        for pattern in (full_restart, split_pattern):
            for match in pattern.finditer(text):
                spans.append((match.start(), match.end()))
    return sorted(set(spans))


def _is_name_char(char: str) -> bool:
    return char.isalnum() or char in "'’-"


def _target_pause_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    for match in _TARGET_PAUSE_RE.finditer(text):
        before_index = match.start() - 1
        while before_index >= 0 and text[before_index].isspace():
            before_index -= 1
        before_end = before_index + 1
        while before_index >= 0 and _is_name_char(text[before_index]):
            before_index -= 1
        before = text[before_index + 1 : before_end]
        after_index = match.end()
        while after_index < len(text) and text[after_index].isspace():
            after_index += 1
        after_start = after_index
        while after_index < len(text) and _is_name_char(text[after_index]):
            after_index += 1
        after = text[after_start:after_index]
        if not before or not after:
            continue
        before_folded = before.casefold()
        after_folded = after.casefold()
        if len(after) > len(before) and after_folded.startswith(before_folded):
            candidates.append(after)
        else:
            candidates.append(before + after)
    return candidates


def detect_pause_spelling_conflicts(
    *,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    memory: MemoryOut,
    evidence: EligibleEvidence,
) -> list[ContinuityFinding]:
    findings: list[ContinuityFinding] = []
    target_by_source = _target_seqs_by_source(alignment)
    seen: set[tuple[str, int, int, str]] = set()
    counter = 0

    for source_term, canonical_target, _entity_type, entity_id in _canonical_name_pairs(
        memory, evidence
    ):
        if not source_term or not canonical_target:
            continue
        key = _normalize(source_term)
        eligible = _lookup_term(evidence, key)
        provenance = _term_provenance(key, eligible, evidence)
        resolved_entity_id = (
            entity_id
            if entity_id is not None
            else (eligible.entity_id if eligible is not None else None)
        )
        for paragraph in source_paragraphs:
            source_spans = _find_source_pause_occurrences(paragraph.text, source_term)
            if not source_spans:
                continue
            target_seqs = _fallback_target_seqs(
                target_by_source, paragraph.seq, target_paragraphs
            )
            for target_seq in target_seqs:
                if not 1 <= target_seq <= len(target_paragraphs):
                    continue
                target_text = target_paragraphs[target_seq - 1]
                for candidate in _target_pause_candidates(target_text):
                    if not _is_related_target(candidate, canonical_target):
                        continue
                    if _is_inflection_of(candidate, canonical_target):
                        continue
                    finding_key = (key, paragraph.seq, target_seq, candidate.casefold())
                    if finding_key in seen:
                        continue
                    seen.add(finding_key)
                    counter += 1
                    findings.append(
                        ContinuityFinding(
                            finding_id=f"pause_spelling-{counter}",
                            check_kind="pause_spelling",
                            source_para_seqs=(paragraph.seq,),
                            target_para_seqs=(target_seq,),
                            source_excerpt=paragraph.text,
                            target_excerpt=target_text,
                            prior_evidence=canonical_target,
                            expected_target=canonical_target,
                            observed_target=candidate,
                            source_term=source_term,
                            entity_id=resolved_entity_id,
                            provenance_hint=provenance,
                            reason=(
                                f"Paused target fragments do not match canonical spelling "
                                f"{canonical_target!r}"
                            ),
                        )
                    )
    return findings


def _resolve_evidence_entity_id(
    evidence: EligibleEvidence,
    *,
    source_form: str,
    canonical_source: str | None,
) -> int | None:
    for raw in (canonical_source, source_form):
        if raw is None:
            continue
        key = _normalize(raw)
        if not key:
            continue
        term = _lookup_term(evidence, key)
        if term is not None and term.entity_id is not None:
            return term.entity_id
    return None


def _collect_prior_dialogue(evidence: EligibleEvidence) -> list[EligibleDialogueRecord]:
    seen: set[EligibleDialogueRecord] = set()
    records: list[EligibleDialogueRecord] = []
    for grouped in evidence.dialogue_by_pair.values():
        for record in grouped:
            if record in seen:
                continue
            seen.add(record)
            records.append(record)
    return records


def _scene_paragraphs_for_seqs(
    source_paragraphs: Sequence[SourceParagraph],
    seqs: Sequence[int],
) -> list[SourceParagraph]:
    index_by_seq = {
        paragraph.seq: index for index, paragraph in enumerate(source_paragraphs)
    }
    selected: set[int] = set()
    for seq in seqs:
        index = index_by_seq.get(seq)
        if index is None:
            continue
        start = index
        while start > 0 and not source_paragraphs[start - 1].is_scene_break:
            start -= 1
        end = index
        while (
            end + 1 < len(source_paragraphs)
            and not source_paragraphs[end + 1].is_scene_break
        ):
            end += 1
        for scene_index in range(start, end + 1):
            if not source_paragraphs[scene_index].is_scene_break:
                selected.add(scene_index)
    return [source_paragraphs[index] for index in sorted(selected)]


def _has_explicit_address_change(
    source_paragraphs: Sequence[SourceParagraph],
    source_seqs: Sequence[int],
    record_excerpt: str,
) -> bool:
    scene_paragraphs = _scene_paragraphs_for_seqs(source_paragraphs, source_seqs)
    if not source_seqs and not any(
        paragraph.is_scene_break for paragraph in source_paragraphs
    ):
        scene_paragraphs = list(source_paragraphs)
    for text in (record_excerpt, *(paragraph.text for paragraph in scene_paragraphs)):
        if any(pattern.search(text) for pattern in _EXPLICIT_ADDRESS_CHANGE_PATTERNS):
            return True
    return False


def _given_name(form: str, title_used: str | None) -> str:
    form_tokens = [_normalize(token) for token in _tokenize_words(form)]
    if not form:
        return ""
    if title_used:
        title_tokens = {_normalize(token) for token in _tokenize_words(title_used)}
        remaining = [token for token in form_tokens if token not in title_tokens]
        if remaining:
            return " ".join(remaining)
        return ""
    return " ".join(token for token in form_tokens if token)


def _find_source_seqs_for_dialogue(
    source_paragraphs: Sequence[SourceParagraph],
    record: MemoryDialogueRecord,
) -> tuple[int, ...]:
    excerpt = record.source_excerpt.strip()
    excerpt_key = _normalize(excerpt)
    if excerpt_key:
        matched = tuple(
            paragraph.seq
            for paragraph in source_paragraphs
            if excerpt_key in _normalize(paragraph.text)
        )
        if matched:
            return matched
    forms = {
        _normalize(record.source_addressee_form),
        _normalize(record.source_speaker_form),
    }
    forms.discard("")
    return tuple(
        paragraph.seq
        for paragraph in source_paragraphs
        if any(form in _normalize(paragraph.text) for form in forms)
    )


def _find_target_seqs_for_dialogue(
    target_paragraphs: Sequence[str],
    record: MemoryDialogueRecord,
) -> tuple[int, ...]:
    excerpt_key = _normalize(record.russian_excerpt)
    if not excerpt_key:
        return ()
    return tuple(
        seq
        for seq, paragraph in enumerate(target_paragraphs, 1)
        if excerpt_key in _normalize(paragraph)
    )


def detect_register_conflicts(
    *,
    chapter_num: int,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    memory: MemoryOut,
    evidence: EligibleEvidence,
) -> list[ContinuityFinding]:
    findings: list[ContinuityFinding] = []
    target_by_source = _target_seqs_by_source(alignment)
    prior_records = _collect_prior_dialogue(evidence)
    counter = 0

    def build_finding(
        *,
        source_seqs: tuple[int, ...],
        target_seqs: tuple[int, ...],
        source_excerpt: str,
        target_excerpt: str,
        prior_evidence: str,
        expected: str,
        observed: str,
        source_term: str,
        entity_id: int | None,
        provenance: ProvenanceKind,
        reason: str,
    ) -> ContinuityFinding:
        nonlocal counter
        counter += 1
        return ContinuityFinding(
            finding_id=f"register-{counter}",
            check_kind="register",
            source_para_seqs=source_seqs,
            target_para_seqs=target_seqs,
            source_excerpt=source_excerpt,
            target_excerpt=target_excerpt,
            prior_evidence=prior_evidence,
            expected_target=expected,
            observed_target=observed,
            source_term=source_term,
            entity_id=entity_id,
            provenance_hint=provenance,
            reason=reason,
        )

    for record in memory.dialogue_records:
        speaker_key = _normalize(record.source_speaker_form)
        addressee_key = _normalize(record.source_addressee_form)
        speaker_canonical_key = (
            _normalize(record.speaker_canonical_source)
            if record.speaker_canonical_source
            else ""
        )
        addressee_canonical_key = (
            _normalize(record.addressee_canonical_source)
            if record.addressee_canonical_source
            else ""
        )
        speaker_keys = {key for key in (speaker_key, speaker_canonical_key) if key}
        addressee_keys = {
            key for key in (addressee_key, addressee_canonical_key) if key
        }
        speaker_entity_id = _resolve_evidence_entity_id(
            evidence,
            source_form=record.source_speaker_form,
            canonical_source=record.speaker_canonical_source,
        )
        addressee_entity_id = _resolve_evidence_entity_id(
            evidence,
            source_form=record.source_addressee_form,
            canonical_source=record.addressee_canonical_source,
        )
        matched_prior = [
            prior
            for prior in prior_records
            if prior.chapter_num < chapter_num
            and (
                {
                    _normalize(prior.speaker_key),
                    _normalize(prior.source_speaker_form),
                }
                & speaker_keys
                or (
                    speaker_entity_id is not None
                    and prior.speaker_entity_id == speaker_entity_id
                )
            )
            and (
                {
                    _normalize(prior.addressee_key),
                    _normalize(prior.source_addressee_form),
                }
                & addressee_keys
                or (
                    addressee_entity_id is not None
                    and prior.addressee_entity_id == addressee_entity_id
                )
            )
        ]
        if not matched_prior:
            continue
        matched_prior.sort(key=lambda item: item.chapter_num, reverse=True)
        latest = matched_prior[0]
        source_seqs = _find_source_seqs_for_dialogue(source_paragraphs, record)
        explicit_address_change = _has_explicit_address_change(
            source_paragraphs, source_seqs, record.source_excerpt
        )
        target_seqs = tuple(
            dict.fromkeys(
                seq
                for source_seq in source_seqs
                for seq in _fallback_target_seqs(
                    target_by_source, source_seq, target_paragraphs
                )
            )
        )
        if not target_seqs:
            target_seqs = _find_target_seqs_for_dialogue(target_paragraphs, record)
        prior_evidence = " | ".join(
            (
                f"chapter {prior.chapter_num}: {prior.russian_excerpt} "
                f"[register={prior.register}]"
                + (f" [title={prior.title_used}]" if prior.title_used else "")
            )
            for prior in matched_prior[:CONTINUITY_PRIOR_EVIDENCE_LIMIT]
        )
        pair_keys = {
            (speaker_key, addressee_key),
            (speaker_canonical_key, addressee_canonical_key),
            (latest.speaker_key, latest.addressee_key),
        }
        pair_keys.discard(("", ""))
        provenance = _dialogue_provenance(matched_prior, pair_keys, evidence)
        resolved_addressee_id = (
            addressee_entity_id
            if addressee_entity_id is not None
            else latest.addressee_entity_id
        )

        if (
            not explicit_address_change
            and record.register in ("mixed", "unknown")
            and latest.register in ("ty", "vy", "plural")
        ):
            findings.append(
                build_finding(
                    source_seqs=source_seqs,
                    target_seqs=target_seqs,
                    source_excerpt=record.source_excerpt,
                    target_excerpt=record.russian_excerpt,
                    prior_evidence=prior_evidence,
                    expected=latest.register,
                    observed=record.register,
                    source_term=record.source_addressee_form,
                    entity_id=resolved_addressee_id,
                    provenance=provenance,
                    reason=(
                        "Ambiguous attribution or unresolved address register "
                        "for dialogue pair"
                    ),
                )
            )

        if (
            not explicit_address_change
            and latest.register in ("ty", "vy")
            and record.register in ("ty", "vy")
            and latest.register != record.register
        ):
            findings.append(
                build_finding(
                    source_seqs=source_seqs,
                    target_seqs=target_seqs,
                    source_excerpt=record.source_excerpt,
                    target_excerpt=record.russian_excerpt,
                    prior_evidence=prior_evidence,
                    expected=latest.register,
                    observed=record.register,
                    source_term=record.source_addressee_form,
                    entity_id=resolved_addressee_id,
                    provenance=provenance,
                    reason=(
                        f"Unmotivated address register switch from {latest.register} "
                        f"to {record.register}"
                    ),
                )
            )

        prior_title_record = next(
            (
                prior
                for prior in matched_prior
                if prior.title_used is not None and prior.title_used.strip()
            ),
            None,
        )
        current_title = (
            record.title_used.strip()
            if record.title_used is not None and record.title_used.strip()
            else None
        )
        if (
            prior_title_record is not None
            and current_title is not None
            and _normalize(prior_title_record.title_used or "") != _normalize(current_title)
        ):
            findings.append(
                build_finding(
                    source_seqs=source_seqs,
                    target_seqs=target_seqs,
                    source_excerpt=record.source_excerpt,
                    target_excerpt=record.russian_excerpt,
                    prior_evidence=prior_evidence,
                    expected=prior_title_record.title_used or "",
                    observed=current_title,
                    source_term=record.source_addressee_form,
                    entity_id=resolved_addressee_id,
                    provenance=provenance,
                    reason=(
                        f"Title change in address from {prior_title_record.title_used!r} "
                        f"to {current_title!r}"
                    ),
                )
            )

        prior_given = _given_name(
            prior_title_record.source_addressee_form
            if prior_title_record is not None
            and prior_title_record.source_addressee_form
            else latest.source_addressee_form,
            prior_title_record.title_used if prior_title_record is not None else None,
        )
        current_given = _given_name(record.source_addressee_form, current_title)
        if (
            prior_given
            and current_given
            and prior_given != current_given
            and prior_given not in current_given
            and current_given not in prior_given
        ):
            findings.append(
                build_finding(
                    source_seqs=source_seqs,
                    target_seqs=target_seqs,
                    source_excerpt=record.source_excerpt,
                    target_excerpt=record.russian_excerpt,
                    prior_evidence=prior_evidence,
                    expected=prior_given,
                    observed=current_given,
                    source_term=record.source_addressee_form,
                    entity_id=resolved_addressee_id,
                    provenance=provenance,
                    reason=(
                        f"Given name change in address from {prior_given!r} "
                        f"to {current_given!r}"
                    ),
                )
            )
    return findings


def _is_valid_russian_dialogue_punctuation(text: str) -> bool:
    return any(pattern.search(text) for pattern in _ROSENTHAL_DIALOGUE_PATTERNS)


def filter_q140_surface_defects(
    defects: Sequence[SurfaceDefect],
    *,
    target_paragraphs: Sequence[str],
    target_lang: str,
    alignment: AlignmentOut,
) -> list[ConfirmedDefect]:
    confirmed: list[ConfirmedDefect] = []
    source_by_target = _source_seqs_by_target(alignment)
    russian = is_russian_target(target_lang)
    for index, defect in enumerate(defects, 1):
        if not 1 <= defect.para_seq <= len(target_paragraphs):
            continue
        if (
            russian
            and defect.defect_type == "merged_dialogue"
            and _is_valid_russian_dialogue_punctuation(defect.excerpt)
        ):
            continue
        confirmed.append(
            ConfirmedDefect(
                defect_id=f"surface-{defect.para_seq}-{index}",
                source_stage="surface",
                issue_type=defect.defect_type,
                target_para_seqs=(defect.para_seq,),
                source_para_seqs=source_by_target.get(defect.para_seq, ()),
                reason=defect.reason,
                expected_target="",
                observed_target=defect.excerpt,
                source_term="",
                entity_id=None,
                provenance=None,
                affects_memory=defect.defect_type in ("corrupted_word", "merged_dialogue"),
            )
        )
    return confirmed


def _clip_text(value: str, max_chars: int | None) -> str:
    if max_chars is None or len(value) <= max_chars:
        return value
    return value[: max_chars - 1] + "…"


def _render_focused_review_payload(
    *,
    chapter_num: int,
    target_lang: str,
    findings: Sequence[ContinuityFinding],
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    max_chars: int | None,
) -> str:
    root = ElementTree.Element("focused_review_request")
    ElementTree.SubElement(root, "chapter_number").text = str(chapter_num)
    ElementTree.SubElement(root, "target_language").text = target_lang.strip()
    findings_node = ElementTree.SubElement(root, "findings")
    source_by_seq = {paragraph.seq: paragraph for paragraph in source_paragraphs}
    for finding in findings:
        node = ElementTree.SubElement(
            findings_node,
            "finding",
            {"id": finding.finding_id, "check_kind": finding.check_kind},
        )
        ElementTree.SubElement(node, "source_term").text = finding.source_term
        ElementTree.SubElement(node, "expected_target").text = finding.expected_target
        ElementTree.SubElement(node, "observed_target").text = finding.observed_target
        ElementTree.SubElement(node, "provenance").text = finding.provenance_hint
        ElementTree.SubElement(node, "reason").text = finding.reason
        source_node = ElementTree.SubElement(node, "source_passages")
        included_source = False
        for seq in finding.source_para_seqs:
            paragraph = source_by_seq.get(seq)
            if paragraph is None:
                continue
            included_source = True
            ElementTree.SubElement(
                source_node, "paragraph", {"seq": str(seq)}
            ).text = _clip_text(paragraph.text, max_chars)
        if not included_source and finding.source_excerpt:
            ElementTree.SubElement(source_node, "excerpt").text = _clip_text(
                finding.source_excerpt, max_chars
            )
        target_node = ElementTree.SubElement(node, "target_passages")
        included_target = False
        for seq in finding.target_para_seqs:
            if not 1 <= seq <= len(target_paragraphs):
                continue
            included_target = True
            ElementTree.SubElement(
                target_node, "paragraph", {"seq": str(seq)}
            ).text = _clip_text(target_paragraphs[seq - 1], max_chars)
        if not included_target and finding.target_excerpt:
            ElementTree.SubElement(target_node, "excerpt").text = _clip_text(
                finding.target_excerpt, max_chars
            )
        ElementTree.SubElement(node, "source_excerpt").text = _clip_text(
            finding.source_excerpt, max_chars
        )
        ElementTree.SubElement(node, "target_excerpt").text = _clip_text(
            finding.target_excerpt, max_chars
        )
        ElementTree.SubElement(node, "prior_target_evidence").text = _clip_text(
            finding.prior_evidence, max_chars
        )
    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="unicode")


def build_focused_review_payload(
    *,
    chapter_num: int,
    target_lang: str,
    findings: Sequence[ContinuityFinding],
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
) -> str:
    if input_budget <= 0:
        raise ValueError("input_budget must be greater than zero")
    full = _render_focused_review_payload(
        chapter_num=chapter_num,
        target_lang=target_lang,
        findings=findings,
        source_paragraphs=source_paragraphs,
        target_paragraphs=target_paragraphs,
        max_chars=None,
    )
    if estimate_tokens(full) <= input_budget:
        return full
    clipped = full
    for max_chars in FOCUSED_REVIEW_PAYLOAD_TRUNCATION_CHARS:
        clipped = _render_focused_review_payload(
            chapter_num=chapter_num,
            target_lang=target_lang,
            findings=findings,
            source_paragraphs=source_paragraphs,
            target_paragraphs=target_paragraphs,
            max_chars=max_chars,
        )
        if estimate_tokens(clipped) <= input_budget:
            return clipped
    return clipped


def run_focused_source_review(
    *,
    client: OmpClient,
    model_selector: str,
    chapter_num: int,
    target_lang: str,
    findings: Sequence[ContinuityFinding],
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
) -> FocusedReviewOut:
    if not findings:
        return FocusedReviewOut()
    payload = build_focused_review_payload(
        chapter_num=chapter_num,
        target_lang=target_lang,
        findings=findings,
        source_paragraphs=source_paragraphs,
        target_paragraphs=target_paragraphs,
        input_budget=input_budget,
    )
    with as_file(get_package_resource("prompts", "focused_review.md")) as prompt_path:
        result = client.call_structured(
            model_selector=model_selector,
            system_prompt_path=prompt_path,
            user_prompt=payload,
            schema_model=FocusedReviewOut,
            stage="focused_review",
        )
    return result.data


def _confirmed_continuity_defects(
    findings: Sequence[ContinuityFinding],
    decisions: Sequence[FocusedReviewDecision],
) -> list[ConfirmedDefect]:
    confirmed: list[ConfirmedDefect] = []
    by_id = {decision.finding_id: decision for decision in decisions}
    for finding in findings:
        decision = by_id.get(finding.finding_id)
        if decision is None or not decision.confirmed:
            continue
        reason = decision.reason or finding.reason
        expected = decision.expected_target or finding.expected_target
        confirmed.append(
            ConfirmedDefect(
                defect_id=f"continuity-{finding.finding_id}",
                source_stage="continuity",
                issue_type=finding.check_kind,
                target_para_seqs=finding.target_para_seqs,
                source_para_seqs=finding.source_para_seqs,
                reason=str(reason),
                expected_target=str(expected),
                observed_target=finding.observed_target,
                source_term=finding.source_term,
                entity_id=finding.entity_id,
                provenance=decision.provenance,
                affects_memory=True,
            )
        )
    return confirmed


def run_continuity_and_surface_checks(
    *,
    client: OmpClient,
    model_selector: str,
    chapter_num: int,
    target_lang: str,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    alignment: AlignmentOut,
    memory: MemoryOut,
    evidence: EligibleEvidence,
    input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
) -> ContinuityCheckResult:
    links, stem_findings = detect_stem_lookback_conflicts(
        source_paragraphs=source_paragraphs,
        target_paragraphs=target_paragraphs,
        alignment=alignment,
        memory=memory,
        evidence=evidence,
    )
    pause_findings = detect_pause_spelling_conflicts(
        source_paragraphs=source_paragraphs,
        target_paragraphs=target_paragraphs,
        alignment=alignment,
        memory=memory,
        evidence=evidence,
    )
    register_findings = detect_register_conflicts(
        chapter_num=chapter_num,
        source_paragraphs=source_paragraphs,
        target_paragraphs=target_paragraphs,
        alignment=alignment,
        memory=memory,
        evidence=evidence,
    )
    raw_findings = [*stem_findings, *pause_findings, *register_findings]
    focused_out = FocusedReviewOut()
    if raw_findings:
        focused_out = run_focused_source_review(
            client=client,
            model_selector=model_selector,
            chapter_num=chapter_num,
            target_lang=target_lang,
            findings=raw_findings,
            source_paragraphs=source_paragraphs,
            target_paragraphs=target_paragraphs,
            input_budget=input_budget,
        )
    confirmed = _confirmed_continuity_defects(raw_findings, focused_out.decisions)
    confirmed.extend(
        filter_q140_surface_defects(
            memory.continuity_check.surface_defects,
            target_paragraphs=target_paragraphs,
            target_lang=target_lang,
            alignment=alignment,
        )
    )
    return ContinuityCheckResult(
        candidate_stem_links=links,
        raw_findings=raw_findings,
        focused_review_decisions=list(focused_out.decisions),
        confirmed_defects=confirmed,
        advisory_reviews=[],
        advisory_conflicts=[],
    )
