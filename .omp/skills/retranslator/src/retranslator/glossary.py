import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from retranslator.contracts import MemoryOut, MemoryTerm
from retranslator.export import (
    GlossaryRow,
    load_glossary_overrides,
    load_style_guide,
    normalize_source_key,
)
from retranslator.store import WorkspacePaths

_CJK_RANGES = (
    (0x3000, 0x303F),
    (0x3040, 0x30FF),
    (0x31F0, 0x31FF),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xAC00, 0xD7AF),
    (0xF900, 0xFAFF),
    (0xFF00, 0xFFEF),
    (0x20000, 0x2FA1F),
)


@dataclass(frozen=True, slots=True)
class UserOverlays:
    overrides: tuple[GlossaryRow, ...]
    style_text: str


@dataclass(frozen=True, slots=True)
class MemoryCommitResult:
    added_terms: int
    added_aliases: int
    linked_aliases: int
    conflicts_logged: int
    pruned_entities: int
    pruned_aliases: int


@dataclass(slots=True)
class GlossaryRecord:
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


@dataclass(slots=True)
class AliasRecord:
    alias_id: int
    entity_id: int | None
    source_alias: str
    target_alias: str
    link_chapter_num: int | None


def load_user_overlays(paths: WorkspacePaths) -> UserOverlays:
    overrides = tuple(load_glossary_overrides(paths.overrides_path))
    style_text = load_style_guide(paths.style_path)
    return UserOverlays(overrides=overrides, style_text=style_text)


def clean_optional_text(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def load_glossary_records(conn: sqlite3.Connection) -> list[GlossaryRecord]:
    records: list[GlossaryRecord] = []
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
            GlossaryRecord(
                entity_id=int(entity_id),
                entity_type=str(entity_type),
                source=str(source),
                target=str(target),
                notes=clean_optional_text(notes),
                gender=clean_optional_text(gender),
                speech=clean_optional_text(speech),
                address_rules=clean_optional_text(address_rules),
                origin=str(origin),
                origin_chapter_num=(
                    int(origin_chapter_num) if origin_chapter_num is not None else None
                ),
            )
        )
    return records


def load_alias_records(conn: sqlite3.Connection) -> list[AliasRecord]:
    records: list[AliasRecord] = []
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
            AliasRecord(
                alias_id=int(alias_id),
                entity_id=int(entity_id) if entity_id is not None else None,
                source_alias=str(source_alias),
                target_alias=str(target_alias),
                link_chapter_num=(int(link_chapter_num) if link_chapter_num is not None else None),
            )
        )
    return records


def _in_cjk_ranges(code_point: int) -> bool:
    return any(low <= code_point <= high for low, high in _CJK_RANGES)


def _contains_cjk(text: str) -> bool:
    return any(_in_cjk_ranges(ord(char)) for char in text)


def _case_pattern(text: str) -> str:
    parts: list[str] = []
    for char in text:
        if char.isupper():
            parts.append(re.escape(char))
        elif char.islower():
            upper = char.upper()
            if upper != char:
                parts.append(f"(?:{re.escape(char)}|{re.escape(upper)})")
            else:
                parts.append(re.escape(char))
        else:
            parts.append(re.escape(char))
    return "".join(parts)


def _english_surface_variants(form: str) -> list[str]:
    variants = [form]
    seen = {form}

    def add(value: str) -> None:
        if value not in seen:
            seen.add(value)
            variants.append(value)

    add(form + "'s")
    add(form + "’s")
    folded = form.casefold()
    if folded.endswith("s"):
        add(form + "'")
        add(form + "’")
    if len(form) >= 2 and folded.endswith("y") and folded[-2] not in "aeiou":
        plural = form[:-1] + "ies"
    elif folded.endswith(("s", "x", "z", "ch", "sh")):
        plural = form + "es"
    else:
        plural = form + "s"
    add(plural)
    add(plural + "'")
    add(plural + "’")
    return variants


