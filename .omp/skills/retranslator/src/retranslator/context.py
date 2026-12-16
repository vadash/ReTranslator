import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Literal

from retranslator.constants import (
    LANE_DIALOGUE_MAX_TOKENS,
    LANE_GLOSSARY_MAX_TOKENS,
    LANE_PREVIOUS_ENDING_MAX_TOKENS,
    LANE_SUMMARY_L0_MAX_CHAPTERS,
    LANE_SUMMARY_L0_MAX_TOKENS,
)
from retranslator.export import GlossaryRow, normalize_source_key
from retranslator.glossary import match_terms_in_text
from retranslator.sectioning import estimate_tokens

_GLOSSARY_PRIORITY_RANK = {"override": 0, "matched": 1, "alias": 2, "recent": 3}
_PROFILE_FIELDS: tuple[Literal["gender", "speech", "address_rules"], ...] = (
    "gender",
    "speech",
    "address_rules",
)


@dataclass(frozen=True, slots=True)
class BookContext:
    target_lang: str
    title: str | None = None
    author: str | None = None
    source_lang: str | None = None
    chapter_num: int | None = None


@dataclass(frozen=True, slots=True)
class GlossaryContextEntry:
    source: str
    target: str
    entity_type: str
    priority: Literal["override", "matched", "alias", "recent"]
    notes: str | None = None
    gender: str | None = None
    speech: str | None = None
    address_rules: str | None = None
    facts: tuple[str, ...] = ()
    canonical_source: str | None = None
    canonical_target: str | None = None


@dataclass(frozen=True, slots=True)
class DialogueContextEntry:
    chapter_num: int
    speaker: str
    addressee: str
    register: str
    title_used: str | None
    source_excerpt: str
    target_excerpt: str
    is_pair_match: bool

    def format_header(self) -> str:
        if self.title_used:
            return f"{self.speaker} → {self.addressee} [{self.register}; {self.title_used}]"
        return f"{self.speaker} → {self.addressee} [{self.register}]"


@dataclass(frozen=True, slots=True)
class HistorySummaryEntry:
    chapter_num: int
    heading: str | None
    summary: str


@dataclass(frozen=True, slots=True)
class ChapterContext:
    book: BookContext
    style_text: str
    glossary_entries: tuple[GlossaryContextEntry, ...]
    history_summaries: tuple[HistorySummaryEntry, ...]
    earlier_dialogue: tuple[DialogueContextEntry, ...]
    previous_translation_paragraphs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _GlossaryRecord:
    entity_id: int
    entity_type: str
    source: str
    target: str
    notes: str | None
    gender: str | None
    speech: str | None
    address_rules: str | None
    origin: str
    origin_chapter_num: int | None


@dataclass(frozen=True, slots=True)
class _AliasRecord:
    alias_id: int
    entity_id: int | None
    source_alias: str
    target_alias: str
    link_chapter_num: int | None


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def glossary_entry_token_cost(entry: GlossaryContextEntry) -> int:
    parts = [entry.source, entry.target, entry.entity_type]
    for value in (
        entry.canonical_source,
        entry.canonical_target,
        entry.gender,
        entry.speech,
        entry.address_rules,
        entry.notes,
    ):
        if value:
            parts.append(value)
    parts.extend(fact for fact in entry.facts if fact)
    return estimate_tokens(" ".join(parts), framing_overhead=0)


def dialogue_entry_token_cost(entry: DialogueContextEntry) -> int:
    text = f"{entry.format_header()}\n{entry.source_excerpt}\n{entry.target_excerpt}"
    return estimate_tokens(text, framing_overhead=0)


def history_entry_token_cost(entry: HistorySummaryEntry) -> int:
    text = f"{entry.heading}\n{entry.summary}" if entry.heading else entry.summary
    return estimate_tokens(text, framing_overhead=0)


def _strip_verbose(entry: GlossaryContextEntry) -> GlossaryContextEntry:
    return replace(
        entry,
        notes=None,
        gender=None,
        speech=None,
        address_rules=None,
        facts=(),
    )


