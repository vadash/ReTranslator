import math
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal, overload

from retranslator.constants import (
    CALIBRATION_MIN_SAMPLES,
    CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    CJK_SOURCE_UNIT_WEIGHT,
    CJK_TOKEN_WEIGHT,
    CYRILLIC_SOURCE_UNIT_WEIGHT,
    CYRILLIC_TOKEN_WEIGHT,
    DEFAULT_SECTION_TARGET_UNITS,
    LATIN_SOURCE_UNIT_WEIGHT,
    LATIN_TOKEN_WEIGHT,
    OUTPUT_SAFETY_FACTOR,
    PROMPT_FRAMING_OVERHEAD_TOKENS,
    SCENE_BREAK_SNAP_PARAGRAPHS,
)
from retranslator.omp_client import WorkerTruncationError
from retranslator.translation import SourceParagraph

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
_CYRILLIC_RANGES = (
    (0x0400, 0x052F),
    (0x2DE0, 0x2DFF),
    (0xA640, 0xA69F),
)


@dataclass(frozen=True, slots=True)
class CalibrationSample:
    source_units: float
    reported_output_tokens: int


@dataclass(frozen=True, slots=True)
class CalibrationDecision:
    cap_units: int
    sample_count: int
    median_ratio: float | None
    adjusted: bool


@dataclass(frozen=True, slots=True)
class OverflowFallbackResult[T]:
    data: T
    used_fallback: bool
    fallback_reason: Literal["input_budget", "truncation"] | None
    section_count: int
    estimated_input_tokens: int


@overload
def parse_token_budget(value: int) -> int: ...


@overload
def parse_token_budget(value: str) -> int: ...


def parse_token_budget(value: int | str) -> int:
    if isinstance(value, bool):
        raise TypeError("Token budget must be an integer or k-suffixed string")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("Token budget string is empty")
        suffix = text[-1]
        digits = text[:-1] if suffix in ("k", "K") else text
        if not digits.isascii() or not digits.isdigit():
            raise ValueError(f"Invalid token budget: {value!r}")
        parsed = int(digits) * (1000 if suffix in ("k", "K") else 1)
    else:
        raise TypeError("Token budget must be an integer or k-suffixed string")
    if parsed <= 0:
        raise ValueError("Token budget must be greater than zero")
    return parsed


def _in_ranges(code_point: int, ranges: tuple[tuple[int, int], ...]) -> bool:
    return any(low <= code_point <= high for low, high in ranges)


def _char_weight(
    char: str,
    *,
    cjk: float,
    cyrillic: float,
    latin: float,
) -> float:
    code_point = ord(char)
    if _in_ranges(code_point, _CJK_RANGES):
        return cjk
    if _in_ranges(code_point, _CYRILLIC_RANGES):
        return cyrillic
    return latin


def _weighted_char_sum(
    text: str,
    *,
    cjk: float,
    cyrillic: float,
    latin: float,
) -> float:
    return math.fsum(_char_weight(char, cjk=cjk, cyrillic=cyrillic, latin=latin) for char in text)


def estimate_source_units(text: str) -> float:
    return _weighted_char_sum(
        text,
        cjk=CJK_SOURCE_UNIT_WEIGHT,
        cyrillic=CYRILLIC_SOURCE_UNIT_WEIGHT,
        latin=LATIN_SOURCE_UNIT_WEIGHT,
    )


def estimate_paragraphs_units(paragraphs: Sequence[SourceParagraph]) -> float:
    return math.fsum(estimate_source_units(paragraph.text) for paragraph in paragraphs)


def estimate_tokens(
    text: str,
    *,
    framing_overhead: int = PROMPT_FRAMING_OVERHEAD_TOKENS,
) -> int:
    if framing_overhead < 0:
        raise ValueError("framing_overhead must not be negative")
    body = _weighted_char_sum(
        text,
        cjk=CJK_TOKEN_WEIGHT,
        cyrillic=CYRILLIC_TOKEN_WEIGHT,
        latin=LATIN_TOKEN_WEIGHT,
    )
    return math.ceil(framing_overhead + body)


