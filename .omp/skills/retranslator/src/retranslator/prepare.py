import codecs
import importlib.util
import json
import math
import re
import sys
import unicodedata
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType

from charset_normalizer import from_bytes

from retranslator.constants import (
    DEFAULT_INPUT_BUDGET_TOKENS,
    DEFAULT_OUTPUT_BUDGET_TOKENS,
    EDITOR_INPUT_BUDGET_TOKENS,
    ENCODING_PLAUSIBILITY_BOX_DRAWING_PENALTY,
    ENCODING_PLAUSIBILITY_CJK_WEIGHT,
    ENCODING_PLAUSIBILITY_CONTROL_PENALTY,
    ENCODING_PLAUSIBILITY_FREQUENCY_CORRELATION_WEIGHT,
    ENCODING_PLAUSIBILITY_HEADING_WEIGHT,
    ENCODING_PLAUSIBILITY_LEXICAL_WEIGHT,
    ENCODING_PLAUSIBILITY_MIN_LETTERS_FOR_FREQUENCY,
    ENCODING_PLAUSIBILITY_MIN_WORD_LENGTH_FOR_VOWEL,
    ENCODING_PLAUSIBILITY_NON_RUSSIAN_CYRILLIC_PENALTY,
    ENCODING_PLAUSIBILITY_PAIR_WEIGHT,
    ENCODING_PLAUSIBILITY_RARE_LETTER_PENALTY,
    ENCODING_PLAUSIBILITY_RUSSIAN_WEIGHT,
    ENCODING_PLAUSIBILITY_WORD_MIXED_CASE_SCORE,
    ENCODING_PLAUSIBILITY_WORD_SHAPE_WEIGHT,
    ENCODING_PLAUSIBILITY_WORD_UPPERCASE_SCORE,
    ENCODING_PLAUSIBILITY_WORD_VALID_SCORE,
    ENCODING_PLAUSIBILITY_WORD_VOWELLESS_SCORE,
    ENCODING_TIE_MARGIN,
    FRONT_MATTER_MAX_LINE_LENGTH,
    FRONT_MATTER_TITLE_MAX_LENGTH,
    RUSSIAN_LETTER_FREQUENCIES,
    SECTION_KINDS,
)
from retranslator.store import (
    WorkspacePaths,
    init_schema,
    open_writer,
    write_transaction,
)


@dataclass(frozen=True, slots=True)
class CandidateProbe:
    encoding: str
    decoded_ok: bool
    score: float
    reason: str


@dataclass(frozen=True, slots=True)
class EncodingProbeResult:
    encoding: str
    text: str
    method: str
    candidates: tuple[CandidateProbe, ...]
    margin: float
    charset_normalizer_used: bool
    manual_override: bool

    def to_report_json(self) -> str:
        report = asdict(self)
        del report["text"]
        return json.dumps(report, ensure_ascii=False)


_RUSSIAN_WORDS = frozenset(
    {
        "глава",
        "главы",
        "пролог",
        "эпилог",
        "он",
        "она",
        "они",
        "оно",
        "я",
        "ты",
        "мы",
        "вы",
        "и",
        "в",
        "во",
        "не",
        "на",
        "но",
        "что",
        "это",
        "был",
        "была",
        "было",
        "были",
        "как",
        "его",
        "ее",
        "её",
        "их",
        "из",
        "за",
        "по",
        "к",
        "с",
        "со",
        "у",
        "от",
        "до",
        "для",
        "уже",
        "еще",
        "ещё",
        "только",
        "когда",
        "все",
        "всё",
        "так",
        "то",
        "том",
        "тут",
        "там",
        "да",
        "нет",
        "сказал",
        "сказала",
        "один",
        "два",
        "первый",
        "первая",
        "второй",
        "вторая",
        "человек",
        "домой",
        "вернулся",
        "история",
        "время",
        "день",
        "ночь",
    }
)
_RUSSIAN_PAIRS = frozenset(
    {
        "ст",
        "но",
        "то",
        "на",
        "ен",
        "ов",
        "ни",
        "ра",
        "во",
        "ко",
        "ро",
        "по",
        "пр",
        "не",
        "ал",
        "ос",
        "го",
        "ли",
        "ре",
        "от",
        "ер",
        "ор",
        "та",
        "ан",
        "ла",
        "ел",
        "ол",
        "ет",
    }
)
_RUSSIAN_VOWELS = frozenset("аеёиоуыэюя")
_RUSSIAN_RARE_LETTERS = frozenset("ъыьэфщцчшжю")