def _apply_candidate(
    current: GlossaryContextEntry,
    candidate: GlossaryContextEntry,
    remaining: int,
) -> tuple[GlossaryContextEntry, int]:
    delta = glossary_entry_token_cost(candidate) - glossary_entry_token_cost(current)
    if delta <= remaining:
        return candidate, remaining - delta
    return current, remaining


def _enrich_selected(
    originals: Sequence[GlossaryContextEntry],
    selected: list[GlossaryContextEntry],
    remaining: int,
) -> tuple[list[GlossaryContextEntry], int]:
    for field in _PROFILE_FIELDS:
        for index, original in enumerate(originals):
            value: str | None = getattr(original, field)
            if value is None:
                continue
            candidate = replace(selected[index], **{field: value})
            selected[index], remaining = _apply_candidate(
                selected[index], candidate, remaining
            )
    for index, original in enumerate(originals):
        if original.notes is None:
            continue
        candidate = replace(selected[index], notes=original.notes)
        selected[index], remaining = _apply_candidate(selected[index], candidate, remaining)
    for index, original in enumerate(originals):
        for fact in original.facts:
            candidate = replace(selected[index], facts=(*selected[index].facts, fact))
            selected[index], remaining = _apply_candidate(
                selected[index], candidate, remaining
            )
    return selected, remaining


def _pack_glossary_group(
    entries: Sequence[GlossaryContextEntry],
    remaining: int,
) -> tuple[list[GlossaryContextEntry], int]:
    originals: list[GlossaryContextEntry] = []
    packed: list[GlossaryContextEntry] = []
    for entry in entries:
        stripped = _strip_verbose(entry)
        cost = glossary_entry_token_cost(stripped)
        if cost > remaining:
            continue
        originals.append(entry)
        packed.append(stripped)
        remaining -= cost
    return _enrich_selected(originals, packed, remaining)


def pack_glossary_lane(
    entries: Sequence[GlossaryContextEntry],
    max_tokens: int,
) -> tuple[GlossaryContextEntry, ...]:
    if max_tokens <= 0:
        return ()
    ordered = sorted(entries, key=lambda entry: _GLOSSARY_PRIORITY_RANK[entry.priority])
    deduped: list[GlossaryContextEntry] = []
    seen_keys: set[str] = set()
    for entry in ordered:
        key = normalize_source_key(entry.source)
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)
        deduped.append(entry)

    important = [entry for entry in deduped if entry.priority != "recent"]
    recent = [entry for entry in deduped if entry.priority == "recent"]
    selected_packed, remaining = _pack_glossary_group(important, max_tokens)
    recent_packed, _ = _pack_glossary_group(recent, remaining)
    return tuple(selected_packed + recent_packed)


def pack_previous_translation_lane(
    paragraphs: Sequence[str],
    max_tokens: int,
) -> tuple[str, ...]:
    if max_tokens <= 0 or not paragraphs:
        return ()
    remaining = max_tokens
    kept_reversed: list[str] = []
    for paragraph in reversed(paragraphs):
        cost = estimate_tokens(paragraph, framing_overhead=0)
        if cost > remaining:
            break
        kept_reversed.append(paragraph)
        remaining -= cost
    kept_reversed.reverse()
    return tuple(kept_reversed)


def pack_dialogue_lane(
    entries: Sequence[DialogueContextEntry],
    max_tokens: int,
) -> tuple[DialogueContextEntry, ...]:
    if max_tokens <= 0:
        return ()
    ordered = [entry for entry in entries if entry.is_pair_match]
    ordered.extend(entry for entry in entries if not entry.is_pair_match)
    remaining = max_tokens
    kept: list[DialogueContextEntry] = []
    for entry in ordered:
        cost = dialogue_entry_token_cost(entry)
        if cost > remaining:
            continue
        kept.append(entry)
        remaining -= cost
    return tuple(kept)


