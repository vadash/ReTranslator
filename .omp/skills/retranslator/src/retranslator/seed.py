import itertools
import json
import re
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from retranslator import export, glossary, lifecycle, memory, prepare, runner, store
from retranslator.omp_client import OmpClient
from retranslator.translation import decode_prose_paragraphs


class SeedAlignmentError(ValueError):
    def __init__(self, diagnostics: str | Sequence[str]) -> None:
        if isinstance(diagnostics, str):
            self.diagnostics: tuple[str, ...] = (diagnostics,)
        else:
            self.diagnostics = tuple(diagnostics)
        super().__init__("; ".join(self.diagnostics))


@dataclass(frozen=True, slots=True)
class PreparedChapterRef:
    chapter_num: int
    original_heading: str
    volume_heading: str | None
    section_kind: str
    origin: str
    translation_status: str
    translated_heading: str | None
    final_prose: str | None


@dataclass(frozen=True, slots=True)
class ParsedSeedChapter:
    index: int
    heading: str
    volume_heading: str | None
    section_kind: str
    paragraphs: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SeedChapterMatch:
    chapter_num: int
    original_heading: str
    seed_heading: str
    paragraphs: tuple[str, ...]
    already_seeded: bool = False


@dataclass(frozen=True, slots=True)
class SeedGlossaryResult:
    book_path: Path
    source_path: Path
    imported_count: int
    updated_count: int
    glossary_path: Path
    glossary_entry_count: int
    backup_path: Path

    def format_summary(self) -> str:
        return "\n".join(
            [
                f"Seed glossary: {self.source_path}",
                (
                    f"Imported {self.imported_count} and updated {self.updated_count} "
                    f"terms into {self.glossary_path} "
                    f"({self.glossary_entry_count} entries)"
                ),
                f"Backup: {self.backup_path}",
            ]
        )


@dataclass(frozen=True, slots=True)
class SeedChaptersResult:
    book_path: Path
    source_path: Path
    seeded_chapters: tuple[int, ...]
    skipped_already_seeded: tuple[int, ...]
    backup_path: Path
    published: bool
    txt_path: Path | None
    glossary_path: Path | None

    def format_summary(self) -> str:
        lines = [
            (
                f"Seeded {len(self.seeded_chapters)} chapters from {self.source_path}: "
                f"{self.book_path}"
            ),
            f"Seeded chapter numbers: {list(self.seeded_chapters)}",
        ]
        if self.skipped_already_seeded:
            lines.append(f"Already seeded chapter numbers: {list(self.skipped_already_seeded)}")
        lines.append(f"Backup: {self.backup_path}")
        if self.published:
            lines.extend([f"Published: {self.txt_path}", f"Glossary: {self.glossary_path}"])
        else:
            lines.append("Not published; export target was locked or unwritable.")
        return "\n".join(lines)


_CN_NUMBER = r"[零〇一二三四五六七八九十百千万两\d]+"
_CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000}
_CN_CHAPTER_HEADING = re.compile(rf"^第(?P<number>{_CN_NUMBER})[章节回]")
_CN_VOLUME_HEADING = re.compile(rf"^第(?P<number>{_CN_NUMBER})[卷部]")
_CHAPTER_REST = re.compile(r"^(?:chapter|глава)\s+(?P<rest>.+)$", re.IGNORECASE)
_VOLUME_REST = re.compile(r"^(?:volume|book|part|том|книга|часть)\s+(?P<rest>.+)", re.IGNORECASE)
_ROMAN_VALUES = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
_SPELLED_VALUES: dict[str, int] = {}


def _register_spelled(words: str, value: int) -> None:
    for word in words.split():
        _SPELLED_VALUES[word] = value