def _plausibility(text: str) -> float:
    if not text:
        return 0.0
    letters = [char for char in text if char.isalpha()]
    if not letters:
        return 0.0
    denominator = len(letters)
    cjk = sum(
        "\u3400" <= char <= "\u9fff" or "\U00020000" <= char <= "\U000323af" for char in letters
    )
    standard_letters = [
        char.casefold() for char in letters if char.casefold() in RUSSIAN_LETTER_FREQUENCIES
    ]
    other_cyrillic = sum(
        "\u0400" <= char <= "\u04ff" and char.casefold() not in RUSSIAN_LETTER_FREQUENCIES
        for char in letters
    )
    words = re.findall(r"[А-Яа-яЁё]+", text)
    lexical = 0
    pairs = 0
    shape_points = 0.0
    headings = 0
    for word in words:
        folded = word.casefold()
        if folded in _RUSSIAN_WORDS:
            lexical += len(word)
        if folded == "глава":
            headings += 1
        pairs += sum(
            folded[index : index + 2] in _RUSSIAN_PAIRS for index in range(len(folded) - 1)
        )
        if word.islower() or (word[0].isupper() and (len(word) == 1 or word[1:].islower())):
            shape_points += ENCODING_PLAUSIBILITY_WORD_VALID_SCORE
        elif word.isupper():
            shape_points += ENCODING_PLAUSIBILITY_WORD_UPPERCASE_SCORE
        else:
            shape_points += ENCODING_PLAUSIBILITY_WORD_MIXED_CASE_SCORE
        if len(word) >= ENCODING_PLAUSIBILITY_MIN_WORD_LENGTH_FOR_VOWEL and not any(
            char in _RUSSIAN_VOWELS for char in folded
        ):
            shape_points += ENCODING_PLAUSIBILITY_WORD_VOWELLESS_SCORE
    shape_ratio = shape_points / len(words) if words else 0.0

    correlation = 0.0
    if len(standard_letters) >= ENCODING_PLAUSIBILITY_MIN_LETTERS_FOR_FREQUENCY:
        counts = dict.fromkeys(RUSSIAN_LETTER_FREQUENCIES, 0)
        for char in standard_letters:
            counts[char] += 1
        sample_size = len(standard_letters)
        expected = list(RUSSIAN_LETTER_FREQUENCIES.values())
        observed = [counts[char] / sample_size for char in RUSSIAN_LETTER_FREQUENCIES]
        mean_expected = sum(expected) / len(expected)
        mean_observed = sum(observed) / len(observed)
        covariance = sum(
            (expected_value - mean_expected) * (observed_value - mean_observed)
            for expected_value, observed_value in zip(expected, observed)
        )
        variance = math.sqrt(
            sum((value - mean_expected) ** 2 for value in expected)
            * sum((value - mean_observed) ** 2 for value in observed)
        )
        if variance:
            correlation = covariance / variance
    rare_ratio = (
        sum(char in _RUSSIAN_RARE_LETTERS for char in standard_letters) / len(standard_letters)
        if standard_letters
        else 0.0
    )
    box_drawing = sum("\u2500" <= char <= "\u259f" for char in text)
    controls = sum(
        unicodedata.category(char) in {"Cc", "Co", "Cn"} and char not in "\n\r\t" for char in text
    )
    return (
        ENCODING_PLAUSIBILITY_CJK_WEIGHT * cjk / denominator
        + ENCODING_PLAUSIBILITY_RUSSIAN_WEIGHT * len(standard_letters) / denominator
        + ENCODING_PLAUSIBILITY_LEXICAL_WEIGHT * lexical / denominator
        + ENCODING_PLAUSIBILITY_PAIR_WEIGHT * pairs / denominator
        + ENCODING_PLAUSIBILITY_HEADING_WEIGHT * headings
        + ENCODING_PLAUSIBILITY_FREQUENCY_CORRELATION_WEIGHT * correlation
        + ENCODING_PLAUSIBILITY_WORD_SHAPE_WEIGHT * shape_ratio
        - ENCODING_PLAUSIBILITY_RARE_LETTER_PENALTY * rare_ratio
        - ENCODING_PLAUSIBILITY_BOX_DRAWING_PENALTY * box_drawing
        - ENCODING_PLAUSIBILITY_NON_RUSSIAN_CYRILLIC_PENALTY * other_cyrillic
        - ENCODING_PLAUSIBILITY_CONTROL_PENALTY * controls
    )


