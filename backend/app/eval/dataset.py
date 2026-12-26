"""평가셋 형식. 파일(evals/*.json)이 원본이고 실행할 때 그 내용을 DB 에 함께 남긴다."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.agents.entity_binding import FACTS, BindingSource, bind
from app.citations.verifier import Polarity
from app.ingestion.documents import UploadType


def _sha256(model: BaseModel) -> str:
    body = json.dumps(model.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


class ItemBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str

    @property
    def sha256(self) -> str:
        return _sha256(self)


class _Item(ItemBase):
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


class DatasetBase[I: ItemBase](BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    description: str
    version: str
    # 쓰지 않는다(검수 결과는 eval_dataset_reviews 에 있다). 지우면 앞선 실행과 해시가 달라진다.
    human_reviewed: bool = False
    items: list[I] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> Self:
        if len({i.id for i in self.items}) != len(self.items):
            raise ValueError("문항 ID 가 겹칩니다")
        return self

    @property
    def sha256(self) -> str:
        return _sha256(self)

    def select(self, ids: list[str]) -> list[I]:
        by_id = {i.id: i for i in self.items}
        if missing := [i for i in ids if i not in by_id]:
            raise ValueError(f"평가셋에 없는 문항: {', '.join(missing)}")
        return [by_id[i] for i in dict.fromkeys(ids)]


class Dataset(DatasetBase[Item]):
    """시나리오 A: 정답이 하나인 질의응답."""


# ── 시나리오 B: 서면 초안 ────────────────────────────────────────────────────


class DraftDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    doc_type: UploadType
    title: str
    text: str = Field(min_length=1)


class DraftIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    title: str
    # 그중 하나를 인용하면 되는 대체 근거. 첨부 문서는 `doc1:제5조` 처럼 적는다.
    citations: list[str] = Field(min_length=1)


class DraftItem(ItemBase):
    """이미 가린 글과 당사자 매칭까지 정해 둔 사건. 첨부 문서의 이름은 순서대로 doc1, doc2…"""

    category: str
    doc_type: Literal["notice", "review_opinion"]
    situation: str
    facts: str = Field(min_length=10)
    documents: list[DraftDocument] = Field(max_length=5)
    aliases: dict[str, dict[str, str]]
    issues: list[DraftIssue] = Field(min_length=1)
    # 사람이 채점할 때 보는 자료
    pitfalls: list[str]
    reference: str

    @property
    def sources(self) -> list[BindingSource]:
        return [
            BindingSource(FACTS, "사실관계", self.facts),
            *(
                BindingSource(f"doc{n}", f"문서{n}", d.text)
                for n, d in enumerate(self.documents, 1)
            ),
        ]

    @property
    def token_conflict(self) -> bool:
        """같은 가명이 출처마다 다른 대상을 가리키는가."""
        seen: dict[str, str] = {}
        return any(
            seen.setdefault(token, alias) != alias
            for tokens in self.aliases.values()
            for token, alias in tokens.items()
        )

    @model_validator(mode="after")
    def _binding_holds(self) -> Self:
        bind(self.sources, self.aliases)
        return self


class DraftDataset(DatasetBase[DraftItem]):
    """시나리오 B: 루브릭으로 채점하는 서면 초안."""


DRAFT_SCENARIOS = {"scenario_b_drafts": "B"}
SCENARIOS = {"dev_tuning_10": "DEV_TUNING", "scenario_a_50": "A"}


def load_dataset(directory: Path, name: str) -> Dataset:
    return Dataset.model_validate_json((directory / f"{name}.json").read_text(encoding="utf-8"))


def load_draft_dataset(directory: Path, name: str) -> DraftDataset:
    return DraftDataset.model_validate_json(
        (directory / f"{name}.json").read_text(encoding="utf-8")
    )
