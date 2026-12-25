from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from app.llm.types import LLMRequest

_MTOK = Decimal(1_000_000)
# 메시지 구분·시스템 부가분(구조화 출력 안내 등)에 대한 고정 여유.
_OVERHEAD_TOKENS = 1_000


class ModelSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    provider: Literal["claude", "gemini"]
    model: str
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    verified: bool = False

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        return (
            self.input_usd_per_mtok * input_tokens + self.output_usd_per_mtok * output_tokens
        ) / _MTOK


class Tier(BaseModel):
    model_config = ConfigDict(extra="forbid")
    primary: str
    fallback: str | None = None


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    models: dict[str, ModelSpec]
    tiers: dict[Literal["main", "light"], Tier]

    @model_validator(mode="after")
    def _references_exist(self) -> Self:
        for tier in self.tiers.values():
            for key in (tier.primary, tier.fallback):
                if key is not None and key not in self.models:
                    raise ValueError(f"정의되지 않은 모델 키: {key}")
        return self

    @classmethod
    def load(cls, path: Path) -> ModelCatalog:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))

    def route(self, tier: Literal["main", "light"]) -> tuple[ModelSpec, ModelSpec | None]:
        entry = self.tiers[tier]
        fallback = self.models[entry.fallback] if entry.fallback else None
        return self.models[entry.primary], fallback


def upper_bound_input_tokens(req: LLMRequest) -> int:
    """입력 토큰의 보수적 상한.

    바이트 단위 BPE 토크나이저는 토큰당 최소 1바이트를 소비하므로 UTF-8 바이트 수가 상한이다.
    한국어에서는 실제보다 크게 잡히지만, 과소 추정으로 상한을 우회하는 것보다 안전하고
    정산 시 실제 값으로 되돌아간다.
    """
    texts = [req.system, *(m.content for m in req.messages)]
    if req.response_schema is not None:
        texts.append(json.dumps(req.response_schema, ensure_ascii=False))
    return sum(len(t.encode("utf-8")) for t in texts) + _OVERHEAD_TOKENS
