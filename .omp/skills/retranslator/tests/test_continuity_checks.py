import subprocess
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree

import pytest
from _proofread_harness import structured_stream
from pydantic import ValidationError

from retranslator import store
from retranslator.continuity import (
    CandidateStemLink,
    ConfirmedDefect,
    ContinuityFinding,
    EligibleDialogueRecord,
    EligibleEvidence,
    EligibleTerm,
    build_focused_review_payload,
    detect_pause_spelling_conflicts,
    detect_register_conflicts,
    detect_stem_lookback_conflicts,
    filter_q140_surface_defects,
    load_eligible_evidence,
    run_continuity_and_surface_checks,
    run_focused_source_review,
)
from retranslator.contracts import (
    AlignmentOut,
    AlignmentRow,
    ContinuityCheckOut,
    FocusedReviewOut,
    MemoryDialogueRecord,
    MemoryOut,
    MemoryTerm,
    RepairOut,
    SurfaceDefect,
)
from retranslator.memory import SectionMemorySlice, extract_chapter_memory
from retranslator.omp_client import OmpClient
from retranslator.sectioning import estimate_tokens
from retranslator.translation import SourceParagraph

MODEL = "opencode-go/deepseek-v4.1-flash:high"


class StructuredWorker:
    def __init__(self, responder):
        self.responder = responder
        self.payloads = []
        self.prompts = []
        self.models = []

    def __call__(self, argv, **kwargs):
        root = ElementTree.fromstring(kwargs["input"])
        self.payloads.append(root)
        self.models.append(argv[argv.index("--model") + 1])
        self.prompts.append(
            Path(argv[argv.index("--system-prompt") + 1]).read_text(encoding="utf-8")
        )
        data = self.responder(root)
        return subprocess.CompletedProcess(argv, 0, structured_stream(data), b"")


def alignment_for(count):
    return AlignmentOut(
        alignments=[
            AlignmentRow(source_seq=index, target_seqs=[index]) for index in range(1, count + 1)
        ],
        missing_source_quotes=[],
    )


def make_evidence(
    *,
    chapter_num=3,
    terms=None,
    aliases=None,
    dialogue=None,
    prompt_terms=(),
    prompt_pairs=(),
):
    return EligibleEvidence(
        chapter_num=chapter_num,
        terms_by_key=terms or {},
        aliases_by_key=aliases or {},
        dialogue_by_pair=dialogue or {},
        prompt_term_keys=frozenset(prompt_terms),
        prompt_dialogue_pairs=frozenset(prompt_pairs),
    )


def term(
    source,
    target,
    *,
    entity_type="place",
    entity_id=1,
    is_override=False,
    in_prompt=False,
):
    return EligibleTerm(
        source_term=source,
        target_term=target,
        entity_type=entity_type,
        entity_id=entity_id,
        is_override=is_override,
        in_prompt=in_prompt,
    )


def prior_dialogue(
    *,
    chapter_num=1,
    speaker="Alice",
    addressee="Bob",
    speaker_entity_id=1,
    addressee_entity_id=2,
    register="vy",
    title_used=None,
    source_excerpt="Hello",
    russian_excerpt="Здравствуй",
    in_prompt=False,
):
    return EligibleDialogueRecord(
        chapter_num=chapter_num,
        speaker_key=speaker.casefold(),
        addressee_key=addressee.casefold(),
        source_speaker_form=speaker,
        source_addressee_form=addressee,
        speaker_entity_id=speaker_entity_id,
        addressee_entity_id=addressee_entity_id,
        register=register,
        title_used=title_used,
        source_excerpt=source_excerpt,
        russian_excerpt=russian_excerpt,
        in_prompt=in_prompt,
    )


def current_dialogue(
    *,
    speaker="Alice",
    addressee="Bob",
    register="ty",
    title_used=None,
    speaker_canonical=None,
    addressee_canonical=None,
    source_excerpt="Hi",
    russian_excerpt="Привет",
):
    return MemoryDialogueRecord(
        source_speaker_form=speaker,
        source_addressee_form=addressee,
        speaker_canonical_source=speaker_canonical,
        addressee_canonical_source=addressee_canonical,
        register=register,
        title_used=title_used,
        source_excerpt=source_excerpt,
        russian_excerpt=russian_excerpt,
    )