for _word, _value in (
    ("one", 1),
    ("two", 2),
    ("three", 3),
    ("four", 4),
    ("five", 5),
    ("six", 6),
    ("seven", 7),
    ("eight", 8),
    ("nine", 9),
    ("ten", 10),
    ("eleven", 11),
    ("twelve", 12),
    ("thirteen", 13),
    ("fourteen", 14),
    ("fifteen", 15),
    ("sixteen", 16),
    ("seventeen", 17),
    ("eighteen", 18),
    ("nineteen", 19),
    ("twenty", 20),
    ("thirty", 30),
    ("forty", 40),
    ("fifty", 50),
    ("sixty", 60),
    ("seventy", 70),
    ("eighty", 80),
    ("ninety", 90),
    ("hundred", 100),
    ("thousand", 1000),
    ("first", 1),
    ("second", 2),
    ("third", 3),
    ("fourth", 4),
    ("fifth", 5),
    ("sixth", 6),
    ("seventh", 7),
    ("eighth", 8),
    ("ninth", 9),
    ("tenth", 10),
):
    _register_spelled(_word, _value)
for _words, _value in (
    ("один одна одно одни", 1),
    ("два две", 2),
    ("три", 3),
    ("четыре", 4),
    ("пять", 5),
    ("шесть", 6),
    ("семь", 7),
    ("восемь", 8),
    ("девять", 9),
    ("десять", 10),
    ("одиннадцать", 11),
    ("двенадцать", 12),
    ("тринадцать", 13),
    ("четырнадцать", 14),
    ("пятнадцать", 15),
    ("шестнадцать", 16),
    ("семнадцать", 17),
    ("восемнадцать", 18),
    ("девятнадцать", 19),
    ("двадцать", 20),
    ("тридцать", 30),
    ("сорок", 40),
    ("пятьдесят", 50),
    ("шестьдесят", 60),
    ("семьдесят", 70),
    ("восемьдесят", 80),
    ("девяносто", 90),
    ("сто", 100),
    ("двести", 200),
    ("триста", 300),
    ("четыреста", 400),
    ("пятьсот", 500),
):
    _register_spelled(_words, _value)

_RU_ORDINAL_ENDINGS = ("ый", "ой", "ая", "ое", "ые")
for _stems, _value in (
    (("перв",), 1),
    (("втор",), 2),
    (("четверт", "четвёрт"), 4),
    (("пят",), 5),
    (("шест",), 6),
    (("седьм",), 7),
    (("восьм",), 8),
    (("девят",), 9),
    (("десят",), 10),
    (("одиннадцат",), 11),
    (("двенадцат",), 12),
    (("тринадцат",), 13),
    (("четырнадцат",), 14),
    (("пятнадцат",), 15),
    (("шестнадцат",), 16),
    (("семнадцат",), 17),
    (("восемнадцат",), 18),
    (("девятнадцат",), 19),
    (("двадцат",), 20),
):
    for _stem in _stems:
        for _ending in _RU_ORDINAL_ENDINGS:
            _SPELLED_VALUES[_stem + _ending] = _value
for _ending in ("ий", "ья", "ье", "ьи"):
    _SPELLED_VALUES["трет" + _ending] = 3


def _parse_chinese_number(token: str) -> int | None:
    if token.isascii() and token.isdigit():
        return int(token)
    total = 0
    section = 0
    number = 0
    for char in token:
        digit = _CN_DIGITS.get(char)
        if digit is not None:
            number = digit
            continue
        unit = _CN_UNITS.get(char)
        if unit is not None:
            if number == 0:
                number = 1
            section += number * unit
            number = 0
            continue
        if char == "万":
            section += number
            total += (section or 1) * 10_000
            section = 0
            number = 0
            continue
        return None
    value = total + section + number
    return value if value > 0 else None


def _parse_roman(token: str) -> int | None:
    upper = token.upper()
    if not upper or any(char not in _ROMAN_VALUES for char in upper):
        return None
    total = 0
    previous = 0
    for char in reversed(upper):
        value = _ROMAN_VALUES[char]
        if value < previous:
            total -= value
        else:
            total += value
            previous = value
    return total if total > 0 else None


