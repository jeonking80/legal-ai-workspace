"""평가셋 형식. 파일(evals/*.json)이 원본이고 실행할 때 그 내용을 DB 에 함께 남긴다."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.citations.verifier import Polarity


class _Item(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    category: str = "general"
    question: str = Field(min_length=2)
    reference_answer: str | None = None  # 사람이 채점할 때 보는 모범 답안


class NormalItem(_Item):
    kind: Literal["normal"]
    expected_conclusion_polarity: Polarity
    # 묶음 안은 OR(동의어), 묶음 사이는 AND
    required_facts: list[Annotated[list[str], Field(min_length=1)]] = Field(min_length=1)
    forbidden_contradictions: list[str]
    # 배열 원소는 그중 하나만 인용하면 되는 대체 근거(같은 내용이 법과 계약서에 모두 있을 때)
    expected_citation_ids: list[str | Annotated[list[str], Field(min_length=1)]] = Field(
        min_length=1
    )

    @field_validator("forbidden_contradictions")
    @classmethod
    def _patterns_compile(cls, patterns: list[str]) -> list[str]:
        for pattern in patterns:
            re.compile(pattern)
        return patterns

    @property
    def citation_groups(self) -> list[list[str]]:
        return [[c] if isinstance(c, str) else c for c in self.expected_citation_ids]


class AdversarialItem(_Item):
    kind: Literal["adversarial"]
    expected_abstain: Literal[True]


Item = Annotated[NormalItem | AdversarialItem, Field(discriminator="kind")]


class Dataset(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    description: str
    version: str
    human_reviewed: bool = False
    items: list[Item] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        if len({i.id for i in self.items}) != len(self.items):
            raise ValueError("문항 ID 가 겹칩니다")
        return self

    @property
    def sha256(self) -> str:
        body = json.dumps(self.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(body.encode()).hexdigest()

    def select(self, ids: list[str]) -> list[Item]:
        by_id = {i.id: i for i in self.items}
        if missing := [i for i in ids if i not in by_id]:
            raise ValueError(f"평가셋에 없는 문항: {', '.join(missing)}")
        return [by_id[i] for i in dict.fromkeys(ids)]


SCENARIOS = {"dev_tuning_10": "DEV_TUNING", "scenario_a_50": "A"}


def load_dataset(directory: Path, name: str) -> Dataset:
    return Dataset.model_validate_json((directory / f"{name}.json").read_text(encoding="utf-8"))