def pack_history_lane(
    entries: Sequence[HistorySummaryEntry],
    max_tokens: int,
) -> tuple[HistorySummaryEntry, ...]:
    if max_tokens <= 0 or not entries:
        return ()
    remaining = max_tokens
    expected_chapter: int | None = None
    kept_reversed: list[HistorySummaryEntry] = []
    for entry in reversed(entries):
        if expected_chapter is not None and entry.chapter_num != expected_chapter:
            break
        cost = history_entry_token_cost(entry)
        if cost > remaining:
            break
        kept_reversed.append(entry)
        remaining -= cost
        expected_chapter = entry.chapter_num - 1
    kept_reversed.reverse()
    return tuple(kept_reversed)


def _load_book_context(conn: sqlite3.Connection, *, chapter_num: int) -> BookContext:
    row = conn.execute(
        "SELECT title, author, source_lang, target_lang FROM book_meta WHERE id = 1"
    ).fetchone()
    if row is None:
        return BookContext(target_lang="", chapter_num=chapter_num)
    title, author, source_lang, target_lang = row
    return BookContext(
        target_lang=(str(target_lang) if target_lang is not None else "").strip(),
        title=_clean_optional(title),
        author=_clean_optional(author),
        source_lang=_clean_optional(source_lang),
        chapter_num=chapter_num,
    )


def _load_glossary_records(conn: sqlite3.Connection) -> list[_GlossaryRecord]:
    records: list[_GlossaryRecord] = []
    for (
        entity_id,
        entity_type,
        source,
        target,
        notes,
        gender,
        speech,
        address_rules,
        origin,
        origin_chapter_num,
    ) in conn.execute(
        "SELECT entity_id, type, source, target, notes, gender, speech, address_rules, "
        "origin, origin_chapter_num FROM glossary ORDER BY entity_id"
    ):
        records.append(
            _GlossaryRecord(
                entity_id=int(entity_id),
                entity_type=str(entity_type),
                source=str(source),
                target=str(target),
                notes=_clean_optional(notes),
                gender=_clean_optional(gender),
                speech=_clean_optional(speech),
                address_rules=_clean_optional(address_rules),
                origin=str(origin),
                origin_chapter_num=(
                    int(origin_chapter_num) if origin_chapter_num is not None else None
                ),
            )
        )
    return records


def _load_alias_records(conn: sqlite3.Connection) -> list[_AliasRecord]:
    records: list[_AliasRecord] = []
    for (
        alias_id,
        entity_id,
        source_alias,
        target_alias,
        link_chapter_num,
    ) in conn.execute(
        "SELECT alias_id, entity_id, source_alias, target_alias, link_chapter_num "
        "FROM glossary_aliases ORDER BY alias_id"
    ):
        records.append(
            _AliasRecord(
                alias_id=int(alias_id),
                entity_id=int(entity_id) if entity_id is not None else None,
                source_alias=str(source_alias),
                target_alias=str(target_alias),
                link_chapter_num=(
                    int(link_chapter_num) if link_chapter_num is not None else None
                ),
            )
        )
    return records


def _load_facts(conn: sqlite3.Connection, *, chapter_num: int) -> dict[int, tuple[str, ...]]:
    grouped: dict[int, list[str]] = {}
    for entity_id, fact_text in conn.execute(
        "SELECT entity_id, fact_text FROM character_facts WHERE chapter_num < ? "
        "ORDER BY chapter_num DESC, fact_id DESC",
        (chapter_num,),
    ):
        grouped.setdefault(int(entity_id), []).append(str(fact_text))
    return {entity_id: tuple(facts) for entity_id, facts in grouped.items()}


def _load_active_entities(
    conn: sqlite3.Connection, *, chapter_num: int
) -> list[int]:
    return [
        int(entity_id)
        for (entity_id,) in conn.execute(
            "SELECT entity_id FROM chapter_entities WHERE chapter_num < ? "
            "GROUP BY entity_id ORDER BY MAX(chapter_num) DESC, entity_id ASC",
            (chapter_num,),
        )
    ]