def _parse_number_phrase(rest: str) -> int | None:
    text = rest.lstrip()
    if not text:
        return None
    digit_match = re.match(r"^(\d+)\b", text)
    if digit_match:
        return int(digit_match.group(1))
    token_match = re.match(r"^[^\s.:;,!?()\[\]«»\"'—-]+", text)
    if token_match:
        roman = _parse_roman(token_match.group(0))
        if roman is not None:
            return roman
    total = 0
    current = 0
    consumed = False
    for part in re.split(r"[\s\-]+", text):
        cleaned = part.strip(".,:;!?()[]«»\"'")
        if not cleaned:
            break
        lowered = cleaned.casefold()
        value = _SPELLED_VALUES.get(lowered)
        if value is None:
            break
        consumed = True
        if lowered == "hundred":
            current = (current or 1) * 100
        elif lowered in ("thousand", "тысяча"):
            total += (current or 1) * 1000
            current = 0
        else:
            current += value
    if not consumed:
        return None
    return total + current


def _printed_chapter_number(heading: str) -> int | None:
    text = heading.strip()
    chinese = _CN_CHAPTER_HEADING.match(text)
    if chinese is not None:
        return _parse_chinese_number(chinese.group("number"))
    latin = _CHAPTER_REST.match(text)
    if latin is not None:
        return _parse_number_phrase(latin.group("rest"))
    return None


def _printed_volume_number(heading: str) -> int | None:
    text = heading.strip()
    chinese = _CN_VOLUME_HEADING.match(text)
    if chinese is not None:
        return _parse_chinese_number(chinese.group("number"))
    latin = _VOLUME_REST.match(text)
    if latin is not None:
        return _parse_number_phrase(latin.group("rest"))
    return None