def probe_encoding(raw: bytes, *, manual_encoding: str | None = None) -> EncodingProbeResult:
    candidates: list[CandidateProbe] = []

    def decisive(encoding: str, method: str, manual: bool = False) -> EncodingProbeResult:
        text = raw.decode(encoding, errors="strict")
        candidates.append(CandidateProbe(encoding, True, 1.0, method))
        return EncodingProbeResult(encoding, text, method, tuple(candidates), 1.0, False, manual)

    if manual_encoding is not None:
        return decisive(codecs.lookup(manual_encoding).name, "manual", True)
    if raw.startswith(codecs.BOM_UTF8):
        return decisive("utf-8-sig", "bom")
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return decisive("utf-16", "bom")
    try:
        return decisive("utf-8", "strict-utf-8")
    except UnicodeDecodeError as error:
        candidates.append(CandidateProbe("utf-8", False, 0.0, str(error)))

    best_score = float("-inf")
    best_text = ""
    for encoding in ("gb18030", "cp1251", "koi8-r", "cp866"):
        try:
            text = raw.decode(encoding, errors="strict")
        except UnicodeDecodeError as error:
            candidates.append(CandidateProbe(encoding, False, 0.0, str(error)))
        else:
            score = _plausibility(text)
            candidates.append(
                CandidateProbe(encoding, True, score, "Russian words and CJK plausibility")
            )
            if score > best_score:
                best_score, best_text = score, text
    ranked = sorted(
        (candidate for candidate in candidates if candidate.decoded_ok),
        key=lambda candidate: candidate.score,
        reverse=True,
    )
    winner = ranked[0]
    margin = winner.score - ranked[1].score if len(ranked) > 1 else winner.score
    tied = margin <= ENCODING_TIE_MARGIN
    encoding = winner.encoding
    if tied:
        match = from_bytes(raw).best()
        if match is None:
            raise UnicodeError(
                "Unable to resolve tied encoding candidates; specify encoding manually"
            )
        encoding = codecs.lookup(match.encoding).name
        best_text = raw.decode(encoding, errors="strict")
        if encoding not in {candidate.encoding for candidate in candidates}:
            candidates.append(
                CandidateProbe(
                    encoding, True, _plausibility(best_text), "charset-normalizer tie-breaker"
                )
            )
    return EncodingProbeResult(
        encoding,
        best_text,
        "charset-normalizer" if tied else "deterministic",
        tuple(candidates),
        margin,
        tied,
        False,
    )


@dataclass(frozen=True, slots=True)
class PreparedParagraph:
    seq: int
    text: str
    is_scene_break: bool


@dataclass(frozen=True, slots=True)
class PreparedChapter:
    chapter_num: int
    original_heading: str
    volume_heading: str | None
    section_kind: str
    paragraphs: tuple[PreparedParagraph, ...]


@dataclass(frozen=True, slots=True)
class ExcludedItem:
    category: str
    line_start: int
    line_end: int
    preview: str


@dataclass(frozen=True, slots=True)
class AmbiguousPassage:
    chapter_num: int
    para_seq: int
    reason: str
    preview: str
    retained: bool


@dataclass(frozen=True, slots=True)
class PreparedBook:
    chapters: tuple[PreparedChapter, ...]
    excluded: tuple[ExcludedItem, ...]
    retained_ambiguous: tuple[AmbiguousPassage, ...]


@dataclass(frozen=True, slots=True)
class PrepareSummary:
    book_path: Path
    workspace_dir: Path
    db_path: Path
    chosen_encoding: str
    encoding_report: dict[str, object]
    chapter_count: int
    paragraph_count: int
    excluded_line_count: int
    excluded_section_count: int
    excluded: tuple[ExcludedItem, ...]
    retained_ambiguous: tuple[AmbiguousPassage, ...]
    used_custom_prepare: bool

    def format_summary(self) -> str:
        lines = [
            f"Encoding: {self.chosen_encoding}",
            f"Chapters: {self.chapter_count}; paragraphs: {self.paragraph_count}",
            f"Excluded: {self.excluded_line_count} lines in {self.excluded_section_count} sections",
            f"Retained ambiguous passages: {len(self.retained_ambiguous)}",
        ]
        lines.extend(
            f"  Excluded {item.category}, lines {item.line_start}-{item.line_end}: {item.preview}"
            for item in self.excluded
        )
        lines.extend(
            f"  Retained {item.chapter_num}:{item.para_seq}: {item.preview} ({item.reason})"
            for item in self.retained_ambiguous
        )
        if self.used_custom_prepare:
            lines.append("Applied workspace-local prepare.py")
        return "\n".join(lines)


