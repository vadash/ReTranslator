import re
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.resources import as_file
from itertools import pairwise
from pathlib import Path
from xml.etree import ElementTree

from retranslator import get_package_resource
from retranslator.constants import CHEAP_MODEL_INPUT_BUDGET_TOKENS
from retranslator.contracts import AlignmentOut, AlignmentRow
from retranslator.omp_client import OmpClient
from retranslator.sectioning import (
    OverflowFallbackResult,
    run_with_section_overflow_fallback,
)
from retranslator.translation import SourceParagraph


@dataclass(frozen=True, slots=True)
class SectionAlignmentSlice:
    source_paragraphs: tuple[SourceParagraph, ...]
    target_paragraphs: tuple[str, ...]


def is_scene_break_text(text: str) -> bool:
    compact = "".join(text.split())
    return bool(re.fullmatch(r"\*{3,}|[-—=◇]{3,}", compact))


class AlignmentInvariantError(ValueError):
    def __init__(self, violations: Sequence[str], offending_source_seqs: Sequence[int]) -> None:
        self.violations = tuple(violations)
        self.offending_source_seqs = tuple(sorted(set(offending_source_seqs)))
        super().__init__("; ".join(self.violations))


def validate_alignment(
    alignment: AlignmentOut,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
) -> AlignmentOut:
    source_count = len(source_paragraphs)
    target_count = len(target_paragraphs)
    expected_sources = list(range(1, source_count + 1))
    violations: list[str] = []
    offending: set[int] = set()

    def reject(message: str, source_seqs: Sequence[int]) -> None:
        violations.append(message)
        offending.update(seq for seq in source_seqs if 1 <= seq <= source_count)

    rows = alignment.alignments
    actual_sources = [row.source_seq for row in rows]
    if actual_sources != expected_sources:
        involved = set(expected_sources) - set(actual_sources)
        for position, seq in enumerate(actual_sources, 1):
            if seq != position:
                involved.update((position, seq))
        reject(
            f"Invariant 1: expected exactly one source row in order 1..M; got {actual_sources}",
            sorted(involved) or expected_sources,
        )

    target_sources: dict[int, set[int]] = defaultdict(set)
    for row in rows:
        targets = row.target_seqs
        if (
            not targets
            or any(t < 1 or t > target_count for t in targets)
            or any(right != left + 1 for left, right in pairwise(targets))
        ):
            reject(
                f"Invariant 2: source {row.source_seq} target indices must be a nonempty "
                f"contiguous ascending run within 1..{target_count}; got {targets}",
                [row.source_seq],
            )
        for target in targets:
            target_sources[target].add(row.source_seq)
        if (
            1 <= row.source_seq <= source_count
            and source_paragraphs[row.source_seq - 1].is_scene_break
            and any(
                1 <= target <= target_count
                and not is_scene_break_text(target_paragraphs[target - 1])
                for target in targets
            )
        ):
            reject(
                f"Invariant 6: source scene break {row.source_seq} maps to non-scene prose",
                [row.source_seq],
            )

    for target, sources in target_sources.items():
        if max(sources) - min(sources) + 1 != len(sources):
            reject(
                f"Invariant 3: target {target} is shared by non-adjacent sources {sorted(sources)}",
                range(max(1, min(sources)), min(source_count, max(sources)) + 1),
            )

    for previous, current in pairwise(rows):
        if (
            previous.target_seqs
            and current.target_seqs
            and min(current.target_seqs) < max(previous.target_seqs)
        ):
            reject(
                f"Invariant 4: target progression moves backwards between sources "
                f"{previous.source_seq} and {current.source_seq}",
                [previous.source_seq, current.source_seq],
            )

    orphaned = set(range(1, target_count + 1)) - target_sources.keys()
    if orphaned:
        neighbors: set[int] = set()
        for target in orphaned:
            neighbors.update(target_sources.get(target - 1, ()))
            neighbors.update(target_sources.get(target + 1, ()))
        reject(
            f"Invariant 5: orphaned target paragraphs {sorted(orphaned)}",
            sorted(neighbors) or expected_sources,
        )
    if alignment.missing_source_quotes:
        matched = [
            seq
            for seq, paragraph in enumerate(source_paragraphs, 1)
            if any(
                quote.strip() and quote.strip() in paragraph.text
                for quote in alignment.missing_source_quotes
            )
        ]
        reject(
            f"Invariant 5: omitted source quotes {alignment.missing_source_quotes!r}",
            matched or expected_sources,
        )

    if violations:
        raise AlignmentInvariantError(violations, sorted(offending) or expected_sources)
    return alignment


def build_alignment_user_payload(
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
) -> str:
    root = ElementTree.Element("alignment_request")
    source = ElementTree.SubElement(root, "source_paragraphs")
    for seq, paragraph in enumerate(source_paragraphs, 1):
        ElementTree.SubElement(
            source,
            "paragraph",
            {
                "seq": str(seq),
                "is_scene_break": str(paragraph.is_scene_break).lower(),
            },
        ).text = paragraph.text
    target = ElementTree.SubElement(root, "target_paragraphs")
    for seq, target_paragraph in enumerate(target_paragraphs, 1):
        ElementTree.SubElement(target, "paragraph", {"seq": str(seq)}).text = target_paragraph

    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="unicode")