def match_terms_in_text(text: str, candidates: Sequence[str]) -> list[str]:
    """Return distinct candidate forms matched in appearance order.

    CJK forms use non-overlapping longest-match-first scanning. English forms
    require ASCII word boundaries, respect uppercase letters in the candidate,
    and accept regular plurals plus straight and curly apostrophe possessives.
    """
    entries: list[tuple[int, str, str]] = []
    seen_forms: set[str] = set()
    for candidate in candidates:
        form = candidate.strip()
        if not form or form in seen_forms:
            continue
        seen_forms.add(form)
        if _contains_cjk(form):
            entries.append((len(form), form, re.escape(form)))
            continue
        for variant in _english_surface_variants(form):
            pattern = r"(?<![A-Za-z0-9_])" + _case_pattern(variant) + r"(?![A-Za-z0-9_])"
            entries.append((len(variant), form, pattern))
    if not entries:
        return []
    entries.sort(key=lambda entry: -entry[0])
    group_names = [f"g{index}" for index in range(len(entries))]
    combined = "|".join(
        f"(?P<{group_names[index]}>{entry[2]})" for index, entry in enumerate(entries)
    )
    matched: list[str] = []
    matched_set: set[str] = set()
    for match in re.finditer(combined, text):
        group_name = match.lastgroup
        if group_name is None:
            continue
        index = int(group_name[1:])
        form = entries[index][1]
        if form not in matched_set:
            matched_set.add(form)
            matched.append(form)
    return matched


def _load_glossary_records(conn: sqlite3.Connection) -> dict[str, GlossaryRecord]:
    return {normalize_source_key(record.source): record for record in load_glossary_records(conn)}


def _load_alias_records(conn: sqlite3.Connection) -> dict[str, AliasRecord]:
    return {
        normalize_source_key(record.source_alias): record for record in load_alias_records(conn)
    }


def _resolve_entity_id(
    glossary_by_key: dict[str, GlossaryRecord], source: str | None
) -> int | None:
    if source is None:
        return None
    key = normalize_source_key(source)
    if not key:
        return None
    record = glossary_by_key.get(key)
    return record.entity_id if record is not None else None


def _log_conflict(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    entity_id: int | None,
    source_term: str,
    expected_target: str,
    observed_target: str,
    reason: str,
) -> None:
    conn.execute(
        "INSERT INTO glossary_conflicts "
        "(chapter_num, entity_id, source_term, expected_target, observed_target, "
        "reason, status) VALUES (?, ?, ?, ?, ?, ?, 'open')",
        (chapter_num, entity_id, source_term, expected_target, observed_target, reason),
    )


def _fill_missing_profile(
    conn: sqlite3.Connection, record: GlossaryRecord, term: MemoryTerm
) -> None:
    updates: list[str] = []
    values: list[str] = []
    fields = (
        ("notes", record.notes, term.notes),
        ("gender", record.gender, term.gender),
        ("speech", record.speech, term.speech),
        ("address_rules", record.address_rules, term.address_rules),
    )
    for column, existing, proposed in fields:
        if existing is not None and existing.strip():
            continue
        value = clean_optional_text(proposed)
        if value is None:
            continue
        updates.append(f"{column} = ?")
        values.append(value)
    if updates:
        conn.execute(
            f"UPDATE glossary SET {', '.join(updates)} WHERE entity_id = ?",
            (*values, record.entity_id),
        )


def _apply_terms(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    memory: MemoryOut,
    origin: Literal["auto", "seed"],
    glossary_by_key: dict[str, GlossaryRecord],
) -> tuple[set[int], int, int]:
    active_eids: set[int] = set()
    added = 0
    conflicts = 0
    seen_keys: set[str] = set()
    for term in memory.terms:
        source = term.source.strip()
        target = term.target.strip()
        if not source or not target:
            continue
        key = normalize_source_key(source)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        record = glossary_by_key.get(key)
        if record is None:
            cursor = conn.execute(
                "INSERT INTO glossary "
                "(type, source, target, notes, gender, speech, address_rules, "
                "first_seen_chapter, last_seen_chapter, occurrences, origin, "
                "origin_chapter_num) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (
                    term.type,
                    source,
                    target,
                    clean_optional_text(term.notes),
                    clean_optional_text(term.gender),
                    clean_optional_text(term.speech),
                    clean_optional_text(term.address_rules),
                    chapter_num,
                    chapter_num,
                    origin,
                    chapter_num,
                ),
            )
            entity_id = cursor.lastrowid
            assert isinstance(entity_id, int)
            record = GlossaryRecord(
                entity_id=entity_id,
                entity_type=term.type,
                source=source,
                target=target,
                notes=clean_optional_text(term.notes),
                gender=clean_optional_text(term.gender),
                speech=clean_optional_text(term.speech),
                address_rules=clean_optional_text(term.address_rules),
                origin=origin,
                origin_chapter_num=chapter_num,
            )
            glossary_by_key[key] = record
            added += 1
        else:
            _fill_missing_profile(conn, record, term)
            if target != record.target:
                _log_conflict(
                    conn,
                    chapter_num=chapter_num,
                    entity_id=record.entity_id,
                    source_term=record.source,
                    expected_target=record.target,
                    observed_target=target,
                    reason="target_mismatch",
                )
                conflicts += 1
        active_eids.add(record.entity_id)
    return active_eids, added, conflicts