def normalize_unicode_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return unicodedata.normalize(
        "NFC",
        "".join(
            char
            for char in text
            if char != "\ufeff" and (unicodedata.category(char) != "Cc" or char in "\n\t")
        ),
    )


_SPELLED_NUMBER = (
    r"(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
    r"thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|"
    r"first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|"
    r"один|одна|одно|одни|два|две|три|четыре|пять|шесть|семь|восемь|"
    r"девять|десять|одиннадцать|двенадцать|тринадцать|четырнадцать|"
    r"пятнадцать|шестнадцать|семнадцать|восемнадцать|девятнадцать|"
    r"двадцать|тридцать|сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|"
    r"девяносто|сто|двести|триста|четыреста|пятьсот|тысяча|"
    r"перв(?:ый|ая|ое|ые)|втор(?:ой|ая|ое|ые)|трет(?:ий|ья|ье|ьи)|"
    r"четв[её]рт(?:ый|ая|ое|ые)|пят(?:ый|ая|ое|ые)|шест(?:ой|ая|ое|ые)|"
    r"седьм(?:ой|ая|ое|ые)|восьм(?:ой|ая|ое|ые)|девят(?:ый|ая|ое|ые)|"
    r"десят(?:ый|ая|ое|ые)|одиннадцат(?:ый|ая|ое|ые)|"
    r"двенадцат(?:ый|ая|ое|ые)|тринадцат(?:ый|ая|ое|ые)|"
    r"четырнадцат(?:ый|ая|ое|ые)|пятнадцат(?:ый|ая|ое|ые)|"
    r"шестнадцат(?:ый|ая|ое|ые)|семнадцат(?:ый|ая|ое|ые)|"
    r"восемнадцат(?:ый|ая|ое|ые)|девятнадцат(?:ый|ая|ое|ые)|"
    r"двадцат(?:ый|ая|ое|ые))"
)
_HEADING_SHAPE = r"(?!.*[.!?。！？]$)(?:\s*$|\s*[:：.\-–—]\s*\S.*|\s+\S.*)"
_VOLUME = re.compile(
    rf"^(?:第[零〇一二三四五六七八九十百千万两\d]+[卷部]|"
    rf"(?:volume|book|part|том|книга|часть)\s+"
    rf"(?:\d+|[ivxlcdm]+\b|{_SPELLED_NUMBER}\b)){_HEADING_SHAPE}",
    re.IGNORECASE,
)
_CHAPTER = re.compile(
    rf"^(?:第[零〇一二三四五六七八九十百千万两\d]+[章节回]|"
    rf"(?:chapter|глава)\s+(?:\d+|[ivxlcdm]+\b|{_SPELLED_NUMBER}\b))"
    rf"{_HEADING_SHAPE}",
    re.IGNORECASE,
)
_SPECIAL_SECTIONS = (
    ("prologue", re.compile(r"^(?:序章|序幕|楔子|引子|prologue\b|пролог\b)", re.IGNORECASE)),
    (
        "epilogue",
        re.compile(r"^(?:终章|終章|尾声|尾聲|后记|後記|epilogue\b|эпилог\b)", re.IGNORECASE),
    ),
    ("extra", re.compile(r"^(?:番外|外传|外傳|extra\b|side story\b|интерлюдия\b)", re.IGNORECASE)),
)
_SCENE_BREAK = re.compile(r"^(?:\*\s*){3,}$|^(?:[-—=◇]\s*){3,}$")
_SYNOPSIS = re.compile(r"^(?:内容简介|內容簡介|synopsis|аннотация)(?:\s*[:：].*)?$", re.IGNORECASE)
_TOC = re.compile(
    r"^(?:目录|目錄|table of contents|contents|оглавление|содержание)\s*[:：]?$", re.IGNORECASE
)
_COMMENTARY = re.compile(
    r"^(?:ps\s*[:：]|作者有话说\s*[:：]?|作者有話說\s*[:：]?|译者注\s*[:：]?|"
    r"譯者注\s*[:：]?|author['’]s note\s*[:：]?|t/n\s*[:：]|"
    r"примечание переводчика\s*[:：]?)",
    re.IGNORECASE,
)
_NAVIGATION = re.compile(
    r"^(?:(?:上一章|下一章|返回目录|返回目錄|previous chapter|next chapter|"
    r"back to contents)\s*[|<>«»/\-]*\s*)+$|^(?:https?://|www\.)\S+$",
    re.IGNORECASE,
)
_ADVERTISEMENT = re.compile(
    r"^(?:请收藏本站|請收藏本站|最新章节|最新章節|求收藏|求推荐|求推薦|"
    r"vip\s*(?:章节|章節|chapter|下载)|(?:免费|免費)?(?:下载|下載)(?:本书|本書|全本)|"
    r"(?:subscribe|buy|download)\s+(?:vip|the full (?:book|novel)))",
    re.IGNORECASE,
)
_DOWNLOAD = re.compile(
    r"^(?:本书由.*整理|本書由.*整理|downloaded from\b|скачано с\b)", re.IGNORECASE
)
_AMBIGUOUS = re.compile(r"^(?:\[\s*note\s*[:：].*\]|[（(].*[)）])$", re.IGNORECASE)
_FRONT_MATTER_METADATA = re.compile(
    r"^(?:作者|书名|書名|类型|類型|分类|分類|标签|標籤|状态|狀態|字数|字數|"
    r"author|title|genre|status|автор|название|жанр)\s*[:：]\s*\S.*$",
    re.IGNORECASE,
)