def _normalize_section_slices(
    section_slices: Sequence[SectionAlignmentSlice] | None,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
) -> tuple[SectionAlignmentSlice, ...]:
    if not section_slices:
        return ()
    slices = tuple(
        SectionAlignmentSlice(tuple(item.source_paragraphs), tuple(item.target_paragraphs))
        for item in section_slices
    )
    flattened_sources = tuple(
        paragraph for section in slices for paragraph in section.source_paragraphs
    )
    flattened_targets = tuple(target for section in slices for target in section.target_paragraphs)
    if flattened_sources != tuple(source_paragraphs) or flattened_targets != tuple(
        target_paragraphs
    ):
        raise ValueError("Section slices must partition source and target paragraphs in order")
    return slices


def _chapter_source_seq(local_seq: int, source_count: int, source_offset: int) -> int:
    if source_count <= 0:
        return source_offset + 1
    return source_offset + min(max(local_seq, 1), source_count)


def merge_section_alignments(
    section_results: Sequence[tuple[AlignmentOut, SectionAlignmentSlice]],
) -> AlignmentOut:
    violations: list[str] = []
    offending: set[int] = set()
    rows: list[AlignmentRow] = []
    missing_quotes: list[str] = []
    source_offset = 0
    target_offset = 0
    for section_index, (alignment, section) in enumerate(section_results, 1):
        source_count = len(section.source_paragraphs)
        target_count = len(section.target_paragraphs)
        for row in alignment.alignments:
            source_ok = 1 <= row.source_seq <= source_count
            chapter_source = _chapter_source_seq(
                row.source_seq,
                source_count,
                source_offset,
            )
            if not source_ok:
                violations.append(
                    f"Section {section_index}: source_seq {row.source_seq} is outside "
                    f"1..{source_count}"
                )
                offending.add(chapter_source)
            bad_targets = [target for target in row.target_seqs if not 1 <= target <= target_count]
            if bad_targets:
                violations.append(
                    f"Section {section_index}: source {row.source_seq} has targets "
                    f"{bad_targets} outside 1..{target_count}"
                )
                offending.add(chapter_source)
            if source_ok and not bad_targets:
                rows.append(
                    AlignmentRow(
                        source_seq=row.source_seq + source_offset,
                        target_seqs=[target + target_offset for target in row.target_seqs],
                    )
                )
        missing_quotes.extend(alignment.missing_source_quotes)
        source_offset += source_count
        target_offset += target_count
    if violations:
        raise AlignmentInvariantError(violations, sorted(offending))
    return AlignmentOut(alignments=rows, missing_source_quotes=missing_quotes)


def _request_alignment(
    *,
    client: OmpClient,
    model_selector: str,
    prompt_path: Path,
    payload: str,
    stage: str,
) -> AlignmentOut:
    result = client.call_structured(
        model_selector=model_selector,
        system_prompt_path=prompt_path,
        user_prompt=payload,
        schema_model=AlignmentOut,
        stage=stage,
    )
    return result.data


def align_chapter(
    *,
    client: OmpClient,
    model_selector: str,
    source_paragraphs: Sequence[SourceParagraph],
    target_paragraphs: Sequence[str],
    stage: str = "align",
    section_slices: Sequence[SectionAlignmentSlice] | None = None,
    input_budget: int = CHEAP_MODEL_INPUT_BUDGET_TOKENS,
    on_overflow_fallback: Callable[[OverflowFallbackResult[AlignmentOut]], None] | None = None,
) -> AlignmentOut:
    payload = build_alignment_user_payload(source_paragraphs, target_paragraphs)
    slices = _normalize_section_slices(section_slices, source_paragraphs, target_paragraphs)
    with as_file(get_package_resource("prompts", "align.md")) as prompt_path:

        def run_chapter() -> AlignmentOut:
            return _request_alignment(
                client=client,
                model_selector=model_selector,
                prompt_path=prompt_path,
                payload=payload,
                stage=stage,
            )

        def run_section(section: SectionAlignmentSlice) -> AlignmentOut:
            section_payload = build_alignment_user_payload(
                section.source_paragraphs,
                section.target_paragraphs,
            )
            return _request_alignment(
                client=client,
                model_selector=model_selector,
                prompt_path=prompt_path,
                payload=section_payload,
                stage=stage,
            )

        def merge(results: Sequence[AlignmentOut]) -> AlignmentOut:
            return merge_section_alignments(list(zip(results, slices, strict=True)))

        fallback = run_with_section_overflow_fallback(
            chapter_payload_text=payload,
            run_chapter=run_chapter,
            sections=slices,
            run_section=run_section,
            merge=merge,
            input_budget=input_budget,
        )
    if fallback.used_fallback and on_overflow_fallback is not None:
        on_overflow_fallback(fallback)
    return validate_alignment(fallback.data, source_paragraphs, target_paragraphs)