def _build_glossary_lane(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    source_text: str,
    overrides: Sequence[GlossaryRow],
    max_tokens: int,
) -> tuple[tuple[GlossaryContextEntry, ...], set[str], set[int]]:
    override_by_key: dict[str, GlossaryRow] = {}
    for row in overrides:
        key = normalize_source_key(row.source)
        if key and key not in override_by_key:
            override_by_key[key] = row

    glossary_rows = _load_glossary_records(conn)
    glossary_by_key: dict[str, _GlossaryRecord] = {}
    glossary_by_id: dict[int, _GlossaryRecord] = {}
    for record in glossary_rows:
        glossary_by_key[normalize_source_key(record.source)] = record
        glossary_by_id[record.entity_id] = record

    alias_rows = _load_alias_records(conn)
    alias_by_key: dict[str, _AliasRecord] = {}
    for alias in alias_rows:
        alias_by_key[normalize_source_key(alias.source_alias)] = alias

    facts_by_entity = _load_facts(conn, chapter_num=chapter_num)
    active_entities = _load_active_entities(conn, chapter_num=chapter_num)
    active_before = set(active_entities)

    blocked_entity_ids: set[int] = set()
    candidates: list[str] = [row.source for row in override_by_key.values()]
    candidates.extend(row.source for row in glossary_rows)
    candidates.extend(alias.source_alias for alias in alias_rows)
    matched_forms = match_terms_in_text(source_text, candidates)

    matched_keys: set[str] = set()
    eligible_entity_ids: set[int] = set()
    emitted_entity_ids: set[int] = set()
    resolved_keys: set[str] = set()
    override_entries: list[GlossaryContextEntry] = []
    matched_entries: list[GlossaryContextEntry] = []
    alias_entries: list[GlossaryContextEntry] = []

    for form in matched_forms:
        key = normalize_source_key(form)
        if not key:
            continue
        matched_keys.add(key)
        if key in resolved_keys:
            continue
        resolved_keys.add(key)

        override = override_by_key.get(key)
        if override is not None:
            override_entries.append(
                GlossaryContextEntry(
                    source=override.source.strip(),
                    target=override.target.strip(),
                    entity_type=override.entity_type,
                    priority="override",
                    notes=_clean_optional(override.notes),
                )
            )
            shadowed_row = glossary_by_key.get(key)
            if shadowed_row is not None:
                emitted_entity_ids.add(shadowed_row.entity_id)
            shadowed_alias = alias_by_key.get(key)
            if shadowed_alias is not None and shadowed_alias.entity_id is not None:
                blocked_entity_ids.add(shadowed_alias.entity_id)
            continue

        row = glossary_by_key.get(key)
        alias = alias_by_key.get(key)
        if alias is not None:
            canonical = (
                glossary_by_id.get(alias.entity_id)
                if alias.entity_id is not None
                else None
            )
            revealed = (
                alias.entity_id is not None
                and alias.link_chapter_num is not None
                and alias.link_chapter_num < chapter_num
                and canonical is not None
            )
            if revealed and canonical is not None:
                # Revealed Alias mapping links to its canonical entity even when a
                # pre-reveal standalone glossary row exists for the same form.
                combined_facts = facts_by_entity.get(canonical.entity_id, ())
                if row is not None and row.entity_id != canonical.entity_id:
                    standalone_facts = facts_by_entity.get(row.entity_id, ())
                    combined_facts = tuple(dict.fromkeys((*combined_facts, *standalone_facts)))
                alias_entries.append(
                    GlossaryContextEntry(
                        source=alias.source_alias,
                        target=alias.target_alias,
                        entity_type=canonical.entity_type,
                        priority="alias",
                        notes=canonical.notes,
                        gender=canonical.gender,
                        speech=canonical.speech,
                        address_rules=canonical.address_rules,
                        facts=combined_facts,
                        canonical_source=canonical.source,
                        canonical_target=canonical.target,
                    )
                )
                eligible_entity_ids.add(canonical.entity_id)
                emitted_entity_ids.add(canonical.entity_id)
                blocked_entity_ids.add(canonical.entity_id)
                if row is not None:
                    eligible_entity_ids.add(row.entity_id)
                    emitted_entity_ids.add(row.entity_id)
                continue
            if row is None or not (
                row.origin == "seed"
                or row.origin_chapter_num is None
                or row.origin_chapter_num < chapter_num
                or row.entity_id in active_before
            ):
                alias_entries.append(
                    GlossaryContextEntry(
                        source=alias.source_alias,
                        target=alias.target_alias,
                        entity_type="other",
                        priority="alias",
                    )
                )
                if alias.entity_id is not None:
                    blocked_entity_ids.add(alias.entity_id)
                continue
            # Pre-reveal standalone glossary row introduced strictly before N keeps its own
            # standalone facts/profile while withholding the future canonical entity link.
            if alias.entity_id is not None:
                blocked_entity_ids.add(alias.entity_id)

        if row is not None:
            known_before = (
                row.origin == "seed"
                or row.origin_chapter_num is None
                or row.origin_chapter_num < chapter_num
                or row.entity_id in active_before
            )
            matched_entries.append(
                GlossaryContextEntry(
                    source=row.source,
                    target=row.target,
                    entity_type=row.entity_type,
                    priority="matched",
                    notes=row.notes if known_before else None,
                    gender=row.gender if known_before else None,
                    speech=row.speech if known_before else None,
                    address_rules=row.address_rules if known_before else None,
                    facts=facts_by_entity.get(row.entity_id, ()),
                )
            )
            eligible_entity_ids.add(row.entity_id)
            emitted_entity_ids.add(row.entity_id)

    recent_entries: list[GlossaryContextEntry] = []
    for entity_id in active_entities:
        if entity_id in emitted_entity_ids or entity_id in blocked_entity_ids:
            continue
        record = glossary_by_id.get(entity_id)
        if record is None or record.entity_type != "character":
            continue
        key = normalize_source_key(record.source)
        if not key or key in resolved_keys:
            continue
        override = override_by_key.get(key)
        recent_entries.append(
            GlossaryContextEntry(
                source=override.source.strip() if override is not None else record.source,
                target=override.target.strip() if override is not None else record.target,
                entity_type=override.entity_type if override is not None else record.entity_type,
                priority="recent",
                notes=(
                    _clean_optional(override.notes) or record.notes
                    if override is not None
                    else record.notes
                ),
                gender=record.gender,
                speech=record.speech,
                address_rules=record.address_rules,
                facts=facts_by_entity.get(entity_id, ()),
            )
        )

    packed = pack_glossary_lane(
        (*override_entries, *matched_entries, *alias_entries, *recent_entries),
        max_tokens,
    )
    return packed, matched_keys, eligible_entity_ids