def _insert_alias(
    conn: sqlite3.Connection,
    *,
    entity_id: int | None,
    source_alias: str,
    target_alias: str,
    origin: Literal["auto", "seed"],
    chapter_num: int,
    link_chapter_num: int | None,
) -> int:
    cursor = conn.execute(
        "INSERT INTO glossary_aliases "
        "(entity_id, source_alias, target_alias, origin, origin_chapter_num, "
        "link_chapter_num) VALUES (?, ?, ?, ?, ?, ?)",
        (
            entity_id,
            source_alias,
            target_alias,
            origin,
            chapter_num,
            link_chapter_num,
        ),
    )
    alias_id = cursor.lastrowid
    assert isinstance(alias_id, int)
    return alias_id


def _apply_aliases(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    memory: MemoryOut,
    origin: Literal["auto", "seed"],
    glossary_by_key: dict[str, GlossaryRecord],
) -> tuple[set[int], set[int], int, int, int]:
    active_eids: set[int] = set()
    touched_alias_ids: set[int] = set()
    added = 0
    linked = 0
    conflicts = 0
    aliases_by_key = _load_alias_records(conn)
    seen_keys: set[str] = set()
    for alias in memory.aliases:
        source_alias = alias.source_alias.strip()
        target_alias = alias.target_alias.strip()
        if not source_alias or not target_alias:
            continue
        key = normalize_source_key(source_alias)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        canonical_eid = _resolve_entity_id(glossary_by_key, alias.canonical_source)
        existing = aliases_by_key.get(key)
        if existing is not None:
            touched_alias_ids.add(existing.alias_id)
            if target_alias != existing.target_alias:
                standalone = glossary_by_key.get(key)
                is_standalone_reveal = (
                    standalone is not None
                    and canonical_eid is not None
                    and standalone.entity_id != canonical_eid
                    and existing.link_chapter_num == chapter_num
                )
                conflict_eid = (
                    existing.entity_id if existing.entity_id is not None else canonical_eid
                )
                _log_conflict(
                    conn,
                    chapter_num=chapter_num,
                    entity_id=conflict_eid,
                    source_term=existing.source_alias,
                    expected_target=existing.target_alias,
                    observed_target=target_alias,
                    reason=(
                        "alias_reveal_target_mismatch"
                        if is_standalone_reveal
                        else "alias_target_mismatch"
                    ),
                )
                conflicts += 1
            if canonical_eid is not None:
                if existing.entity_id is None:
                    cursor = conn.execute(
                        "UPDATE glossary_aliases SET entity_id = ?, link_chapter_num = ? "
                        "WHERE alias_id = ? AND entity_id IS NULL",
                        (canonical_eid, chapter_num, existing.alias_id),
                    )
                    if cursor.rowcount:
                        linked += 1
                        existing.entity_id = canonical_eid
                        existing.link_chapter_num = chapter_num
                elif existing.entity_id != canonical_eid:
                    _log_conflict(
                        conn,
                        chapter_num=chapter_num,
                        entity_id=existing.entity_id,
                        source_term=existing.source_alias,
                        expected_target=existing.target_alias,
                        observed_target=target_alias,
                        reason="alias_relink_conflict",
                    )
                    conflicts += 1
                active_eids.add(
                    existing.entity_id if existing.entity_id is not None else canonical_eid
                )
            continue
        standalone = glossary_by_key.get(key)
        if standalone is not None:
            reveal = canonical_eid is not None and standalone.entity_id != canonical_eid
            if target_alias != standalone.target:
                _log_conflict(
                    conn,
                    chapter_num=chapter_num,
                    entity_id=canonical_eid if reveal else standalone.entity_id,
                    source_term=source_alias,
                    expected_target=standalone.target,
                    observed_target=target_alias,
                    reason=("alias_reveal_target_mismatch" if reveal else "alias_target_mismatch"),
                )
                conflicts += 1
            if reveal:
                assert canonical_eid is not None
                alias_id = _insert_alias(
                    conn,
                    entity_id=canonical_eid,
                    source_alias=source_alias,
                    target_alias=standalone.target,
                    origin=origin,
                    chapter_num=chapter_num,
                    link_chapter_num=chapter_num,
                )
                touched_alias_ids.add(alias_id)
                added += 1
                active_eids.add(canonical_eid)
            elif canonical_eid is not None:
                active_eids.add(canonical_eid)
            continue
        if canonical_eid is None:
            alias_id = _insert_alias(
                conn,
                entity_id=None,
                source_alias=source_alias,
                target_alias=target_alias,
                origin=origin,
                chapter_num=chapter_num,
                link_chapter_num=None,
            )
            touched_alias_ids.add(alias_id)
            added += 1
        else:
            alias_id = _insert_alias(
                conn,
                entity_id=canonical_eid,
                source_alias=source_alias,
                target_alias=target_alias,
                origin=origin,
                chapter_num=chapter_num,
                link_chapter_num=chapter_num,
            )
            touched_alias_ids.add(alias_id)
            added += 1
            active_eids.add(canonical_eid)
    return active_eids, touched_alias_ids, added, linked, conflicts


