import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field

EntityType = Literal[
    "character",
    "place",
    "organization",
    "title",
    "ability",
    "item",
    "concept",
    "other",
]
DialogueRegister = Literal["ty", "vy", "plural", "mixed", "unknown"]


class AlignmentRow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_seq: int = Field(ge=1)
    target_seqs: list[int] = Field(min_length=1)


class AlignmentOut(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    alignments: list[AlignmentRow]
    missing_source_quotes: list[str]


class MemoryTerm(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source: str = Field(min_length=1, description="Source canonical term spelling")
    target: str = Field(min_length=1, description="Target translation for the term")
    type: EntityType = Field(default="other", description="Closed entity type")
    notes: str | None = Field(default=None, description="Optional terminology notes")
    gender: str | None = Field(default=None, description="Optional grammatical gender")
    speech: str | None = Field(default=None, description="Optional speech style profile")
    address_rules: str | None = Field(default=None, description="Optional address rules")


class MemoryAlias(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_alias: str = Field(min_length=1, description="Source Alias mapping spelling")
    target_alias: str = Field(min_length=1, description="Target Alias mapping spelling")
    canonical_source: str | None = Field(
        default=None,
        description="Canonical source term that reveals alias ownership",
    )


class MemoryCharacterFact(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    character_source: str = Field(min_length=1, description="Character canonical source form")
    fact_text: str = Field(min_length=1, description="Chapter-stamped character fact")


class MemoryDialogueRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_speaker_form: str = Field(min_length=1, description="Speaker form from the source")
    source_addressee_form: str = Field(min_length=1, description="Addressee form from the source")
    speaker_canonical_source: str | None = Field(
        default=None,
        description="Canonical source identity for the speaker when known",
    )
    addressee_canonical_source: str | None = Field(
        default=None,
        description="Canonical source identity for the addressee when known",
    )
    register: DialogueRegister = Field(
        default="unknown",
        description="Closed address register for the dialogue pair",
    )
    title_used: str | None = Field(default=None, description="Optional title used in address")
    source_excerpt: str = Field(min_length=1, description="Source evidence excerpt")
    russian_excerpt: str = Field(min_length=1, description="Target evidence excerpt")


class MemoryOut(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    terms: list[MemoryTerm] = Field(
        default_factory=list,
        description="New or observed canonical terms",
    )
    aliases: list[MemoryAlias] = Field(
        default_factory=list,
        description="Observed Alias mapping spellings and optional ownership reveals",
    )
    character_facts: list[MemoryCharacterFact] = Field(
        default_factory=list,
        description="Chapter-stamped character facts",
    )
    dialogue_records: list[MemoryDialogueRecord] = Field(
        default_factory=list,
        description="Source-verified speaker to addressee dialogue records",
    )
    chapter_entities: list[str] = Field(
        default_factory=list,
        description="Canonical source forms active in this chapter",
    )
    summary_l0: str = Field(default="", description="Short chapter summary")


class SchemaCache:
    def __init__(self) -> None:
        self._directory = TemporaryDirectory(prefix="retranslator-schema-")
        self._paths: dict[type[BaseModel], Path] = {}
        self._closed = False

    def get(self, model: type[BaseModel]) -> Path:
        if self._closed:
            raise RuntimeError("Schema cache is closed")
        if model not in self._paths:
            path = Path(self._directory.name) / f"schema-{len(self._paths)}.json"
            path.write_text(
                json.dumps(model.model_json_schema(), ensure_ascii=False), encoding="utf-8"
            )
            self._paths[model] = path
        return self._paths[model]

    def close(self) -> None:
        self._directory.cleanup()
        self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
