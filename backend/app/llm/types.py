from __future__ import annotations

import uuid
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Purpose(StrEnum):
    QA = "qa"
    DRAFT = "draft"
    EVAL_SINGLE = "eval_single"
    EVAL_REPEAT = "eval_repeat"
    EVAL_COMPARE = "eval_compare"
    CALIBRATION_DEMO = "calibration_demo"
    SMOKE = "smoke_1_3"


class TaskScope(StrEnum):
    QA_SINGLE = "qa_single"
    DRAFT_AGENT = "draft_agent"
    EVAL_RUN = "eval_run"


DEMO_PURPOSES = frozenset({Purpose.CALIBRATION_DEMO, Purpose.SMOKE})
_PURPOSE_SCOPE = {
    Purpose.QA: TaskScope.QA_SINGLE,
    Purpose.DRAFT: TaskScope.DRAFT_AGENT,
    Purpose.EVAL_SINGLE: TaskScope.EVAL_RUN,
    Purpose.EVAL_REPEAT: TaskScope.EVAL_RUN,
    Purpose.EVAL_COMPARE: TaskScope.EVAL_RUN,
}


class Message(BaseModel):
    model_config = ConfigDict(frozen=True)
    role: Literal["user", "assistant"]
    content: str


class LLMRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    purpose: Purpose
    task_scope: TaskScope
    task_id: str = Field(min_length=1)
    step_name: str = Field(min_length=1)
    tier: Literal["main", "light"]
    prompt_version: str
    system: str
    messages: tuple[Message, ...] = Field(min_length=1)
    max_output_tokens: int = Field(gt=0, le=16_000)
    response_schema: dict[str, Any] | None = None
    allow_fallback: bool = False
    user_id: uuid.UUID | None = None

    def model_post_init(self, _context: Any) -> None:
        expected = _PURPOSE_SCOPE.get(self.purpose)
        if expected is not None and expected != self.task_scope:
            raise ValueError(f"purpose={self.purpose} 는 task_scope={expected} 여야 합니다")

    @property
    def is_demo(self) -> bool:
        return self.purpose in DEMO_PURPOSES

    @property
    def is_eval(self) -> bool:
        return self.task_scope is TaskScope.EVAL_RUN

    @property
    def bypass_cache_read(self) -> bool:
        """평가와 실측은 항상 실제 응답·실제 토큰이 필요하다."""
        return self.is_eval or self.is_demo

    @property
    def fallback_allowed(self) -> bool:
        return self.allow_fallback and not self.is_eval


class ProviderResponse(BaseModel):
    text: str
    # end_turn | max_tokens | refusal | schema_enforcement_failed | 기타 공급자 원문
    stop_reason: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)


class LLMResult(BaseModel):
    text: str
    stop_reason: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal
    cache_hit: bool = False
    fallback_used: bool = False
    source: Literal["live", "cache", "mock", "replay"]

    @property
    def is_complete(self) -> bool:
        """False 면 본문을 답변으로 쓰면 안 된다(거절·잘림·스키마 실패)."""
        return self.stop_reason == "end_turn"
