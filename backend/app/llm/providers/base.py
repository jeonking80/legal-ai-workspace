from __future__ import annotations

from typing import ClassVar, Protocol

from app.llm.catalog import ModelSpec
from app.llm.types import LLMRequest, ProviderResponse


class LLMProvider(Protocol):
    # True 인 공급자는 ALLOW_LIVE_LLM=true 일 때만 게이트웨이가 호출한다.
    is_live: ClassVar[bool]

    async def generate(
        self, req: LLMRequest, spec: ModelSpec, timeout_seconds: float
    ) -> ProviderResponse:
        """실패는 반드시 ProviderError 로 바꿔 던진다. 자체 재시도는 금지(호출 1회 = 예약 1건)."""
        ...