def run_with_section_overflow_fallback[T, S](
    chapter_payload_text: str,
    run_chapter: Callable[[], T],
    sections: Sequence[S],
    run_section: Callable[[S], T],
    merge: Callable[[Sequence[T]], T],
    input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
) -> OverflowFallbackResult[T]:
    if input_budget <= 0:
        raise ValueError("input_budget must be greater than zero")
    estimated_tokens = estimate_tokens(chapter_payload_text)
    section_count = len(sections)
    fallback_reason: Literal["input_budget", "truncation"] | None = None
    if section_count >= 2 and estimated_tokens > input_budget:
        fallback_reason = "input_budget"
    else:
        try:
            data = run_chapter()
        except WorkerTruncationError:
            if section_count < 2:
                raise
            fallback_reason = "truncation"
        else:
            return OverflowFallbackResult(
                data=data,
                used_fallback=False,
                fallback_reason=None,
                section_count=max(1, section_count),
                estimated_input_tokens=estimated_tokens,
            )
    merged = merge([run_section(section) for section in sections])
    return OverflowFallbackResult(
        data=merged,
        used_fallback=True,
        fallback_reason=fallback_reason,
        section_count=section_count,
        estimated_input_tokens=estimated_tokens,
    )


def _snap_boundary(
    paragraphs: Sequence[SourceParagraph],
    ideal: int,
    *,
    lower: int,
    upper: int,
    snap_paragraphs: int,
) -> int:
    if snap_paragraphs <= 0:
        return ideal
    best_key: tuple[int, int] | None = None
    best = ideal
    for index, paragraph in enumerate(paragraphs):
        if not paragraph.is_scene_break:
            continue

        for boundary in (index, index + 1):
            if not lower <= boundary <= upper:
                continue
            if abs(boundary - ideal) > snap_paragraphs:
                continue
            key = (abs(boundary - ideal), boundary)
            if best_key is None or key < best_key:
                best_key = key
                best = boundary
    return best


def _nearest_boundary(
    weights: Sequence[float],
    target: float,
    *,
    lower: int,
    upper: int,
) -> int:
    prefix = [0.0]
    for weight in weights[:upper]:
        prefix.append(prefix[-1] + weight)
    return min(
        range(lower, upper + 1),
        key=lambda boundary: (abs(prefix[boundary] - target), boundary),
    )


def plan_sections(
    paragraphs: Sequence[SourceParagraph],
    target_units: int,
    *,
    snap_paragraphs: int = SCENE_BREAK_SNAP_PARAGRAPHS,
) -> list[list[SourceParagraph]]:
    if target_units <= 0:
        raise ValueError("target_units must be greater than zero")
    items = list(paragraphs)
    count = len(items)
    if count == 0:
        return []
    weights = [estimate_source_units(paragraph.text) for paragraph in items]
    total_units = math.fsum(weights)
    section_count = min(
        count, max(1, math.ceil(total_units / target_units)) if total_units > 0 else 1
    )
    if section_count == 1:
        return [items]
    boundaries: list[int] = []
    previous = 0
    for section_index in range(1, section_count):
        lower = previous + 1
        upper = count - (section_count - section_index)
        target = total_units * section_index / section_count
        ideal = _nearest_boundary(weights, target, lower=lower, upper=upper)
        boundary = _snap_boundary(
            items,
            ideal,
            lower=lower,
            upper=upper,
            snap_paragraphs=snap_paragraphs,
        )
        boundaries.append(boundary)
        previous = boundary
    cuts = [0, *boundaries, count]
    return [items[cuts[index] : cuts[index + 1]] for index in range(len(cuts) - 1)]


def split_section_in_half(
    paragraphs: Sequence[SourceParagraph],
) -> tuple[list[SourceParagraph], list[SourceParagraph]]:
    items = list(paragraphs)
    if len(items) < 2:
        raise ValueError("Cannot split a section with fewer than two paragraphs")
    weights = [estimate_source_units(paragraph.text) for paragraph in items]
    target = math.fsum(weights) / 2
    best_index = _nearest_boundary(weights, target, lower=1, upper=len(items) - 1)
    return items[:best_index], items[best_index:]


def compute_section_cap(
    samples: Sequence[CalibrationSample],
    output_budget: int,
    *,
    default_cap: int = DEFAULT_SECTION_TARGET_UNITS,
    min_samples: int = CALIBRATION_MIN_SAMPLES,
    safety_factor: float = OUTPUT_SAFETY_FACTOR,
) -> CalibrationDecision:
    if output_budget <= 0:
        raise ValueError("output_budget must be greater than zero")
    if default_cap <= 0:
        raise ValueError("default_cap must be greater than zero")
    valid = [
        sample
        for sample in samples
        if sample.source_units > 0 and sample.reported_output_tokens > 0
    ]
    if len(valid) < min_samples:
        return CalibrationDecision(default_cap, len(valid), None, False)
    median_ratio = statistics.median(
        sample.reported_output_tokens / sample.source_units for sample in valid
    )
    raw_cap = math.floor(safety_factor * output_budget / median_ratio)
    cap_units = min(default_cap, max(1, raw_cap))
    return CalibrationDecision(cap_units, len(valid), float(median_ratio), cap_units < default_cap)