def test_contracts_expose_strict_q140_focused_review_and_repair_models():
    assert MemoryOut().continuity_check == ContinuityCheckOut()

    memory = MemoryOut.model_validate(
        {
            "continuity_check": {
                "surface_defects": [
                    {
                        "para_seq": 2,
                        "defect_type": "corrupted_word",
                        "excerpt": "Каэен",
                        "reason": "Dropped consonant",
                    }
                ]
            }
        }
    )
    assert memory.continuity_check.surface_defects[0].para_seq == 2

    for invalid in (
        {"para_seq": 0, "defect_type": "corrupted_word", "excerpt": "x", "reason": "r"},
        {"para_seq": 2, "defect_type": "style", "excerpt": "x", "reason": "r"},
        {
            "para_seq": 2,
            "defect_type": "corrupted_word",
            "excerpt": "x",
            "reason": "r",
            "extra": True,
        },
    ):
        with pytest.raises(ValidationError):
            SurfaceDefect.model_validate(invalid)

    review = FocusedReviewOut.model_validate(
        {
            "decisions": [
                {
                    "finding_id": "f1",
                    "confirmed": True,
                    "provenance": "ignored_prompt_evidence",
                    "reason": "Target diverges",
                    "expected_target": "Каэлен",
                }
            ]
        }
    )
    assert review.decisions[0].provenance == "ignored_prompt_evidence"
    with pytest.raises(ValidationError):
        FocusedReviewOut.model_validate(
            {
                "decisions": [
                    {
                        "finding_id": "f1",
                        "confirmed": True,
                        "provenance": "unknown",
                        "reason": "r",
                    }
                ]
            }
        )

    repair = RepairOut.model_validate({"action": "KEEP", "reason": "Already correct"})
    assert repair.alters_memory is False and repair.replacement_paragraphs == []
    with pytest.raises(ValidationError):
        RepairOut.model_validate({"action": "EDIT", "reason": "r"})


def test_load_eligible_evidence_enforces_cutoff_override_precedence_and_flags(tmp_path):
    db_path = tmp_path / "book.db"
    overrides_path = tmp_path / "glossary-overrides.tsv"
    overrides_path.write_text(
        "Override Place\tПереопределено\tplace\nNew Override\tНовый\tconcept\n",
        encoding="utf-8",
    )
    with closing(store.open_writer(db_path)) as conn:
        store.init_schema(conn)
        with store.write_transaction(conn):
            for chapter_num in (1, 2, 3):
                conn.execute(
                    "INSERT INTO chapters (chapter_num, original_heading) VALUES (?, ?)",
                    (chapter_num, f"Chapter {chapter_num}"),
                )
            conn.execute(
                "INSERT INTO glossary "
                "(entity_id, type, source, target, origin, origin_chapter_num) "
                "VALUES (1, 'place', 'Old Place', 'Старое Место', 'auto', 1)"
            )
            conn.execute(
                "INSERT INTO glossary "
                "(entity_id, type, source, target, origin, origin_chapter_num) "
                "VALUES (2, 'place', 'Override Place', 'БД', 'auto', 2)"
            )
            conn.execute(
                "INSERT INTO glossary "
                "(entity_id, type, source, target, origin, origin_chapter_num) "
                "VALUES (3, 'place', 'Future Place', 'Будущее', 'auto', 3)"
            )
            conn.execute(
                "INSERT INTO glossary "
                "(entity_id, type, source, target, origin, origin_chapter_num) "
                "VALUES (4, 'character', 'Hero', 'Герой', 'auto', 1)"
            )
            conn.execute(
                "INSERT INTO glossary_aliases "
                "(entity_id, source_alias, target_alias, origin, origin_chapter_num, "
                "link_chapter_num) VALUES (4, 'Al', 'Эл', 'auto', 1, 1)"
            )
            conn.execute(
                "INSERT INTO glossary_aliases "
                "(entity_id, source_alias, target_alias, origin, origin_chapter_num, "
                "link_chapter_num) VALUES (3, 'Alias Future', 'Будущий Алиас', 'auto', 3, 3)"
            )
            conn.execute(
                "INSERT INTO dialogue_records "
                "(chapter_num, source_speaker_form, source_addressee_form, register, "
                "source_excerpt, russian_excerpt) "
                "VALUES (1, 'Alice', 'Bob', 'vy', 'Hello', 'Здравствуй')"
            )
            conn.execute(
                "INSERT INTO dialogue_records "
                "(chapter_num, source_speaker_form, source_addressee_form, register, "
                "source_excerpt, russian_excerpt) "
                "VALUES (2, 'Alice', 'Bob', 'ty', 'Hi', 'Привет')"
            )
            conn.execute(
                "INSERT INTO dialogue_records "
                "(chapter_num, source_speaker_form, source_addressee_form, register, "
                "source_excerpt, russian_excerpt) "
                "VALUES (3, 'Alice', 'Bob', 'plural', 'You all', 'Вы все')"
            )

        evidence = load_eligible_evidence(
            conn,
            chapter_num=3,
            overrides_path=overrides_path,
            prompt_term_keys={"Override Place"},
            prompt_dialogue_pairs={("Alice", "Bob")},
        )

    assert "future place" not in evidence.terms_by_key
    assert "old place" in evidence.terms_by_key
    assert evidence.terms_by_key["old place"].in_prompt is False
    override = evidence.terms_by_key["override place"]
    assert override.target_term == "Переопределено"
    assert override.is_override is True
    assert override.in_prompt is True
    assert evidence.terms_by_key["new override"].is_override is True

    revealed_alias = evidence.aliases_by_key["al"]
    assert revealed_alias.entity_id == 4
    assert revealed_alias.entity_type == "character"
    future_alias = evidence.aliases_by_key["alias future"]
    assert future_alias.target_term == "Будущий Алиас"
    assert future_alias.entity_id is None

    records = evidence.dialogue_by_pair[("alice", "bob")]
    assert [record.chapter_num for record in records] == [2, 1]
    assert all(record.chapter_num < 3 for record in records)
    assert all(record.in_prompt for record in records)
    assert evidence.prompt_dialogue_pairs == frozenset({("alice", "bob")})