def _build_previous_translation_lane(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    max_tokens: int,
) -> tuple[str, ...]:
    if chapter_num <= 1 or max_tokens <= 0:
        return ()
    row = conn.execute(
        "SELECT final_prose FROM chapters WHERE chapter_num = ?",
        (chapter_num - 1,),
    ).fetchone()
    if row is None or row[0] is None:
        return ()
    raw = str(row[0])
    if not raw.strip():
        return ()
    from retranslator.translation import decode_prose_paragraphs

    return pack_previous_translation_lane(decode_prose_paragraphs(raw), max_tokens)


def _build_dialogue_lane(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    matched_keys: set[str],
    eligible_entity_ids: set[int],
    max_tokens: int,
) -> tuple[DialogueContextEntry, ...]:
    if max_tokens <= 0:
        return ()
    entries: list[DialogueContextEntry] = []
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
        "speaker_entity_id, addressee_entity_id, register, title_used, source_excerpt, "
        "russian_excerpt FROM dialogue_records WHERE chapter_num < ? "
        "ORDER BY chapter_num DESC, record_id DESC",
        (chapter_num,),
    ):
        speaker_matches = normalize_source_key(str(speaker_form)) in matched_keys or (
            speaker_entity_id is not None and int(speaker_entity_id) in eligible_entity_ids
        )
        if not speaker_matches:
            continue
        addressee_matches = normalize_source_key(str(addressee_form)) in matched_keys or (
            addressee_entity_id is not None
            and int(addressee_entity_id) in eligible_entity_ids
        )
        entries.append(
            DialogueContextEntry(
                chapter_num=int(record_chapter),
                speaker=str(speaker_form),
                addressee=str(addressee_form),
                register=str(register),
                title_used=_clean_optional(title_used),
                source_excerpt=str(source_excerpt),
                target_excerpt=str(russian_excerpt),
                is_pair_match=addressee_matches,
            )
        )
    return pack_dialogue_lane(entries, max_tokens)