def _dialogue_entity_id(
    glossary_by_key: dict[str, GlossaryRecord],
    *,
    canonical_source: str | None,
    form: str,
) -> int | None:
    if canonical_source is not None:
        return _resolve_entity_id(glossary_by_key, canonical_source)
    return _resolve_entity_id(glossary_by_key, form)


def _apply_chapter_rows(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    memory: MemoryOut,
    origin: Literal["auto", "seed"],
    glossary_by_key: dict[str, GlossaryRecord],
    active_eids: set[int],
) -> None:
    for source in memory.chapter_entities:
        entity_id = _resolve_entity_id(glossary_by_key, source)
        if entity_id is not None:
            active_eids.add(entity_id)
    for fact in memory.character_facts:
        entity_id = _resolve_entity_id(glossary_by_key, fact.character_source)
        if entity_id is None:
            continue
        conn.execute(
            "INSERT INTO character_facts (entity_id, chapter_num, fact_text, origin) "
            "VALUES (?, ?, ?, ?)",
            (entity_id, chapter_num, fact.fact_text, origin),
        )
        active_eids.add(entity_id)
    for record in memory.dialogue_records:
        speaker_id = _dialogue_entity_id(
            glossary_by_key,
            canonical_source=record.speaker_canonical_source,
            form=record.source_speaker_form,
        )
        addressee_id = _dialogue_entity_id(
            glossary_by_key,
            canonical_source=record.addressee_canonical_source,
            form=record.source_addressee_form,
        )
        conn.execute(
            "INSERT INTO dialogue_records "
            "(chapter_num, source_speaker_form, source_addressee_form, "
            "speaker_entity_id, addressee_entity_id, register, title_used, "
            "source_excerpt, russian_excerpt, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                chapter_num,
                record.source_speaker_form,
                record.source_addressee_form,
                speaker_id,
                addressee_id,
                record.register,
                record.title_used,
                record.source_excerpt,
                record.russian_excerpt,
                origin,
            ),
        )
        if speaker_id is not None:
            active_eids.add(speaker_id)
        if addressee_id is not None:
            active_eids.add(addressee_id)
    for entity_id in sorted(active_eids):
        conn.execute(
            "INSERT OR IGNORE INTO chapter_entities (chapter_num, entity_id) VALUES (?, ?)",
            (chapter_num, entity_id),
        )


def _prune_alias_orphans(
    conn: sqlite3.Connection, *, chapter_num: int, touched_alias_ids: set[int]
) -> int:
    candidates = conn.execute(
        "SELECT alias_id, source_alias, link_chapter_num FROM glossary_aliases "
        "WHERE origin = 'auto' AND origin_chapter_num = ?",
        (chapter_num,),
    ).fetchall()
    if not candidates:
        return 0
    other_chapter_forms: set[str] = set()
    for speaker_form, addressee_form in conn.execute(
        "SELECT source_speaker_form, source_addressee_form FROM dialogue_records "
        "WHERE chapter_num <> ?",
        (chapter_num,),
    ):
        other_chapter_forms.add(normalize_source_key(speaker_form))
        other_chapter_forms.add(normalize_source_key(addressee_form))
    pruned = 0
    for alias_id, source_alias, link_chapter_num in candidates:
        if alias_id in touched_alias_ids:
            continue
        if link_chapter_num is not None and link_chapter_num != chapter_num:
            continue
        if normalize_source_key(source_alias) in other_chapter_forms:
            continue
        conn.execute("DELETE FROM glossary_aliases WHERE alias_id = ?", (alias_id,))
        pruned += 1
    return pruned