def test_stem_lookback_flags_cjk_stem_rendering_conflict_and_keeps_links_separate():
    source = [
        SourceParagraph(1, "银望的钟声响起。", False),
        SourceParagraph(2, "他在银望长大。", False),
        SourceParagraph(3, "旅途漫长。", False),
        SourceParagraph(4, "银望城高耸入云。", False),
    ]
    target = [
        "Звон Серебряного Дозора звучал.",
        "Он вырос в Серебряном Дозоре.",
        "Путь был долог.",
        "Силвервотч возвышался.",
    ]
    memory = MemoryOut(terms=[MemoryTerm(source="银望城", target="Силвервотч", type="place")])
    evidence = make_evidence(
        terms={"银望城": term("银望城", "Силвервотч", in_prompt=True)},
        prompt_terms=("银望城",),
    )

    links, findings = detect_stem_lookback_conflicts(
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(4),
        memory=memory,
        evidence=evidence,
    )

    assert len(links) == 2
    assert {link.earlier_source_seq for link in links} == {1, 2}
    assert all(isinstance(link, CandidateStemLink) for link in links)
    assert all(link.full_source == "银望城" and link.stem_source == "银望" for link in links)
    assert all(link.full_source_seq == 4 and link.entity_type == "place" for link in links)
    assert {finding.source_para_seqs for finding in findings} == {(1, 4), (2, 4)}
    for finding in findings:
        assert finding.check_kind == "stem_lookback"
        assert finding.expected_target == "Силвервотч"
        assert "Серебрян" in finding.observed_target
        assert finding.source_term == "银望城"
        assert finding.provenance_hint == "ignored_prompt_evidence"
    assert [item.source for item in memory.terms] == ["银望城"]
    assert list(evidence.terms_by_key) == ["银望城"]


def test_stem_lookback_passes_consistent_inflected_rendering_and_alphabetic_stems():
    source = [
        SourceParagraph(1, "The Silverwatch banners flew.", False),
        SourceParagraph(2, "Silverwatch Citadel stood.", False),
    ]
    consistent_target = [
        "Знамена Силвервотча развевались.",
        "Цитадель Силвервотч стояла.",
    ]
    memory = MemoryOut(
        terms=[MemoryTerm(source="Silverwatch Citadel", target="Силвервотч", type="organization")]
    )
    links, findings = detect_stem_lookback_conflicts(
        source_paragraphs=source,
        target_paragraphs=consistent_target,
        alignment=alignment_for(2),
        memory=memory,
        evidence=make_evidence(),
    )
    assert len(links) == 1
    assert links[0].stem_source == "Silverwatch"
    assert findings == []

    lowercase_source = [
        SourceParagraph(1, "The silverwatch banners flew.", False),
        SourceParagraph(2, "Silverwatch Citadel stood.", False),
    ]
    links, findings = detect_stem_lookback_conflicts(
        source_paragraphs=lowercase_source,
        target_paragraphs=consistent_target,
        alignment=alignment_for(2),
        memory=memory,
        evidence=make_evidence(),
    )
    assert links == []
    assert findings == []


def test_stem_lookback_flags_divergent_aligned_rendering_despite_matching_stem_glossary():
    source = [
        SourceParagraph(1, "The Silverwatch banners flew.", False),
        SourceParagraph(2, "Silverwatch Citadel stood.", False),
    ]
    target = [
        "Знамена Серебряного Дозора развевались.",
        "Цитадель Силвервотч стояла.",
    ]
    memory = MemoryOut(
        terms=[
            MemoryTerm(
                source="Silverwatch Citadel",
                target="Силвервотч",
                type="organization",
            )
        ]
    )
    evidence = make_evidence(
        terms={
            "silverwatch citadel": term(
                "Silverwatch Citadel", "Силвервотч", entity_type="organization"
            ),
            "silverwatch": term("Silverwatch", "Силвервотч", entity_type="organization"),
        }
    )

    links, findings = detect_stem_lookback_conflicts(
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(2),
        memory=memory,
        evidence=evidence,
    )

    assert len(links) == 1
    assert len(findings) == 1
    assert findings[0].expected_target == "Силвервотч"
    assert findings[0].observed_target == target[0]


def test_stem_lookback_accepts_matching_aligned_rendering_despite_differing_stem_glossary():
    source = [
        SourceParagraph(1, "The Silverwatch banners flew.", False),
        SourceParagraph(2, "Silverwatch Citadel stood.", False),
    ]
    target = [
        "Знамена Силвервотча развевались.",
        "Цитадель Силвервотч стояла.",
    ]
    memory = MemoryOut(
        terms=[
            MemoryTerm(
                source="Silverwatch Citadel",
                target="Силвервотч",
                type="organization",
            )
        ]
    )
    evidence = make_evidence(
        terms={
            "silverwatch citadel": term(
                "Silverwatch Citadel", "Силвервотч", entity_type="organization"
            ),
            "silverwatch": term("Silverwatch", "Серебряный Дозор", entity_type="organization"),
        }
    )

    links, findings = detect_stem_lookback_conflicts(
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(2),
        memory=memory,
        evidence=evidence,
    )

    assert len(links) == 1
    assert findings == []


