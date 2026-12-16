import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Self

from pydantic import BaseModel, ConfigDict, Field


class AlignmentRow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    source_seq: int = Field(ge=1)
    target_seqs: list[int] = Field(min_length=1)


class AlignmentOut(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    alignments: list[AlignmentRow]
    missing_source_quotes: list[str]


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