def _entity_is_referenced(conn: sqlite3.Connection, *, entity_id: int) -> bool:
    row = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM chapter_entities WHERE entity_id = ?) "
        "OR EXISTS(SELECT 1 FROM character_facts WHERE entity_id = ?) "
        "OR EXISTS(SELECT 1 FROM dialogue_records "
        "WHERE speaker_entity_id = ? OR addressee_entity_id = ?) "
        "OR EXISTS(SELECT 1 FROM glossary_conflicts WHERE entity_id = ?) "
        "OR EXISTS(SELECT 1 FROM glossary_aliases WHERE entity_id = ?)",
        (entity_id, entity_id, entity_id, entity_id, entity_id, entity_id),
    ).fetchone()
    return bool(row[0]) if row is not None else False


def _prune_glossary_orphans(conn: sqlite3.Connection, *, chapter_num: int) -> int:
    candidates = conn.execute(
        "SELECT entity_id FROM glossary WHERE origin = 'auto' AND origin_chapter_num = ?",
        (chapter_num,),
    ).fetchall()
    pruned = 0
    for (entity_id,) in candidates:
        if _entity_is_referenced(conn, entity_id=entity_id):
            continue
        conn.execute("DELETE FROM glossary WHERE entity_id = ?", (entity_id,))
        pruned += 1
    return pruned


def _refresh_seen_stats(conn: sqlite3.Connection) -> None:
    conn.execute(
        "UPDATE glossary SET "
        "occurrences = (SELECT COUNT(*) FROM chapter_entities ce "
        "WHERE ce.entity_id = glossary.entity_id), "
        "first_seen_chapter = (SELECT MIN(ce.chapter_num) FROM chapter_entities ce "
        "WHERE ce.entity_id = glossary.entity_id), "
        "last_seen_chapter = (SELECT MAX(ce.chapter_num) FROM chapter_entities ce "
        "WHERE ce.entity_id = glossary.entity_id)"
    )


def apply_chapter_memory_replacement(
    conn: sqlite3.Connection,
    *,
    chapter_num: int,
    memory: MemoryOut,
    origin: Literal["auto", "seed"] = "auto",
) -> MemoryCommitResult:
    """Replace chapter memory idempotently inside the caller's transaction.

    Disk overrides are intentionally never written into book.db. Existing glossary
    targets are never overwritten, and Alias mapping ownership links are additive.
    """
    for table in (
        "character_facts",
        "dialogue_records",
        "chapter_entities",
        "glossary_conflicts",
        "review_queue",
    ):
        conn.execute(f"DELETE FROM {table} WHERE chapter_num = ?", (chapter_num,))
    conn.execute(
        "UPDATE chapters SET summary_l0 = ? WHERE chapter_num = ?",
        (memory.summary_l0.strip() or None, chapter_num),
    )

    glossary_by_key = _load_glossary_records(conn)
    term_active, added_terms, term_conflicts = _apply_terms(
        conn,
        chapter_num=chapter_num,
        memory=memory,
        origin=origin,
        glossary_by_key=glossary_by_key,
    )
    alias_active, touched_alias_ids, added_aliases, linked_aliases, alias_conflicts = (
        _apply_aliases(
            conn,
            chapter_num=chapter_num,
            memory=memory,
            origin=origin,
            glossary_by_key=glossary_by_key,
        )
    )
    active_eids = term_active | alias_active
    _apply_chapter_rows(
        conn,
        chapter_num=chapter_num,
        memory=memory,
        origin=origin,
        glossary_by_key=glossary_by_key,
        active_eids=active_eids,
    )
    pruned_aliases = _prune_alias_orphans(
        conn, chapter_num=chapter_num, touched_alias_ids=touched_alias_ids
    )
    pruned_entities = _prune_glossary_orphans(conn, chapter_num=chapter_num)
    _refresh_seen_stats(conn)
    return MemoryCommitResult(
        added_terms=added_terms,
        added_aliases=added_aliases,
        linked_aliases=linked_aliases,
        conflicts_logged=term_conflicts + alias_conflicts,
        pruned_entities=pruned_entities,
        pruned_aliases=pruned_aliases,
    )