@pytest.mark.parametrize(
    ("source_text", "source_term", "target_text", "should_flag"),
    [
        ("克……克莱恩抬起头。", "克莱恩", "К… Каэен поднял голову.", True),
        ("克……克莱恩抬起头。", "克莱恩", "К… Каэлена подняла голову.", False),
        ("克……克莱恩抬起头。", "克莱恩", "Каэ… лену подняла голову.", False),
        ("Ka... Kaelen looked up.", "Kaelen", "К… Каэлен поднял голову.", False),
        ("К... Каэлен поднял голову.", "Каэлен", "К… Каэен поднял голову.", True),
    ],
)
def test_pause_spelling_validates_joined_target_against_canonical_and_preserves_prose(
    source_text, source_term, target_text, should_flag
):
    source = [SourceParagraph(1, source_text, False)]
    target = [target_text]
    memory = MemoryOut(
        terms=[
            MemoryTerm(source=source_term, target="Каэлен", type="character"),
        ]
    )
    evidence = make_evidence(
        terms={source_term.casefold(): term(source_term, "Каэлен", entity_type="character")}
    )
    original_source = [paragraph.text for paragraph in source]
    original_target = list(target)

    findings = detect_pause_spelling_conflicts(
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(1),
        memory=memory,
        evidence=evidence,
    )

    assert bool(findings) is should_flag
    if should_flag:
        finding = findings[0]
        assert finding.check_kind == "pause_spelling"
        assert finding.expected_target == "Каэлен"
        assert finding.observed_target == "Каэен"
        assert finding.source_term == source_term
        assert finding.source_para_seqs == (1,)
        assert finding.target_para_seqs == (1,)
        assert finding.provenance_hint == "retrieval_miss"
    assert [paragraph.text for paragraph in source] == original_source
    assert target == original_target


def test_pause_spelling_uses_missing_evidence_provenance_without_eligible_term():
    source = [SourceParagraph(1, "Ka... Kaelen looked up.", False)]
    target = ["К… Каэен поднял голову."]
    memory = MemoryOut(terms=[MemoryTerm(source="Kaelen", target="Каэлен", type="character")])

    findings = detect_pause_spelling_conflicts(
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(1),
        memory=memory,
        evidence=make_evidence(),
    )

    assert len(findings) == 1
    assert findings[0].provenance_hint == "missing_evidence"


def register_case(prior_register, current_register, *, prompt=False, source_text="Hi", **kwargs):
    prior = prior_dialogue(register=prior_register, in_prompt=prompt, **kwargs)
    current = current_dialogue(register=current_register)
    memory = MemoryOut(dialogue_records=[current])
    evidence = make_evidence(
        dialogue={("alice", "bob"): (prior,)},
        prompt_pairs=(("alice", "bob"),) if prompt else (),
    )
    source = [SourceParagraph(1, source_text, False)]
    target = ["Привет"]
    findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(1),
        memory=memory,
        evidence=evidence,
    )
    return findings, memory, source, target


@pytest.mark.parametrize(
    ("prior_register", "current_register", "expected"),
    [
        ("vy", "vy", False),
        ("ty", "ty", False),
        ("vy", "ty", True),
        ("ty", "vy", True),
        ("plural", "plural", False),
        ("vy", "plural", False),
        ("plural", "ty", False),
        ("vy", "unknown", True),
    ],
)
def test_register_tracking_handles_stable_switch_and_plural_controls(
    prior_register, current_register, expected
):
    findings, _, _, _ = register_case(prior_register, current_register)
    assert bool(findings) is expected
    if expected:
        assert findings[0].check_kind == "register"
        assert findings[0].expected_target == prior_register
        assert findings[0].observed_target == current_register
        assert findings[0].provenance_hint == "retrieval_miss"


def test_register_tracking_reports_prompt_evidence_provenance_and_respects_explicit_changes():
    findings, _, _, _ = register_case("vy", "ty", prompt=True)
    assert len(findings) == 1
    assert findings[0].provenance_hint == "ignored_prompt_evidence"

    findings, _, _source, _target = register_case(
        "vy",
        "ty",
        source_text="— Говори мне «ты», — сказала она.",
    )
    assert findings == []


def test_register_tracking_scopes_explicit_address_change_to_current_scene():
    prior = prior_dialogue(register="vy")
    current = current_dialogue(register="ty", source_excerpt="Hi")
    memory = MemoryOut(dialogue_records=[current])
    evidence = make_evidence(dialogue={("alice", "bob"): (prior,)})
    source = [
        SourceParagraph(1, "— Перейдём на «ты», — сказала она.", False),
        SourceParagraph(2, "***", True),
        SourceParagraph(3, "Hi", False),
    ]
    target = ["— Перейдём на «ты», — сказала она.", "***", "Привет."]

    findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(3),
        memory=memory,
        evidence=evidence,
    )

    assert len(findings) == 1
    assert findings[0].expected_target == "vy"
    assert findings[0].observed_target == "ty"