def _normalize_heading(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


def _volume_headings_match(prepared_volume: str | None, seed_volume: str | None) -> bool:
    if not prepared_volume or not seed_volume:
        return False
    if _normalize_heading(prepared_volume) == _normalize_heading(seed_volume):
        return True
    prepared_number = _printed_volume_number(prepared_volume)
    seed_number = _printed_volume_number(seed_volume)
    return prepared_number is not None and prepared_number == seed_number


def parse_seed_chapters(text: str) -> list[ParsedSeedChapter]:
    chapters: list[ParsedSeedChapter] = []
    volume_heading: str | None = None
    current_heading: str | None = None
    current_kind = ""
    current_volume: str | None = None
    current_start_line = 0
    paragraphs: list[str] = []

    def finish_current() -> None:
        nonlocal current_heading, paragraphs
        if current_heading is None:
            return
        if not paragraphs:
            raise SeedAlignmentError(
                f"line {current_start_line}: chapter heading {current_heading!r} has no prose"
            )
        chapters.append(
            ParsedSeedChapter(
                index=len(chapters) + 1,
                heading=current_heading,
                volume_heading=current_volume,
                section_kind=current_kind,
                paragraphs=tuple(paragraphs),
            )
        )
        current_heading = None
        paragraphs = []

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    for line_num, raw_line in enumerate(normalized.split("\n"), start=1):
        line = raw_line.strip()
        if line_num == 1:
            line = line.lstrip("\ufeff").strip()
        if not line:
            continue
        if prepare._VOLUME.match(line):
            if current_heading is not None:
                finish_current()
            volume_heading = line
            continue
        kind = prepare._section_kind(line)
        if kind is not None:
            if current_heading is not None:
                finish_current()
            current_heading = line
            current_kind = kind
            current_volume = volume_heading
            current_start_line = line_num
            paragraphs = []
            continue
        if current_heading is None:
            raise SeedAlignmentError(
                f"line {line_num}: unheaded prose before first chapter heading: {line[:80]!r}"
            )
        paragraphs.append(line)
    if current_heading is not None:
        finish_current()
    return chapters


def align_seed_chapters(
    prepared: Sequence[PreparedChapterRef],
    parsed: Sequence[ParsedSeedChapter],
) -> list[SeedChapterMatch]:
    if not parsed:
        raise SeedAlignmentError(["seed file contains no chapter headings"])
    if not prepared:
        raise SeedAlignmentError(["prepared book has no chapters"])
    if len(parsed) > len(prepared):
        raise SeedAlignmentError(
            [
                (
                    f"seed file has {len(parsed)} chapters but prepared book has only "
                    f"{len(prepared)} chapters"
                )
            ]
        )

    seed_numbers: list[int | None] = []
    order_errors: list[str] = []
    previous_number: int | None = None
    current_volume_key = ""
    for seed_chapter in parsed:
        heading = seed_chapter.heading.strip()
        number = _printed_chapter_number(heading)
        seed_numbers.append(number)
        volume_key = _normalize_heading(seed_chapter.volume_heading)
        if volume_key != current_volume_key:
            current_volume_key = volume_key
            previous_number = None
        if number is None:
            continue
        if previous_number is not None:
            if number == previous_number:
                order_errors.append(
                    f"seed chapter {seed_chapter.index}: duplicate chapter number {number} "
                    f"({heading!r})"
                )
            elif number < previous_number:
                order_errors.append(
                    f"seed chapter {seed_chapter.index}: out-of-order chapter number {number} "
                    f"after {previous_number} ({heading!r})"
                )
            elif number > previous_number + 1:
                order_errors.append(
                    f"seed chapter {seed_chapter.index}: internal gap between chapter "
                    f"{previous_number} and {number} ({heading!r})"
                )
        previous_number = number
    if order_errors:
        raise SeedAlignmentError(order_errors)

    prepared_entries = [(ref, _printed_chapter_number(ref.original_heading)) for ref in prepared]
    errors: list[str] = []
    used_prepared: set[int] = set()
    matches: list[SeedChapterMatch] = []
    for seed_chapter, number in zip(parsed, seed_numbers, strict=True):
        heading = seed_chapter.heading.strip()
        section_kind = seed_chapter.section_kind or prepare._section_kind(heading) or ""
        if number is not None:
            candidates = [ref for ref, prepared_num in prepared_entries if prepared_num == number]
            if not candidates:
                errors.append(
                    f"seed chapter {seed_chapter.index}: chapter number {number} ({heading!r}) "
                    "is missing from prepared book"
                )
                continue
            if len(candidates) > 1:
                if not seed_chapter.volume_heading:
                    volumes = ", ".join(repr(ref.volume_heading) for ref in candidates)
                    errors.append(
                        f"seed chapter {seed_chapter.index}: chapter number {number} is "
                        f"ambiguous across multiple volumes ({volumes}) and seed heading "
                        f"{heading!r} has no volume heading"
                    )
                    continue
                narrowed = [
                    ref
                    for ref in candidates
                    if _volume_headings_match(ref.volume_heading, seed_chapter.volume_heading)
                ]
                if len(narrowed) != 1:
                    errors.append(
                        f"seed chapter {seed_chapter.index}: volume heading "
                        f"{seed_chapter.volume_heading!r} does not uniquely align chapter "
                        f"number {number} ({heading!r})"
                    )
                    continue
                candidates = narrowed
            target = candidates[0]
            if section_kind and target.section_kind and section_kind != target.section_kind:
                errors.append(
                    f"seed chapter {seed_chapter.index}: section kind {section_kind!r} does "
                    f"not match prepared chapter {target.chapter_num} kind "
                    f"{target.section_kind!r} ({heading!r})"
                )
                continue
        else:
            if section_kind not in ("prologue", "epilogue", "extra"):
                errors.append(
                    f"seed chapter {seed_chapter.index}: unnumbered heading {heading!r} "
                    "cannot align to prepared chapters"
                )
                continue
            candidates = [ref for ref, _ in prepared_entries if ref.section_kind == section_kind]
            if not candidates:
                errors.append(
                    f"seed chapter {seed_chapter.index}: prepared book has no {section_kind} "
                    f"section for unnumbered heading {heading!r}"
                )
                continue
            if len(candidates) > 1:
                exact = [
                    ref
                    for ref in candidates
                    if _normalize_heading(ref.original_heading) == _normalize_heading(heading)
                ]
                if len(exact) != 1:
                    errors.append(
                        f"seed chapter {seed_chapter.index}: ambiguous {section_kind} "
                        f"alignment for unnumbered heading {heading!r}"
                    )
                    continue
                candidates = exact
            target = candidates[0]
        if target.chapter_num in used_prepared:
            errors.append(
                f"seed chapter {seed_chapter.index}: multiple seed chapters align to prepared "
                f"chapter {target.chapter_num} ({heading!r})"
            )
            continue
        already_seeded = False
        if target.origin == "seed":
            existing_paragraphs = (
                tuple(decode_prose_paragraphs(target.final_prose))
                if target.final_prose is not None
                else None
            )
            if (
                target.translated_heading == heading
                and existing_paragraphs == seed_chapter.paragraphs
            ):
                already_seeded = True
            else:
                errors.append(
                    f"seed chapter {seed_chapter.index}: conflicting content for "
                    f"already-seeded prepared chapter {target.chapter_num} ({heading!r})"
                )
                continue
        elif target.translation_status != "pending" or target.final_prose is not None:
            errors.append(
                f"seed chapter {seed_chapter.index}: prepared chapter {target.chapter_num} is "
                f"already generated/translated "
                f"(translation_status={target.translation_status!r}) for seed heading "
                f"{heading!r}"
            )
            continue
        used_prepared.add(target.chapter_num)
        matches.append(
            SeedChapterMatch(
                chapter_num=target.chapter_num,
                original_heading=target.original_heading,
                seed_heading=heading,
                paragraphs=seed_chapter.paragraphs,
                already_seeded=already_seeded,
            )
        )
    if errors:
        raise SeedAlignmentError(errors)
    for previous, current in itertools.pairwise(matches):
        if current.chapter_num <= previous.chapter_num:
            raise SeedAlignmentError(
                [
                    (
                        f"seed chapters are not in prepared source order: chapter "
                        f"{current.chapter_num} follows chapter {previous.chapter_num}"
                    )
                ]
            )
    return matches


def _load_prepared_chapter_refs(
    paths: store.WorkspacePaths,
) -> tuple[list[PreparedChapterRef], sqlite3.Row | None]:
    with (
        closing(store.open_readonly(paths.db_path)) as conn,
        store.read_transaction(conn),
    ):
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT chapter_num, original_heading, volume_heading, section_kind, origin, "
            "translation_status, translated_heading, final_prose FROM chapters "
            "ORDER BY chapter_num"
        ).fetchall()
        meta_row = conn.execute(
            "SELECT cheap_model, editor_model, translation_model, target_lang "
            "FROM book_meta WHERE id = 1"
        ).fetchone()
    refs = [
        PreparedChapterRef(
            chapter_num=int(row["chapter_num"]),
            original_heading=str(row["original_heading"]),
            volume_heading=(
                str(row["volume_heading"]) if row["volume_heading"] is not None else None
            ),
            section_kind=str(row["section_kind"]),
            origin=str(row["origin"]),
            translation_status=str(row["translation_status"]),
            translated_heading=(
                str(row["translated_heading"]) if row["translated_heading"] is not None else None
            ),
            final_prose=(str(row["final_prose"]) if row["final_prose"] is not None else None),
        )
        for row in rows
    ]
    return refs, meta_row