def _is_front_matter_preamble(lines: list[str], preamble_lines: list[int]) -> bool:
    has_metadata = False
    for offset, index in enumerate(preamble_lines):
        line = lines[index].strip()
        if len(line) > FRONT_MATTER_MAX_LINE_LENGTH:
            return False
        if _FRONT_MATTER_METADATA.fullmatch(line):
            has_metadata = True
        elif (
            offset != 0
            or len(line) > FRONT_MATTER_TITLE_MAX_LENGTH
            or re.search(r'[。！？!?“”「」『』«»".,;:，；：]|^[—–-]', line)
        ):
            return False
    return has_metadata


def is_volume_heading(line: str) -> bool:
    return _VOLUME.match(line) is not None


def classify_section_heading(line: str) -> str | None:
    if _CHAPTER.match(line):
        return "chapter"
    for kind, pattern in _SPECIAL_SECTIONS:
        if pattern.match(line):
            return kind
    return None


def is_non_story_heading(text: str) -> bool:
    line = text.strip()
    return any(
        pattern.match(line)
        for pattern in (
            _SYNOPSIS,
            _TOC,
            _COMMENTARY,
            _NAVIGATION,
            _ADVERTISEMENT,
            _DOWNLOAD,
        )
    )


def _toc_end(lines: list[str], start: int) -> int:
    seen: set[str] = set()
    last_heading: int | None = None
    for index in range(start + 1, len(lines)):
        line = lines[index].strip()
        if not line:
            continue
        if classify_section_heading(line) or is_volume_heading(line):
            if line in seen:
                return index
            seen.add(line)
            last_heading = index
        else:
            return last_heading if last_heading is not None else index
    return len(lines)


def _require_story_prose(book: PreparedBook) -> None:
    if not any(
        not paragraph.is_scene_break
        for chapter in book.chapters
        for paragraph in chapter.paragraphs
    ):
        raise ValueError("No story prose remains after preparation (empty or story-less input)")