def test_register_tracking_uses_latest_prior_given_name_baseline():
    older = prior_dialogue(
        chapter_num=1,
        addressee="Herr Schmidt",
        addressee_entity_id=2,
        title_used="Herr",
        register="vy",
    )
    newer = prior_dialogue(
        chapter_num=2,
        addressee="Hans",
        addressee_entity_id=2,
        title_used=None,
        register="vy",
    )
    current = current_dialogue(
        addressee="Hans",
        addressee_canonical="Hans",
        title_used=None,
        register="vy",
        source_excerpt="Hans",
    )
    findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=[SourceParagraph(1, "Hans.", False)],
        target_paragraphs=["Ханс."],
        alignment=alignment_for(1),
        memory=MemoryOut(dialogue_records=[current]),
        evidence=make_evidence(
            dialogue={("alice", "hans"): (older, newer)},
            terms={
                "hans": term("Hans", "Ханс", entity_type="character", entity_id=2),
            },
        ),
    )
    assert findings == []


def test_register_tracking_respects_explicit_address_change_for_title_and_given_name():
    prior = prior_dialogue(
        addressee="Herr Schmidt",
        addressee_entity_id=2,
        title_used="Herr",
        register="vy",
    )
    shifted = current_dialogue(
        addressee="Ганс",
        addressee_canonical="Ганс",
        title_used=None,
        register="ty",
        source_excerpt="— Зови меня просто Ганс, — сказал он.",
        russian_excerpt="— Зови меня просто Ганс, — сказал он.",
    )
    retitled = current_dialogue(
        addressee="Ганс",
        addressee_canonical="Ганс",
        title_used="Doctor",
        register="ty",
        source_excerpt="— Зови меня просто Ганс, — сказал он.",
        russian_excerpt="— Зови меня просто Ганс, — сказал он.",
    )
    unmotivated = current_dialogue(
        addressee="Ганс",
        addressee_canonical="Ганс",
        title_used="Doctor",
        register="ty",
        source_excerpt="Hi",
        russian_excerpt="Привет.",
    )
    source = [
        SourceParagraph(1, "— Зови меня просто Ганс, — сказал он.", False),
        SourceParagraph(2, "***", True),
        SourceParagraph(3, "Hi", False),
    ]
    target = ["— Зови меня просто Ганс, — сказал он.", "***", "Привет."]
    findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=source,
        target_paragraphs=target,
        alignment=alignment_for(3),
        memory=MemoryOut(dialogue_records=[shifted, retitled, unmotivated]),
        evidence=make_evidence(
            dialogue={("alice", "ганс"): (prior,)},
            terms={
                "ганс": term("Ганс", "Ганс", entity_type="character", entity_id=2),
            },
        ),
    )
    assert [finding for finding in findings if finding.source_excerpt != "Hi"] == []
    assert len(findings) == 3
    reasons = [finding.reason.casefold() for finding in findings]
    assert any("register" in reason for reason in reasons)
    assert any("title" in reason for reason in reasons)
    assert any("given name" in reason for reason in reasons)


def test_register_tracking_keeps_pairs_independent_and_checks_title_and_given_name():
    prior_bob = prior_dialogue(addressee="Bob", addressee_entity_id=2, register="vy")
    prior_carol = prior_dialogue(
        speaker="Alice", addressee="Carol", addressee_entity_id=3, register="ty"
    )
    current_bob = current_dialogue(addressee="Bob", addressee_canonical="Bob", register="ty")
    current_carol = current_dialogue(addressee="Carol", addressee_canonical="Carol", register="ty")
    memory = MemoryOut(dialogue_records=[current_bob, current_carol])
    evidence = make_evidence(
        dialogue={
            ("alice", "bob"): (prior_bob,),
            ("alice", "carol"): (prior_carol,),
        },
        terms={
            "bob": term("Bob", "Боб", entity_type="character", entity_id=2),
            "carol": term("Carol", "Кэрол", entity_type="character", entity_id=3),
        },
    )
    findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=[SourceParagraph(1, "Hi Bob. Hi Carol.", False)],
        target_paragraphs=["Привет, Боб. Привет, Кэрол."],
        alignment=alignment_for(1),
        memory=memory,
        evidence=evidence,
    )
    assert len(findings) == 1
    assert findings[0].source_term == "Bob"
    assert findings[0].observed_target == "ty"

    titled_prior = prior_dialogue(title_used="Herr", register="vy")
    titled_current = current_dialogue(register="vy", title_used="Doctor")
    title_findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=[SourceParagraph(1, "Herr.", False)],
        target_paragraphs=["Господин."],
        alignment=alignment_for(1),
        memory=MemoryOut(dialogue_records=[titled_current]),
        evidence=make_evidence(dialogue={("alice", "bob"): (titled_prior,)}),
    )
    assert len(title_findings) == 1
    assert "title" in title_findings[0].reason.casefold()

    name_prior = prior_dialogue(
        addressee="Müller", addressee_entity_id=2, title_used="Herr", register="vy"
    )
    name_current = current_dialogue(
        addressee="Schmidt",
        addressee_canonical="Schmidt",
        title_used="Herr",
        register="vy",
    )
    name_findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=[SourceParagraph(1, "Herr Schmidt.", False)],
        target_paragraphs=["Господин Шмидт."],
        alignment=alignment_for(1),
        memory=MemoryOut(dialogue_records=[name_current]),
        evidence=make_evidence(
            dialogue={("alice", "müller"): (name_prior,)},
            terms={
                "müller": term("Müller", "Мюллер", entity_type="character", entity_id=2),
                "schmidt": term("Schmidt", "Шмидт", entity_type="character", entity_id=2),
            },
        ),
    )
    assert len(name_findings) == 1
    assert "given name" in name_findings[0].reason.casefold()


