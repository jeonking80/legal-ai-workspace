"""평가 실행의 공통 틀: 실행 기록, 한 곳에서만 실행, 중단·재개."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from typing import Any, Literal

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.audit import write_audit
from app.core.errors import AppError
from app.db.models import CitationUnitRow, Document, EvalDataset, EvalRun, TokenUsageLedger
from app.eval.dataset import DRAFT_SCENARIOS, SCENARIOS, DatasetBase, ItemBase
from app.eval.grader import Span
from app.llm.catalog import ModelSpec
from app.llm.types import Purpose

OPERATOR = "local_operator"


class EvalError(AppError):
    code = "EVAL_ERROR"
    http_status = 400


class RunnerBase[I: ItemBase](ABC):
    def __init__(
        self,
        engine: AsyncEngine,
        spec: ModelSpec,
        llm_mode: Literal["mock", "replay", "live"],
        progress: Callable[[str], None] = lambda _: None,
    ) -> None:
        self._engine = engine
        self._spec = spec
        self._mode = llm_mode
        self._progress = progress

    @abstractmethod
    async def _config(self, conn: AsyncConnection) -> dict[str, Any]:
        """같은 조건인지 비교할 수 있게 결과를 바꿀 수 있는 값을 모두 남긴다."""

    @abstractmethod
    async def _check(self, conn: AsyncConnection, items: list[I]) -> None:
        """평가셋이 색인한 자료와 맞지 않으면 시작하지 않는다."""

    @abstractmethod
    async def _loop(self, run_id: uuid.UUID, resuming: bool) -> tuple[str, dict[str, Any] | None]:
        """남은 문항을 돌리고 (상태, 중단 보고)를 돌려준다."""

    @abstractmethod
    async def _refresh(self, conn: AsyncConnection, run_id: uuid.UUID) -> None:
        """지표를 다시 계산해 저장한다."""

    async def start(
        self,
        name: str,
        dataset: DatasetBase[I],
        *,
        repeat: int = 1,
        item_ids: list[str] | None = None,
        calibration_demo: bool = False,
    ) -> uuid.UUID:
        """실행 기록을 만들고 끝까지(또는 중단될 때까지) 돌린다."""
        if repeat < 1:
            raise EvalError("반복 횟수는 1 이상이어야 합니다")
        if calibration_demo:
            purpose = Purpose.CALIBRATION_DEMO
        else:
            purpose = Purpose.EVAL_REPEAT if repeat > 1 else Purpose.EVAL_SINGLE
        items = dataset.select(item_ids) if item_ids else dataset.items
        run_id = uuid.uuid4()
        async with self._engine.begin() as conn:
            await self._check(conn, items)
            dataset_id = await _save_dataset(conn, name, dataset)
            await conn.execute(
                insert(EvalRun).values(
                    id=run_id,
                    dataset_id=dataset_id,
                    item_ids=[i.id for i in items],
                    config_json=await self._config(conn),
                    purpose=purpose.value,
                    llm_mode=self._mode,
                    provider=self._spec.provider,
                    model=self._spec.model,
                    repeat_count=repeat,
                    cache_read_bypassed=True,
                    status="running",
                )
            )
        await self._execute(run_id)
        return run_id

    async def resume(self, run_id: uuid.UUID) -> None:
        """중단된 실행을 남은 문항부터 잇는다. 설정이 바뀌었으면 결과를 섞지 않는다."""
        async with self._engine.connect() as conn:
            run = await load_run(conn, run_id)
            config = await self._config(conn)
        if run.status == "completed":
            raise EvalError("이미 끝난 실행입니다")
        if (run.config_json, run.llm_mode) != (config, self._mode):
            raise EvalError("모델·프롬프트·검색 설정 또는 자료가 바뀌어 이어서 실행할 수 없습니다")
        await self._execute(run_id, resuming=True)

    async def _execute(self, run_id: uuid.UUID, *, resuming: bool = False) -> None:
        async with self._exclusive(run_id):
            # 잠금을 기다리지 않으므로 앞 검사 뒤에 다른 실행이 끝냈을 수 있다.
            async with self._engine.connect() as conn:
                if (await load_run(conn, run_id)).status == "completed":
                    raise EvalError("이미 끝난 실행입니다")
            status, stopped = "interrupted", None
            try:
                status, stopped = await self._loop(run_id, resuming)
            finally:
                await self._finish(run_id, status, stopped)

    @asynccontextmanager
    async def _exclusive(self, run_id: uuid.UUID) -> AsyncIterator[None]:
        """같은 실행을 두 곳에서 돌려 비용이 두 번 드는 것을 막는다. 연결이 끊기면 저절로 풀린다."""
        key = func.hashtextextended(str(run_id), 0)
        async with self._engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            if not await conn.scalar(select(func.pg_try_advisory_lock(key))):
                raise EvalError("이 평가는 다른 곳에서 실행 중입니다")
            try:
                yield
            finally:
                await conn.execute(select(func.pg_advisory_unlock(key)))

    async def _finish(self, run_id: uuid.UUID, status: str, stopped: dict[str, Any] | None) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id)
                .values(status=status, stop_report=stopped, finished_at=func.now())
            )
            await self._refresh(conn, run_id)


# ── DB ───────────────────────────────────────────────────────────────────────


async def _save_dataset[I: ItemBase](
    conn: AsyncConnection, name: str, dataset: DatasetBase[I]
) -> uuid.UUID:
    sha256 = dataset.sha256
    found: uuid.UUID | None = await conn.scalar(
        select(EvalDataset.id).where(EvalDataset.name == name, EvalDataset.items_sha256 == sha256)
    )
    if found:
        return found
    dataset_id = uuid.uuid4()
    await conn.execute(
        insert(EvalDataset).values(
            id=dataset_id,
            name=name,
            scenario=(SCENARIOS | DRAFT_SCENARIOS)[name],
            version=dataset.version,
            items_sha256=sha256,
            items_json=dataset.model_dump(mode="json"),
        )
    )
    await write_audit(
        conn,
        "EVAL_DATASET_UPDATED",
        actor_role=OPERATOR,
        target_type="eval_dataset",
        target_id=str(dataset_id),
        detail={"name": name, "version": dataset.version, "sha256": sha256},
    )
    return dataset_id


async def expected_spans(conn: AsyncConnection, ids: Iterable[str]) -> dict[str, Span]:
    """공개 자료의 인용 단위 위치. 하나라도 색인에 없으면 평가할 수 없다."""
    wanted = set(ids)
    rows = await conn.execute(
        select(CitationUnitRow)
        .join(Document, Document.id == CitationUnitRow.document_id)
        .where(
            CitationUnitRow.canonical_citation_id.in_(wanted),
            Document.is_public_corpus,
            Document.superseded_at.is_(None),
        )
    )
    spans = {r.canonical_citation_id: Span(r.document_id, r.char_start, r.char_end) for r in rows}
    if missing := sorted(wanted - spans.keys()):
        raise EvalError(f"색인한 자료에 없는 정답 인용: {', '.join(missing)}")
    return spans


async def corpus_hashes(conn: AsyncConnection) -> dict[str, str]:
    rows = await conn.execute(
        select(Document.doc_key, Document.file_sha256)
        .where(Document.is_public_corpus, Document.superseded_at.is_(None))
        .order_by(Document.doc_key)
    )
    return {r.doc_key: r.file_sha256 for r in rows}


async def load_run(conn: AsyncConnection, run_id: uuid.UUID) -> Any:
    run = (await conn.execute(select(EvalRun).where(EvalRun.id == run_id))).one_or_none()
    if run is None:
        raise EvalError("평가 실행 기록을 찾을 수 없습니다")
    return run


async def dataset_json(conn: AsyncConnection, dataset_id: uuid.UUID) -> Any:
    return await conn.scalar(select(EvalDataset.items_json).where(EvalDataset.id == dataset_id))


async def scenario_of(engine: AsyncEngine, run_id: uuid.UUID) -> str:
    async with engine.connect() as conn:
        run = await load_run(conn, run_id)
        found = await conn.scalar(
            select(EvalDataset.scenario).where(EvalDataset.id == run.dataset_id)
        )
        return str(found)


async def spent(conn: AsyncConnection, task_ids: Iterable[str]) -> dict[str, Any]:
    """시간 초과 추정치까지 든 원장이 실제 소비량의 기준이다."""
    tokens, cost = (
        await conn.execute(
            select(
                func.coalesce(
                    func.sum(TokenUsageLedger.input_tokens + TokenUsageLedger.output_tokens), 0
                ),
                func.coalesce(func.sum(TokenUsageLedger.estimated_cost_usd), 0),
            ).where(TokenUsageLedger.task_id.in_(list(task_ids)))
        )
    ).one()
    return {"tokens": int(tokens), "estimated_cost_usd": str(cost)}