def clean_and_split(text: str, *, auto: bool = False) -> PreparedBook:
    lines = normalize_unicode_text(text).split("\n")
    chapters: list[PreparedChapter] = []
    excluded: list[ExcludedItem] = []
    ambiguous: list[AmbiguousPassage] = []
    paragraphs: list[PreparedParagraph] = []
    preamble_lines: list[int] = []
    heading = ""
    volume: str | None = None
    chapter_volume: str | None = None
    kind = "logical_section"

    def finish_chapter() -> None:
        if paragraphs:
            chapters.append(
                PreparedChapter(len(chapters) + 1, heading, chapter_volume, kind, tuple(paragraphs))
            )
            paragraphs.clear()

    def exclude(category: str, start: int, end: int) -> None:
        excluded.append(
            ExcludedItem(
                category,
                start + 1,
                end,
                " / ".join(line.strip() for line in lines[start:end] if line.strip())[:160],
            )
        )

    def exclude_preamble() -> None:
        if not preamble_lines:
            return
        run_start = run_end = preamble_lines[0]
        for line_index in preamble_lines[1:]:
            if line_index == run_end + 1:
                run_end = line_index
                continue
            exclude("front_matter", run_start, run_end + 1)
            run_start = run_end = line_index
        exclude("front_matter", run_start, run_end + 1)
        preamble_lines.clear()
        paragraphs.clear()

    def close_before_heading(front_matter_allowed: bool) -> None:
        if front_matter_allowed and _is_front_matter_preamble(lines, preamble_lines):
            exclude_preamble()
        else:
            finish_chapter()
        preamble_lines.clear()

    index = 0
    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        front_matter_allowed = not chapters and not heading and volume is None
        if _SYNOPSIS.match(line) and front_matter_allowed:
            exclude_preamble()
            end = index + 1
            while end < len(lines):
                candidate = lines[end].strip()
                if (
                    classify_section_heading(candidate)
                    or is_volume_heading(candidate)
                    or _TOC.match(candidate)
                ):
                    break
                end += 1
            exclude("synopsis", index, end)
            index = end
            continue
        if _TOC.match(line) and front_matter_allowed:
            exclude_preamble()
            end = _toc_end(lines, index)
            exclude("toc", index, end)
            index = end
            continue
        if is_volume_heading(line):
            close_before_heading(front_matter_allowed)
            volume = line
            chapter_volume = volume
            heading = ""
            kind = "logical_section"
            index += 1
            continue
        next_kind = classify_section_heading(line)
        if next_kind:
            close_before_heading(front_matter_allowed)
            heading, chapter_volume, kind = line, volume, next_kind
            index += 1
            continue
        if _COMMENTARY.match(line):
            end = index + 1
            while end < len(lines) and lines[end].strip():
                candidate = lines[end].strip()
                if (
                    classify_section_heading(candidate)
                    or is_volume_heading(candidate)
                    or _SCENE_BREAK.fullmatch(candidate)
                ):
                    break
                end += 1
            exclude("commentary", index, end)
            index = end
            continue
        category = next(
            (
                name
                for name, pattern in (
                    ("navigation", _NAVIGATION),
                    ("advertisement", _ADVERTISEMENT),
                    ("download", _DOWNLOAD),
                )
                if pattern.match(line)
            ),
            None,
        )
        if category:
            exclude(category, index, index + 1)
            index += 1
            continue
        seq = len(paragraphs) + 1
        if _AMBIGUOUS.match(line):
            if not auto:
                raise ValueError(
                    f"Ambiguous passage on line {index + 1}: {line[:160]}; "
                    "use --auto to retain it or supply workspace prepare.py"
                )
            ambiguous.append(
                AmbiguousPassage(
                    len(chapters) + 1,
                    seq,
                    "Possible commentary or narrator aside",
                    line[:160],
                    True,
                )
            )
        if not chapters and not heading and volume is None:
            preamble_lines.append(index)
        paragraphs.append(PreparedParagraph(seq, line, bool(_SCENE_BREAK.fullmatch(line))))
        index += 1
    finish_chapter()
    book = PreparedBook(tuple(chapters), tuple(excluded), tuple(ambiguous))
    _require_story_prose(book)
    return book