@pytest.mark.parametrize("current_register", ["mixed", "unknown"])
def test_register_ambiguity_does_not_short_circuit_title_and_given_name_checks(
    current_register,
):
    prior = prior_dialogue(
        addressee="Müller", addressee_entity_id=2, title_used="Herr", register="vy"
    )
    current = current_dialogue(
        addressee="Schmidt",
        addressee_canonical="Schmidt",
        title_used="Doctor",
        register=current_register,
        source_excerpt="Herr Schmidt.",
    )
    findings = detect_register_conflicts(
        chapter_num=3,
        source_paragraphs=[SourceParagraph(1, "Herr Schmidt.", False)],
        target_paragraphs=["Господин Шмидт."],
        alignment=alignment_for(1),
        memory=MemoryOut(dialogue_records=[current]),
        evidence=make_evidence(
            dialogue={("alice", "müller"): (prior,)},
            terms={
                "müller": term("Müller", "Мюллер", entity_type="character", entity_id=2),
                "schmidt": term("Schmidt", "Шмидт", entity_type="character", entity_id=2),
            },
        ),
    )

    reasons = [finding.reason.casefold() for finding in findings]
    assert len(findings) == 3
    assert any("ambigu" in reason for reason in reasons)
    assert any("title" in reason for reason in reasons)
    assert any("given name" in reason for reason in reasons)


def test_q140_filter_drops_out_of_range_and_valid_rosenthal_dialogue_punctuation():
    alignment = AlignmentOut(
        alignments=[
            AlignmentRow(source_seq=1, target_seqs=[1]),
            AlignmentRow(source_seq=2, target_seqs=[2]),
            AlignmentRow(source_seq=3, target_seqs=[3, 4]),
        ],
        missing_source_quotes=[],
    )
    target_paragraphs = [
        "Он пришли домой.",
        "Каэен поднял голову.",
        "— Привет. — Пока.",
        "— Пойдём, — сказал он. —. Независимое предложение.",
    ]
    defects = [
        SurfaceDefect(
            para_seq=1,
            defect_type="grammar_agreement",
            excerpt="Он пришли",
            reason="Singular pronoun with plural verb",
        ),
        SurfaceDefect(
            para_seq=9,
            defect_type="corrupted_word",
            excerpt="x",
            reason="Out of range",
        ),
        SurfaceDefect(
            para_seq=2,
            defect_type="corrupted_word",
            excerpt="Каэен",
            reason="Dropped consonant",
        ),
        SurfaceDefect(
            para_seq=3,
            defect_type="merged_dialogue",
            excerpt="— Привет. — Пока.",
            reason="Two speakers merged",
        ),
        SurfaceDefect(
            para_seq=4,
            defect_type="merged_dialogue",
            excerpt="— Пойдём, — сказал он. —. Независимое предложение.",
            reason="Mistakenly flagged dash punctuation",
        ),
    ]

    confirmed = filter_q140_surface_defects(
        defects,
        target_paragraphs=target_paragraphs,
        target_lang="ru",
        alignment=alignment,
    )

    assert [item.observed_target for item in confirmed] == [
        "Он пришли",
        "Каэен",
        "— Привет. — Пока.",
    ]
    assert all(isinstance(item, ConfirmedDefect) for item in confirmed)
    assert all(item.source_stage == "surface" for item in confirmed)
    assert all(item.provenance is None for item in confirmed)
    assert confirmed[0].target_para_seqs == (1,)
    assert confirmed[0].source_para_seqs == (1,)
    assert confirmed[0].affects_memory is False
    assert confirmed[1].affects_memory is True
    assert confirmed[2].source_para_seqs == (3,)
    assert confirmed[2].affects_memory is True


def test_q140_filter_accepts_russian_shorthand_rosenthal_and_keeps_other_languages():
    alignment = alignment_for(2)
    target_paragraphs = [
        "— ... —. Снаружи уже темнело.",
        "— Пойдём, — сказал он. — Снаружи уже темнело.",
    ]
    defects = [
        SurfaceDefect(
            para_seq=1,
            defect_type="merged_dialogue",
            excerpt=target_paragraphs[0],
            reason="Punctuation",
        ),
        SurfaceDefect(
            para_seq=2,
            defect_type="merged_dialogue",
            excerpt=target_paragraphs[1],
            reason="Punctuation",
        ),
    ]
    assert (
        filter_q140_surface_defects(
            defects, target_paragraphs=target_paragraphs, target_lang="ru-RU", alignment=alignment
        )
        == []
    )
    assert (
        len(
            filter_q140_surface_defects(
                defects,
                target_paragraphs=target_paragraphs,
                target_lang="en",
                alignment=alignment,
            )
        )
        == 2
    )