def seed_glossary(
    book_path: Path | str,
    glossary_path: Path | str,
    *,
    now_fn: Callable[[], datetime] | None = None,
    verify_backup_fn: Callable[[sqlite3.Connection], None] | None = None,
) -> SeedGlossaryResult:
    paths = store.WorkspacePaths.for_book(book_path)
    source_path = Path(glossary_path)
    effective_now = now_fn or runner._default_now
    log_context = runner._ChapterLogContext(paths, None, None, effective_now)
    with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
        if not paths.db_path.is_file():
            raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
        try:
            rows = export.parse_glossary_tsv(source_path, missing_ok=False)
            export.load_glossary_overrides(paths.overrides_path)
        except export.OverridesValidationError as exc:
            log_context.log(
                stage="seed_glossary",
                outcome="paused",
                reason=str(exc),
                message=f"seed glossary paused: {exc}",
                error_path=str(exc.path),
                error_line=exc.line_num,
            )
            raise
        try:
            backup = store.create_verified_backup(
                paths, now_fn=effective_now, verify_fn=verify_backup_fn
            )
        except store.BackupError as exc:
            log_context.log(
                stage="backup",
                outcome="halted",
                reason=str(exc),
                message=f"seed glossary backup failed: {exc}",
            )
            runner._persist_halt_state(
                paths,
                stage="backup",
                message=str(exc),
                log_path=None,
                chapter_num=None,
                active_range=None,
            )
            raise runner.RunnerHaltError(str(exc), stage="backup") from exc
        imported_count = 0
        updated_count = 0
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
            existing = {
                export.normalize_source_key(str(source)): int(entity_id)
                for entity_id, source in conn.execute("SELECT entity_id, source FROM glossary")
            }
            for row in rows:
                key = export.normalize_source_key(row.source)
                entity_id = existing.get(key)
                if entity_id is None:
                    conn.execute(
                        "INSERT INTO glossary "
                        "(type, source, target, notes, origin, origin_chapter_num) "
                        "VALUES (?, ?, ?, ?, 'seed', NULL)",
                        (row.entity_type, row.source, row.target, row.notes),
                    )
                    imported_count += 1
                else:
                    conn.execute(
                        "UPDATE glossary SET type = ?, source = ?, target = ?, notes = ?, "
                        "origin = 'seed', origin_chapter_num = NULL WHERE entity_id = ?",
                        (row.entity_type, row.source, row.target, row.notes, entity_id),
                    )
                    updated_count += 1
        glossary_out, entry_count = export.export_glossary(paths)
        log_context.log(
            stage="seed_glossary",
            outcome="completed",
            message=(
                f"imported {imported_count} and updated {updated_count} seed glossary "
                f"terms from {source_path}"
            ),
            imported_count=imported_count,
            updated_count=updated_count,
            backup_path=str(backup.backup_path),
        )
        return SeedGlossaryResult(
            book_path=paths.book_path,
            source_path=source_path,
            imported_count=imported_count,
            updated_count=updated_count,
            glossary_path=glossary_out,
            glossary_entry_count=entry_count,
            backup_path=backup.backup_path,
        )