def load_custom_prepare_module(script_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("_retranslator_book_prepare", script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load custom preparation script: {script_path}")
    module = importlib.util.module_from_spec(spec)
    previous = sys.modules.get(spec.name)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        if previous is None:
            sys.modules.pop(spec.name, None)
        else:
            sys.modules[spec.name] = previous
    if not any(callable(getattr(module, name, None)) for name in ("preprocess", "prepare")):
        raise ValueError("Custom prepare.py must define preprocess(text) or prepare(text, *, auto)")
    return module


def _validate_prepared_book(book: PreparedBook) -> None:
    if not isinstance(book, PreparedBook):
        raise TypeError("Custom prepare() must return PreparedBook")
    for number, chapter in enumerate(book.chapters, 1):
        if chapter.chapter_num != number or chapter.section_kind not in SECTION_KINDS:
            raise ValueError(
                "Prepared chapters require contiguous 1-based identity and valid section_kind"
            )
        if not chapter.paragraphs:
            raise ValueError("Prepared chapter contains no prose paragraphs")
        for seq, paragraph in enumerate(chapter.paragraphs, 1):
            if paragraph.seq != seq or not paragraph.text.strip():
                raise ValueError(
                    "Prepared paragraphs require contiguous 1-based identity and non-empty text"
                )
    _require_story_prose(book)


def prepare_book(
    book_path: Path | str,
    *,
    target_lang: str = "ru",
    manual_encoding: str | None = None,
    auto: bool = False,
    title: str | None = None,
    author: str | None = None,
    source_lang: str | None = None,
    translation_model: str | None = None,
    editor_model: str | None = None,
    cheap_model: str | None = None,
    no_review: bool = False,
    input_budget: int = DEFAULT_INPUT_BUDGET_TOKENS,
    output_budget: int = DEFAULT_OUTPUT_BUDGET_TOKENS,
    editor_input_budget: int = EDITOR_INPUT_BUDGET_TOKENS,
) -> PrepareSummary:
    if input_budget <= 0 or output_budget <= 0 or editor_input_budget <= 0:
        raise ValueError("Token budgets must be greater than zero")
    editor_model = editor_model or translation_model
    cheap_model = cheap_model or editor_model
    paths = WorkspacePaths.for_book(book_path)
    probe = probe_encoding(paths.book_path.read_bytes(), manual_encoding=manual_encoding)
    text = probe.text
    used_custom = paths.prepare_script_path.is_file()
    if used_custom:
        module = load_custom_prepare_module(paths.prepare_script_path)
        if callable(preprocess := getattr(module, "preprocess", None)):
            text = preprocess(text)
            if not isinstance(text, str):
                raise TypeError("Custom preprocess() must return str")
        if callable(prepare := getattr(module, "prepare", None)):
            book = prepare(text, auto=auto)
        else:
            book = clean_and_split(text, auto=auto)
    else:
        book = clean_and_split(text, auto=auto)
    _validate_prepared_book(book)
    report_json = probe.to_report_json()
    paths.ensure_workspace_dir()
    with closing(open_writer(paths.db_path)) as conn:
        init_schema(conn)
        with write_transaction(conn):
            if (
                conn.execute("SELECT 1 FROM book_meta LIMIT 1").fetchone()
                or conn.execute("SELECT 1 FROM chapters LIMIT 1").fetchone()
            ):
                raise ValueError("Book is already prepared; source paragraph identity is immutable")
            conn.execute(
                "INSERT INTO book_meta (id, title, author, source_path, source_lang, target_lang, "
                "encoding_report_json, translation_model, editor_model, cheap_model, "
                "input_budget, editor_input_budget, output_budget, no_review) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    title or paths.book_path.stem,
                    author,
                    str(paths.book_path),
                    source_lang,
                    target_lang,
                    report_json,
                    translation_model,
                    editor_model,
                    cheap_model,
                    input_budget,
                    editor_input_budget,
                    output_budget,
                    int(no_review),
                ),
            )
            conn.executemany(
                "INSERT INTO chapters (chapter_num, original_heading, volume_heading, section_kind) "
                "VALUES (?, ?, ?, ?)",
                (
                    (
                        chapter.chapter_num,
                        chapter.original_heading,
                        chapter.volume_heading,
                        chapter.section_kind,
                    )
                    for chapter in book.chapters
                ),
            )
            conn.executemany(
                "INSERT INTO source_paragraphs (chapter_num, seq, text, is_scene_break) "
                "VALUES (?, ?, ?, ?)",
                (
                    (chapter.chapter_num, paragraph.seq, paragraph.text, paragraph.is_scene_break)
                    for chapter in book.chapters
                    for paragraph in chapter.paragraphs
                ),
            )
    return PrepareSummary(
        paths.book_path,
        paths.workspace_dir,
        paths.db_path,
        probe.encoding,
        json.loads(report_json),
        len(book.chapters),
        sum(len(chapter.paragraphs) for chapter in book.chapters),
        sum(item.line_end - item.line_start + 1 for item in book.excluded),
        len(book.excluded),
        book.excluded,
        book.retained_ambiguous,
        used_custom,
    )
