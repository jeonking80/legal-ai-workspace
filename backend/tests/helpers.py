from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any, ClassVar

from sqlalchemy import func, text, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.db.models import BudgetPolicy
from app.llm.cache import ResponseCache
from app.llm.catalog import ModelCatalog, ModelSpec
from app.llm.circuit_breaker import BudgetCircuitBreaker
from app.llm.gateway import LLMGateway
from app.llm.types import LLMRequest, Message, ProviderResponse, Purpose, TaskScope

OK = ProviderResponse(text="답변", stop_reason="end_turn", input_tokens=100, output_tokens=50)


class StubProvider:
    """네트워크를 쓰지 않는 공급자(is_live=False). 응답·예외·대기 동작을 순서대로 재생한다."""

    is_live: ClassVar[bool] = False

    def __init__(self, *script: ProviderResponse | Exception | Callable[[], Awaitable[Any]]):
        self.script = list(script)
        self.calls = 0

    async def generate(
        self, req: LLMRequest, spec: ModelSpec, timeout_seconds: float
    ) -> ProviderResponse:
        self.calls += 1
        step = self.script.pop(0) if self.script else OK
        if isinstance(step, Exception):
            raise step
        if isinstance(step, ProviderResponse):
            return step
        await step()
        return OK


CATALOG = ModelCatalog.model_validate(
    {
        "version": "test",
        "models": {
            "c": {
                "provider": "claude",
                "model": "claude-test",
                "input_usd_per_mtok": "4",
                "output_usd_per_mtok": "20",
                "verified": True,
            },
            "g": {
                "provider": "gemini",
                "model": "gemini-test",
                "input_usd_per_mtok": "1",
                "output_usd_per_mtok": "2",
                "verified": True,
            },
        },
        "tiers": {
            "main": {"primary": "c", "fallback": "g"},
            "light": {"primary": "c", "fallback": "g"},
        },
    }
)
CLAUDE, GEMINI = CATALOG.models["c"], CATALOG.models["g"]


def request(**overrides: Any) -> LLMRequest:
    return LLMRequest(
        **{
            "purpose": Purpose.QA,
            "task_scope": TaskScope.QA_SINGLE,
            "task_id": "task-1",
            "step_name": "ANSWER",
            "tier": "main",
            "prompt_version": "v1",
            "system": "s",
            "messages": (Message(role="user", content="q"),),
            "max_output_tokens": 998,
            **overrides,
        }
    )


# 위 기본 요청의 예약량: 입력 상한(1+1 바이트 + 1000) + 출력 998
RESERVED = 2_000


def breaker(engine: AsyncEngine, **kwargs: Any) -> BudgetCircuitBreaker:
    return BudgetCircuitBreaker(engine, tz=Settings().tz, ttl_seconds=600, **kwargs)


def gateway(
    engine: AsyncEngine,
    claude: Any = None,
    gemini: Any = None,
    *,
    catalog: ModelCatalog = CATALOG,
    **settings: Any,
) -> LLMGateway:
    return LLMGateway(
        settings=Settings(llm_mode=settings.pop("llm_mode", "live"), **settings),
        catalog=catalog,
        breaker=breaker(engine),
        cache=ResponseCache(engine),
        providers={k: v for k, v in {"claude": claude, "gemini": gemini}.items() if v is not None},
    )


async def set_policies(owner: AsyncEngine, **limits: int | Decimal | dict[str, Any] | None) -> None:
    """기본은 전부 보정 완료 + 넉넉한 상한. 필요한 scope 만 덮어쓴다."""
    scopes = ("request", "qa_single", "draft_agent", "eval_run", "daily", "monthly", "demo_temp")
    async with owner.begin() as conn:
        for scope in scopes:
            value = limits.get(scope, 1_000_000)
            values = value if isinstance(value, dict) else {"max_tokens": value}
            await conn.execute(
                update(BudgetPolicy)
                .where(BudgetPolicy.scope == scope)
                .values(
                    {
                        "calibration_status": "calibrated",
                        "override_granted_at": func.now(),
                        **values,
                    }
                )
            )


async def rows(engine: AsyncEngine, sql: str) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        return [dict(r) for r in (await conn.execute(text(sql))).mappings()]


async def policy(engine: AsyncEngine, scope: str) -> dict[str, Any]:
    return (await rows(engine, f"SELECT * FROM budget_policies WHERE scope='{scope}'"))[0]


async def events(engine: AsyncEngine) -> list[str]:
    return [r["event_type"] for r in await rows(engine, "SELECT * FROM audit_logs ORDER BY id")]


async def forever() -> None:
    await asyncio.sleep(3600)