def _build_history_lane(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    max_tokens: int,
    max_chapters: int,
) -> tuple[HistorySummaryEntry, ...]:
    if max_tokens <= 0 or max_chapters <= 0 or chapter_num <= 1:
        return ()
    lower = max(1, chapter_num - max_chapters)
    entries_reversed: list[HistorySummaryEntry] = []
    for candidate in range(chapter_num - 1, lower - 1, -1):
        row = conn.execute(
            "SELECT original_heading, translated_heading, summary_l0 "
            "FROM chapters WHERE chapter_num = ?",
            (candidate,),
        ).fetchone()
        if row is None:
            break
        original_heading, translated_heading, summary_l0 = row
        summary = (str(summary_l0) if summary_l0 is not None else "").strip()
        if not summary:
            break
        heading = _clean_optional(
            str(translated_heading)
            if translated_heading is not None and str(translated_heading).strip()
            else (str(original_heading) if original_heading is not None else None)
        )
        entries_reversed.append(
            HistorySummaryEntry(
                chapter_num=candidate,
                heading=heading,
                summary=summary,
            )
        )
    entries_reversed.reverse()
    return pack_history_lane(entries_reversed, max_tokens)


def build_chapter_context(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    source_text: str,
    overrides: Sequence[GlossaryRow] = (),
    style_text: str = "",
    glossary_max_tokens: int = LANE_GLOSSARY_MAX_TOKENS,
    previous_ending_max_tokens: int = LANE_PREVIOUS_ENDING_MAX_TOKENS,
    dialogue_max_tokens: int = LANE_DIALOGUE_MAX_TOKENS,
    summary_l0_max_tokens: int = LANE_SUMMARY_L0_MAX_TOKENS,
    summary_l0_max_chapters: int = LANE_SUMMARY_L0_MAX_CHAPTERS,
) -> ChapterContext:
    book = _load_book_context(conn, chapter_num=chapter_num)
    glossary_entries, matched_keys, eligible_entity_ids = _build_glossary_lane(
        conn,
        chapter_num=chapter_num,
        source_text=source_text,
        overrides=overrides,
        max_tokens=glossary_max_tokens,
    )
    previous_translation = _build_previous_translation_lane(
        conn,
        chapter_num=chapter_num,
        max_tokens=previous_ending_max_tokens,
    )
    earlier_dialogue = _build_dialogue_lane(
        conn,
        chapter_num=chapter_num,
        matched_keys=matched_keys,
        eligible_entity_ids=eligible_entity_ids,
        max_tokens=dialogue_max_tokens,
    )
    history_summaries = _build_history_lane(
        conn,
        chapter_num=chapter_num,
        max_tokens=summary_l0_max_tokens,
        max_chapters=summary_l0_max_chapters,
    )
    return ChapterContext(
        book=book,
        style_text=style_text,
        glossary_entries=glossary_entries,
        history_summaries=history_summaries,
        earlier_dialogue=earlier_dialogue,
        previous_translation_paragraphs=previous_translation,
    )