def seed_chapters(
    book_path: Path | str,
    seed_path: Path | str,
    *,
    cheap_model: str | None = None,
    client: OmpClient | None = None,
    auto: bool = False,
    target_lang: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
    verify_backup_fn: Callable[[sqlite3.Connection], None] | None = None,
) -> SeedChaptersResult:
    paths = store.WorkspacePaths.for_book(book_path)
    source_path = Path(seed_path)
    effective_now = now_fn or runner._default_now
    log_context = runner._ChapterLogContext(paths, None, None, effective_now)
    with lifecycle.RunnerLock(paths.lock_path, paths.status_path):
        if not paths.db_path.is_file():
            raise FileNotFoundError(f"Prepared workspace database not found: {paths.db_path}")
        decoded = prepare.probe_encoding(source_path.read_bytes()).text
        try:
            parsed = parse_seed_chapters(decoded)
            prepared_refs, meta_row = _load_prepared_chapter_refs(paths)
            matches = align_seed_chapters(prepared_refs, parsed)
        except SeedAlignmentError as exc:
            message = "; ".join(exc.diagnostics)
            log_context.log(
                stage="seed",
                outcome="paused",
                reason=message,
                message=f"seed alignment paused: {message}",
                diagnostics=list(exc.diagnostics),
                auto=auto,
            )
            raise
        try:
            glossary.load_user_overlays(paths)
        except export.OverridesValidationError as exc:
            runner._log_override_pause(paths, chapter_num=None, exc=exc)
            raise
        if meta_row is None:
            raise ValueError("Book metadata row is missing; book is not prepared")
        meta_cheap = meta_row["cheap_model"]
        meta_editor = meta_row["editor_model"]
        meta_translation = meta_row["translation_model"]
        meta_target_lang = meta_row["target_lang"]
        resolved_cheap = (
            cheap_model
            or (str(meta_cheap) if meta_cheap else None)
            or (str(meta_editor) if meta_editor else None)
            or (str(meta_translation) if meta_translation else None)
        )
        if not resolved_cheap:
            raise ValueError(
                "Seeding chapters requires --cheap-model or a persisted cheap, editor, "
                "or translation model"
            )
        resolved_target_lang = (
            target_lang or (str(meta_target_lang) if meta_target_lang else None) or "ru"
        )
        try:
            backup = store.create_verified_backup(
                paths, now_fn=effective_now, verify_fn=verify_backup_fn
            )
        except store.BackupError as exc:
            log_context.log(
                stage="backup",
                outcome="halted",
                reason=str(exc),
                message=f"seed backup failed: {exc}",
            )
            runner._persist_halt_state(
                paths,
                stage="backup",
                message=str(exc),
                log_path=None,
                chapter_num=None,
                active_range=None,
            )
            raise runner.RunnerHaltError(str(exc), stage="backup") from exc
        with closing(store.open_writer(paths.db_path)) as conn, store.write_transaction(conn):
            store.reset_backup_counter(conn)
        log_context.log(
            stage="backup",
            outcome="completed",
            message=f"verified backup created: {backup.backup_path}",
            backup_path=str(backup.backup_path),
            pruned_count=len(backup.pruned_paths),
        )
        seeded: list[int] = []
        skipped: list[int] = []
        client_context: AbstractContextManager[OmpClient]
        if client is not None:
            client_context = nullcontext(client)
        else:
            client_context = OmpClient(
                logs_dir=paths.logs_dir,
                omp_exe=shutil.which("omp") or "omp",
            )
        with client_context as active_client:
            for match in sorted(matches, key=lambda item: item.chapter_num):
                if match.already_seeded:
                    skipped.append(match.chapter_num)
                    continue
                with (
                    closing(store.open_readonly(paths.db_path)) as conn,
                    store.read_transaction(conn),
                ):
                    source_paragraphs = runner._load_source_paragraphs(conn, match.chapter_num)
                    existing_terms, existing_aliases = runner._load_memory_glossary_hints(
                        conn, chapter_num=match.chapter_num
                    )
                extracted_memory = memory.extract_chapter_memory(
                    client=active_client,
                    model_selector=resolved_cheap,
                    chapter_num=match.chapter_num,
                    target_lang=resolved_target_lang,
                    source_paragraphs=source_paragraphs,
                    target_paragraphs=match.paragraphs,
                    existing_terms=existing_terms,
                    existing_aliases=existing_aliases,
                    stage="seed_memory",
                )
                prose_json = json.dumps(list(match.paragraphs), ensure_ascii=False)
                with (
                    closing(store.open_writer(paths.db_path)) as conn,
                    store.write_transaction(conn),
                ):
                    conn.execute(
                        "UPDATE chapters SET translated_heading = ?, final_prose = ?, "
                        "final_alignment = NULL, draft_prose = NULL, draft_alignment = NULL, "
                        "origin = 'seed', translation_status = 'seeded', "
                        "proofread_status = 'exempt', needs_regen = 0 WHERE chapter_num = ?",
                        (match.seed_heading, prose_json, match.chapter_num),
                    )
                    glossary.apply_chapter_memory_replacement(
                        conn,
                        chapter_num=match.chapter_num,
                        memory=extracted_memory,
                        origin="seed",
                    )
                    conn.execute(
                        "UPDATE book_meta SET content_version = content_version + 1, "
                        "last_error_stage = NULL, last_error_message = NULL, "
                        "last_error_log_path = NULL WHERE id = 1"
                    )
                seeded.append(match.chapter_num)
                chapter_log = runner._ChapterLogContext(
                    paths, match.chapter_num, None, effective_now
                )
                chapter_log.log(
                    stage="seed",
                    outcome="completed",
                    message=f"seeded chapter {match.chapter_num} verbatim and extracted memory",
                    backup_path=str(backup.backup_path),
                )
        with (
            closing(store.open_readonly(paths.db_path)) as conn,
            store.read_transaction(conn),
        ):
            version_row = conn.execute(
                "SELECT content_version FROM book_meta WHERE id = 1"
            ).fetchone()
        content_version = int(version_row[0]) if version_row is not None else 0
        published = runner._publish_chapter(
            paths,
            log_context=log_context,
            target_lang=resolved_target_lang,
            content_version=content_version,
        )
        return SeedChaptersResult(
            book_path=paths.book_path,
            source_path=source_path,
            seeded_chapters=tuple(sorted(seeded)),
            skipped_already_seeded=tuple(sorted(skipped)),
            backup_path=backup.backup_path,
            published=published,
            txt_path=(paths.output_txt_path(resolved_target_lang) if published else None),
            glossary_path=paths.glossary_path if published else None,
        )
