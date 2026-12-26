"""화면에서 평가 시작·중지·이어 하기. API 서버 안에서 한 번에 하나만 돌린다."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.aiconfig.config import AiConfig, load_config
from app.core.auth import CurrentUser
from app.core.errors import AppError
from app.eval.base import Actor, EvalNotFoundError, RunnerBase, load_run, scenario_of
from app.eval.dataset import DRAFT_SCENARIOS, SCENARIOS, load_dataset, load_draft_dataset
from app.eval.lock import EvalBusyError, EvalLock
from app.eval.recovery import recover
from app.llm.circuit_breaker import BudgetCircuitBreaker

logger = logging.getLogger(__name__)
Kind = Literal["answers", "drafts"]
Runners = Mapping[Kind, RunnerBase[Any]]


class EvalLiveDisabledError(AppError):
    code = "EVAL_LIVE_DISABLED"
    http_status = 409


class EvalCostChangedError(AppError):
    code = "EVAL_COST_CHANGED"
    http_status = 409


class EvalNotRunningError(AppError):
    code = "EVAL_NOT_RUNNING"
    http_status = 409


@dataclass
class _Current:
    run_id: uuid.UUID
    lock: EvalLock
    task: asyncio.Task[None]
    stopping: asyncio.Task[None] | None = None

    @property
    def ended(self) -> bool:
        return self.task.done() and (self.stopping is None or self.stopping.done())


class EvalLauncher:
    def __init__(
        self,
        engine: AsyncEngine,
        runners: Runners,
        breaker: BudgetCircuitBreaker,
        evals_dir: Path,
        *,
        live: bool,
    ) -> None:
        self._engine = engine
        self._runners = runners
        self._breaker = breaker
        self._evals_dir = evals_dir
        self.live = live
        self._current: _Current | None = None

    # ── 비용 확인 ───────────────────────────────────────────────────────────

    async def estimate(self, name: str, config_id: uuid.UUID) -> dict[str, Any]:
        self._require_live()
        runner, dataset = await self._dataset(name)
        async with self._engine.connect() as conn:
            config = await load_config(conn, config_id)
        return await _estimate(runner, dataset.items, config)

    async def estimate_resume(self, run_id: uuid.UUID) -> dict[str, Any]:
        self._require_live()
        runner = await self._runner_of(run_id)
        return await _estimate(runner, await runner.remaining(run_id), await self._config(run_id))

    # ── 실행 ────────────────────────────────────────────────────────────────

    async def start(
        self, user: CurrentUser, name: str, config_id: uuid.UUID, confirmed_usd: Decimal
    ) -> uuid.UUID:
        self._require_live()
        runner, dataset = await self._dataset(name)

        async def create(lock: EvalLock) -> uuid.UUID:
            async with self._engine.connect() as conn:
                config = await load_config(conn, config_id)
            _confirm(await _estimate(runner, dataset.items, config), confirmed_usd)
            return await runner.create_run(
                lock, name, dataset, config=config, actor=Actor(user.role, user.id)
            )

        return await self._launch(runner, create)

    async def resume(self, user: CurrentUser, run_id: uuid.UUID, confirmed_usd: Decimal) -> None:
        self._require_live()
        runner = await self._runner_of(run_id)

        async def begin(lock: EvalLock) -> uuid.UUID:
            _confirm(await self.estimate_resume(run_id), confirmed_usd)
            await runner.begin_resume(lock, run_id, actor=Actor(user.role, user.id))
            return run_id

        await self._launch(runner, begin)

    async def stop(self, run_id: uuid.UUID) -> None:
        """부르고 있던 호출은 정산한 뒤 멈춘다. 끝낸 문항은 남아 이어 할 수 있다."""
        current = self._current
        if current is None or current.run_id != run_id or current.ended:
            raise EvalNotRunningError("이 서버에서 실행 중인 평가가 아닙니다")
        await self._cancel()

    async def recover(self) -> None:
        """서버가 켜질 때 부른다. 다른 곳에서 평가가 돌고 있으면 건드리지 않는다."""
        try:
            async with EvalLock.hold(self._engine) as lock:
                if count := await recover(self._engine, self._breaker, lock):
                    logger.warning("중간에 끊긴 평가 %d건을 정리했습니다", count)
        except EvalBusyError:
            logger.info("다른 곳에서 평가가 실행 중이라 정리하지 않습니다")

    async def close(self) -> None:
        """DB 연결을 닫기 전에 부른다."""
        await self._cancel()

    async def _launch(
        self, runner: RunnerBase[Any], prepare: Callable[[EvalLock], Awaitable[uuid.UUID]]
    ) -> uuid.UUID:
        lock = await EvalLock.acquire(self._engine)
        try:
            await recover(self._engine, self._breaker, lock)
            run_id = await prepare(lock)
        except BaseException:
            await lock.release()
            raise
        task = asyncio.create_task(self._execute(runner, run_id, lock))
        self._current = _Current(run_id, lock, task)
        return run_id

    async def _execute(self, runner: RunnerBase[Any], run_id: uuid.UUID, lock: EvalLock) -> None:
        try:
            await runner.execute_run(run_id, lock)
        except Exception:
            logger.exception("평가 실행이 오류로 멈췄습니다 (run=%s)", run_id)
        finally:
            await lock.release()

    async def _cancel(self) -> None:
        """여러 곳에서 동시에 불러도 취소와 정리는 한 번만 한다."""
        current = self._current
        if current is None:
            return
        if current.stopping is None:
            current.stopping = asyncio.create_task(self._shut_down(current))
        await asyncio.shield(current.stopping)

    async def _shut_down(self, current: _Current) -> None:
        current.task.cancel()
        await asyncio.wait({current.task})
        if current.lock.released:
            return
        # 작업이 시작되기도 전에 취소됐다.
        try:
            if await current.lock.alive():
                await current.lock.release_run(current.run_id)
                await recover(self._engine, self._breaker, current.lock)
        except SQLAlchemyError:
            logger.exception("시작 전에 멈춘 평가를 정리하지 못했습니다 (run=%s)", current.run_id)
        finally:
            await current.lock.release()

    # ── 도우미 ──────────────────────────────────────────────────────────────

    def _require_live(self) -> None:
        if not self.live:
            raise EvalLiveDisabledError("실제 AI 호출이 꺼져 있어 평가를 시작할 수 없습니다")

    async def _dataset(self, name: str) -> tuple[RunnerBase[Any], Any]:
        if name in SCENARIOS:
            return self._runners["answers"], await asyncio.to_thread(
                load_dataset, self._evals_dir, name
            )
        if name in DRAFT_SCENARIOS:
            return self._runners["drafts"], await asyncio.to_thread(
                load_draft_dataset, self._evals_dir, name
            )
        raise EvalNotFoundError("없는 평가셋입니다")

    async def _runner_of(self, run_id: uuid.UUID) -> RunnerBase[Any]:
        return self._runners[
            "drafts" if await scenario_of(self._engine, run_id) == "B" else "answers"
        ]

    async def _config(self, run_id: uuid.UUID) -> AiConfig:
        async with self._engine.connect() as conn:
            return await load_config(conn, (await load_run(conn, run_id)).config_id)


async def _estimate(
    runner: RunnerBase[Any], items: Sequence[Any], config: AiConfig
) -> dict[str, Any]:
    if not items:
        return {"items": 0, "calls": 0, "max_cost_usd": "0"}
    found = await runner.estimate(items, config)
    return {"items": len(items), "calls": found.calls, "max_cost_usd": str(found.max_cost_usd)}


def _confirm(estimate: Mapping[str, Any], confirmed_usd: Decimal) -> None:
    if Decimal(estimate["max_cost_usd"]) != confirmed_usd:
        raise EvalCostChangedError("최대 비용이 달라졌습니다. 다시 계산해 확인해 주세요")