def test_focused_review_payload_contains_only_conflicting_passages_and_respects_budget():
    finding = ContinuityFinding(
        finding_id="pause_spelling-1",
        check_kind="pause_spelling",
        source_para_seqs=(2,),
        target_para_seqs=(2,),
        source_excerpt="Ka... Kaelen looked up.",
        target_excerpt="К… Каэен поднял голову.",
        prior_evidence="Каэлен",
        expected_target="Каэлен",
        observed_target="Каэен",
        source_term="Kaelen",
        entity_id=7,
        provenance_hint="retrieval_miss",
        reason="Dropped consonant in paused name",
    )
    source = [
        SourceParagraph(1, "Unrelated opening.", False),
        SourceParagraph(2, "Ka... Kaelen looked up.", False),
        SourceParagraph(3, "Unrelated ending.", False),
    ]
    target = ["Постороннее начало.", "К… Каэен поднял голову.", "Посторонний конец."]

    payload = build_focused_review_payload(
        chapter_num=3,
        target_lang="ru",
        findings=[finding],
        source_paragraphs=source,
        target_paragraphs=target,
    )
    root = ElementTree.fromstring(payload)
    assert root.tag == "focused_review_request"
    assert root.findtext("chapter_number") == "3"
    assert root.findtext("target_language") == "ru"
    nodes = root.findall("./findings/finding")
    assert len(nodes) == 1
    assert nodes[0].attrib["id"] == "pause_spelling-1"
    assert "Ka... Kaelen looked up." in payload
    assert "К… Каэен поднял голову." in payload
    assert "Каэлен" in payload
    assert "Unrelated opening." not in payload
    assert "Постороннее начало." not in payload

    huge_source = [
        SourceParagraph(1, "x" * 4000, False),
        SourceParagraph(2, "y" * 4000, False),
    ]
    huge_target = ["a" * 4000, "b" * 4000]
    huge_finding = ContinuityFinding(
        finding_id="stem_lookback-1",
        check_kind="stem_lookback",
        source_para_seqs=(1, 2),
        target_para_seqs=(1, 2),
        source_excerpt="x" * 4000,
        target_excerpt="b" * 4000,
        prior_evidence="c" * 4000,
        expected_target="expected",
        observed_target="observed",
        source_term="term",
        entity_id=None,
        provenance_hint="missing_evidence",
        reason="Conflict",
    )
    clipped = build_focused_review_payload(
        chapter_num=3,
        target_lang="ru",
        findings=[huge_finding],
        source_paragraphs=huge_source,
        target_paragraphs=huge_target,
        input_budget=1000,
    )
    assert estimate_tokens(clipped) <= 1000


