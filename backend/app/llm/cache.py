from __future__ import annotations

import hashlib
import json

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db.models import LlmResponseCache
from app.llm.catalog import ModelSpec
from app.llm.types import LLMRequest, ProviderResponse


def cache_key(req: LLMRequest, spec: ModelSpec) -> str:
    payload = {
        "provider": spec.provider,
        "model": spec.model,
        "prompt_version": req.prompt_version,
        "system_hash": hashlib.sha256(req.system.encode()).hexdigest(),
        "messages": [m.model_dump() for m in req.messages],
        "params": {
            "max_output_tokens": req.max_output_tokens,
            "effort": spec.effort,
            "schema": req.response_schema,
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class ResponseCache:
    """실 API 응답 전용. mock/replay 응답은 이 클래스를 거치지 않는다."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def get(self, key: str) -> ProviderResponse | None:
        async with self._engine.connect() as conn:
            row = await conn.scalar(
                select(LlmResponseCache.response_json).where(LlmResponseCache.cache_key == key)
            )
        return ProviderResponse.model_validate(row) if row is not None else None

    async def put(self, key: str, spec: ModelSpec, resp: ProviderResponse) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(LlmResponseCache)
                .values(
                    cache_key=key,
                    provider=spec.provider,
                    model=spec.model,
                    response_json=resp.model_dump(),
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                )
                .on_conflict_do_nothing()
            )