def test_focused_source_review_calls_cheap_model_with_xml_request():
    finding = ContinuityFinding(
        finding_id="register-1",
        check_kind="register",
        source_para_seqs=(1,),
        target_para_seqs=(1,),
        source_excerpt="Hi",
        target_excerpt="Привет",
        prior_evidence="Здравствуй [vy]",
        expected_target="vy",
        observed_target="ty",
        source_term="Bob",
        entity_id=2,
        provenance_hint="ignored_prompt_evidence",
        reason="Unmotivated vy to ty",
    )
    worker = StructuredWorker(
        lambda root: {
            "decisions": [
                {
                    "finding_id": root.find("./findings/finding").attrib["id"],
                    "confirmed": True,
                    "provenance": "ignored_prompt_evidence",
                    "reason": "Confirmed shift",
                    "expected_target": "вы",
                }
            ]
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        result = run_focused_source_review(
            client=client,
            model_selector=MODEL,
            chapter_num=3,
            target_lang="ru",
            findings=[finding],
            source_paragraphs=[SourceParagraph(1, "Hi", False)],
            target_paragraphs=["Привет"],
        )
    assert len(result.decisions) == 1
    assert result.decisions[0].finding_id == "register-1"
    assert len(worker.payloads) == 1
    assert worker.payloads[0].tag == "focused_review_request"
    assert worker.models == [MODEL]
    assert "provenance" in worker.prompts[0].casefold()

    empty_worker = StructuredWorker(lambda root: {"decisions": []})
    with OmpClient(subprocess_runner=empty_worker) as client:
        empty = run_focused_source_review(
            client=client,
            model_selector=MODEL,
            chapter_num=3,
            target_lang="ru",
            findings=[],
            source_paragraphs=[],
            target_paragraphs=[],
        )
    assert empty.decisions == []
    assert empty_worker.payloads == []


def test_run_checks_folds_q140_without_focused_call_and_skips_check_four_when_clean():
    source = [SourceParagraph(1, "Он пришли домой.", False)]
    target = ["Он пришли домой."]
    memory = MemoryOut(
        continuity_check=ContinuityCheckOut(
            surface_defects=[
                SurfaceDefect(
                    para_seq=1,
                    defect_type="grammar_agreement",
                    excerpt="Он пришли",
                    reason="Agreement error",
                )
            ]
        )
    )
    worker = StructuredWorker(lambda root: {"decisions": []})
    with OmpClient(subprocess_runner=worker) as client:
        result = run_continuity_and_surface_checks(
            client=client,
            model_selector=MODEL,
            chapter_num=1,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment_for(1),
            memory=memory,
            evidence=make_evidence(chapter_num=1),
        )
    assert worker.payloads == []
    assert result.raw_findings == []
    assert len(result.confirmed_defects) == 1
    assert result.confirmed_defects[0].source_stage == "surface"


def test_run_checks_routes_continuity_conflicts_through_focused_review_then_merges_q140():
    source = [SourceParagraph(1, "Ka... Kaelen looked up.", False)]
    target = ["К… Каэен поднял голову."]
    memory = MemoryOut(
        terms=[MemoryTerm(source="Kaelen", target="Каэлен", type="character")],
        continuity_check=ContinuityCheckOut(
            surface_defects=[
                SurfaceDefect(
                    para_seq=1,
                    defect_type="corrupted_word",
                    excerpt="Каэен",
                    reason="Dropped consonant",
                )
            ]
        ),
    )
    evidence = make_evidence(terms={"kaelen": term("Kaelen", "Каэлен", entity_type="character")})
    original_source = [paragraph.text for paragraph in source]
    original_target = list(target)

    def responder(root):
        finding_node = root.find("./findings/finding")
        assert finding_node is not None
        return {
            "decisions": [
                {
                    "finding_id": finding_node.attrib["id"],
                    "confirmed": True,
                    "provenance": "retrieval_miss",
                    "reason": "Confirmed corrupted paused name",
                    "expected_target": "Каэлен",
                }
            ]
        }

    worker = StructuredWorker(responder)
    with OmpClient(subprocess_runner=worker) as client:
        result = run_continuity_and_surface_checks(
            client=client,
            model_selector=MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment_for(1),
            memory=memory,
            evidence=evidence,
        )

    assert len(worker.payloads) == 1
    assert len(result.raw_findings) == 1
    assert len(result.focused_review_decisions) == 1
    assert len(result.confirmed_defects) == 2
    continuity = [item for item in result.confirmed_defects if item.source_stage == "continuity"]
    surface = [item for item in result.confirmed_defects if item.source_stage == "surface"]
    assert len(continuity) == 1
    assert continuity[0].provenance == "retrieval_miss"
    assert continuity[0].expected_target == "Каэлен"
    assert continuity[0].observed_target == "Каэен"
    assert continuity[0].affects_memory is True
    assert len(surface) == 1
    assert "Каэен" in surface[0].observed_target
    assert [paragraph.text for paragraph in source] == original_source
    assert target == original_target


def test_run_checks_ignores_unconfirmed_focused_review_decision():
    source = [SourceParagraph(1, "Ka... Kaelen looked up.", False)]
    target = ["К… Каэен поднял голову."]
    memory = MemoryOut(terms=[MemoryTerm(source="Kaelen", target="Каэлен", type="character")])
    evidence = make_evidence(terms={"kaelen": term("Kaelen", "Каэлен", entity_type="character")})
    worker = StructuredWorker(
        lambda root: {
            "decisions": [
                {
                    "finding_id": root.find("./findings/finding").attrib["id"],
                    "confirmed": False,
                    "provenance": "retrieval_miss",
                    "reason": "Not a defect",
                }
            ]
        }
    )
    with OmpClient(subprocess_runner=worker) as client:
        result = run_continuity_and_surface_checks(
            client=client,
            model_selector=MODEL,
            chapter_num=3,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            alignment=alignment_for(1),
            memory=memory,
            evidence=evidence,
        )
    assert len(result.raw_findings) == 1
    assert result.confirmed_defects == []


def test_section_fallback_merges_q140_surface_defects_with_chapter_target_offsets():
    source = [
        SourceParagraph(1, "alpha", False),
        SourceParagraph(2, "beta", False),
        SourceParagraph(3, "gamma", False),
    ]
    target = ["Альфа", "Бета", "Гамма"]

    def responder(root):
        texts = [node.text for node in root.findall("./source_paragraphs/paragraph")]
        if texts == ["alpha", "beta"]:
            return {
                "continuity_check": {
                    "surface_defects": [
                        {
                            "para_seq": 1,
                            "defect_type": "grammar_agreement",
                            "excerpt": "Альфа",
                            "reason": "Section one defect",
                        }
                    ]
                }
            }
        defects = [
            {
                "para_seq": 1,
                "defect_type": "corrupted_word",
                "excerpt": "Бета",
                "reason": "Section two local first",
            },
            {
                "para_seq": 1,
                "defect_type": "corrupted_word",
                "excerpt": "Бета",
                "reason": "Section two local first",
            },
            {
                "para_seq": 2,
                "defect_type": "merged_dialogue",
                "excerpt": "Гамма",
                "reason": "Section two local second",
            },
        ]
        return {"continuity_check": {"surface_defects": defects}}

    worker = StructuredWorker(responder)
    slices = [
        SectionMemorySlice((source[0], source[1]), ("Альфа",)),
        SectionMemorySlice((source[2],), ("Бета", "Гамма")),
    ]
    with OmpClient(subprocess_runner=worker) as client:
        memory = extract_chapter_memory(
            client=client,
            model_selector=MODEL,
            chapter_num=1,
            target_lang="ru",
            source_paragraphs=source,
            target_paragraphs=target,
            stage="memory",
            section_slices=slices,
            input_budget=1,
        )

    assert len(worker.payloads) == 2
    defects = memory.continuity_check.surface_defects
    assert [defect.para_seq for defect in defects] == [1, 2, 3]
    assert [defect.defect_type for defect in defects] == [
        "grammar_agreement",
        "corrupted_word",
        "merged_dialogue",
    ]
