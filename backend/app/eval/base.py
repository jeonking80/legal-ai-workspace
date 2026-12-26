"""평가 실행의 공통 틀: 실행 기록, 한 곳에서만 실행, 중단·재개."""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import and_, func, insert, not_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.aiconfig.config import AiConfig, load_config
from app.core.aio import uninterrupted
from app.core.audit import write_audit
from app.core.errors import AppError
from app.db.models import (
    CitationUnitRow,
    Document,
    EvalDataset,
    EvalDatasetReview,
    EvalRun,
    EvalRunItem,
    TokenUsageLedger,
)
from app.eval.dataset import DRAFT_SCENARIOS, SCENARIOS, DatasetBase, ItemBase
from app.eval.grader import Span
from app.eval.lock import EvalLock
from app.llm.catalog import ModelSpec
from app.llm.errors import ProviderError
from app.llm.types import Purpose

OPERATOR = "local_operator"
HUMAN_TAGS = {
    "hallucination": "환각",
    "omission": "누락",
    "over_abstention": "과잉 보류",
    "wrong_citation": "잘못된 인용",
    "other": "기타",
}


@dataclass(frozen=True)
class Actor:
    role: str = OPERATOR
    id: uuid.UUID | None = None


LOCAL = Actor()


class EvalError(AppError):
    code = "EVAL_ERROR"
    http_status = 400


class EvalNotFoundError(EvalError):
    code = "EVAL_NOT_FOUND"
    http_status = 404


class EvalRunningError(EvalError):
    code = "EVAL_RUNNING"
    http_status = 409


class RunnerBase[I: ItemBase](ABC):
    """create_run(또는 begin_resume) 으로 기록을 만들고 execute_run 으로 돌린다.

    둘 다 같은 잠금을 쥔 채 불러야 한다. 화면은 앞쪽만 기다리고 명령줄은 둘을 이어 부른다.
    """

    dataset_type: type[DatasetBase[I]]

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
    async def conditions(self, conn: AsyncConnection, config: AiConfig) -> dict[str, Any]:
        """같은 조건인지 비교할 수 있게 결과를 바꿀 수 있는 값을 모두 남긴다."""

    @abstractmethod
    async def _check(self, conn: AsyncConnection, items: list[I]) -> None:
        """평가셋이 색인한 자료와 맞지 않으면 시작하지 않는다."""

    @abstractmethod
    async def _loop(self, run_id: uuid.UUID, lock: EvalLock) -> tuple[str, dict[str, Any] | None]:
        """남은 문항을 돌리고 (상태, 중단 보고)를 돌려준다. 문항마다 먼저 잠금을 확인한다."""

    @abstractmethod
    async def _refresh(self, conn: AsyncConnection, run_id: uuid.UUID) -> None:
        """지표를 다시 계산해 저장한다."""

    @abstractmethod
    async def estimate(self, items: Sequence[I], config: AiConfig) -> Any:
        """LLM 을 부르지 않고 호출 수와 최대 비용을 셈한다."""

    async def create_run(
        self,
        lock: EvalLock,
        name: str,
        dataset: DatasetBase[I],
        *,
        config: AiConfig,
        repeat: int = 1,
        item_ids: list[str] | None = None,
        calibration_demo: bool = False,
        actor: Actor = LOCAL,
    ) -> uuid.UUID:
        if repeat < 1:
            raise EvalError("반복 횟수는 1 이상이어야 합니다")
        if calibration_demo:
            purpose = Purpose.CALIBRATION_DEMO
        else:
            purpose = Purpose.EVAL_REPEAT if repeat > 1 else Purpose.EVAL_SINGLE
        items = dataset.select(item_ids) if item_ids else dataset.items
        run_id = uuid.uuid4()
        await lock.take_run(run_id)
        async with self._engine.begin() as conn:
            await self._check(conn, items)
            dataset_id = await _save_dataset(conn, name, dataset, actor)
            await conn.execute(
                insert(EvalRun).values(
                    id=run_id,
                    dataset_id=dataset_id,
                    item_ids=[i.id for i in items],
                    config_json=await self.conditions(conn, config),
                    config_id=config.id,
                    triggered_by=actor.id,
                    purpose=purpose.value,
                    llm_mode=self._mode,
                    provider=self._spec.provider,
                    model=self._spec.model,
                    repeat_count=repeat,
                    cache_read_bypassed=True,
                    status="running",
                )
            )
            await _audit_run(
                conn, "EVAL_RUN_STARTED", run_id, actor, dataset=name, config=config.version_tag
            )
        return run_id

    async def begin_resume(
        self, lock: EvalLock, run_id: uuid.UUID, *, actor: Actor = LOCAL
    ) -> None:
        """중단된 실행을 남은 문항부터 잇는다. 조건이 바뀌었으면 결과를 섞지 않는다."""
        await lock.take_run(run_id)
        async with self._engine.begin() as conn:
            run = await load_run(conn, run_id)
            if run.status == "completed":
                raise EvalError("이미 끝난 실행입니다")
            # 지금 운영 중인 버전이 아니라 이 실행을 시작할 때의 버전을 쓴다.
            config = await self.conditions(conn, await load_config(conn, run.config_id))
            if (run.config_json, run.llm_mode) != (config, self._mode):
                raise EvalError(
                    "모델·프롬프트·검색 설정 또는 자료가 바뀌어 이어서 실행할 수 없습니다"
                )
            await conn.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id)
                .values(status="running", stop_report=None, finished_at=None)
            )
            await _audit_run(conn, "EVAL_RUN_RESUMED", run_id, actor)

    async def execute_run(self, run_id: uuid.UUID, lock: EvalLock) -> None:
        """끝까지(또는 중단될 때까지) 돌린다."""
        status, stopped = "interrupted", None
        try:
            status, stopped = await self._loop(run_id, lock)
        finally:
            await uninterrupted(self._finish(run_id, lock, status, stopped))

    async def remaining(self, run_id: uuid.UUID) -> list[I]:
        """이어 할 때 돌릴 문항. 반복 실행이면 남은 회차마다 한 번씩 들어 있다."""
        async with self._engine.connect() as conn:
            run = await load_run(conn, run_id)
            items = await self._items(conn, run)
            done = await done_items(conn, run_id)
        return [i for n in range(run.repeat_count) for i in items if (i.id, n) not in done]

    async def _items(self, conn: AsyncConnection, run: Any) -> list[I]:
        dataset = self.dataset_type.model_validate(await dataset_json(conn, run.dataset_id))
        return dataset.select(run.item_ids)

    async def _finish(
        self, run_id: uuid.UUID, lock: EvalLock, status: str, stopped: dict[str, Any] | None
    ) -> None:
        # 잠금을 잃었으면 다른 곳에서 이미 이어 하고 있을 수 있으므로 건드리지 않는다.
        if not await lock.alive():
            return
        async with self._engine.begin() as conn:
            await conn.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id)
                .values(status=status, stop_report=stopped, finished_at=func.now())
            )
            await self._refresh(conn, run_id)


# ── DB ───────────────────────────────────────────────────────────────────────


async def _save_dataset[I: ItemBase](
    conn: AsyncConnection, name: str, dataset: DatasetBase[I], actor: Actor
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
        actor_role=actor.role,
        actor_id=actor.id,
        target_type="eval_dataset",
        target_id=str(dataset_id),
        detail={"name": name, "version": dataset.version, "sha256": sha256},
    )
    return dataset_id


async def _audit_run(
    conn: AsyncConnection, event: str, run_id: uuid.UUID, actor: Actor, **detail: Any
) -> None:
    await write_audit(
        conn,
        event,
        actor_role=actor.role,
        actor_id=actor.id,
        target_type="eval_run",
        target_id=str(run_id),
        detail=detail,
    )


async def done_items(conn: AsyncConnection, run_id: uuid.UUID) -> set[tuple[str, int]]:
    """다시 돌리지 않을 (문항, 회차). 장애로 답을 받지 못한 문항은 빼서 다시 묻게 한다."""
    unanswered = and_(
        EvalRunItem.error_tags == [ProviderError.code], EvalRunItem.human_verdict.is_(None)
    )
    rows = await conn.execute(
        select(EvalRunItem.item_id, EvalRunItem.repeat_idx).where(
            EvalRunItem.eval_run_id == run_id, not_(unanswered)
        )
    )
    return {(r.item_id, r.repeat_idx) for r in rows}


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
        raise EvalNotFoundError("평가 실행 기록을 찾을 수 없습니다")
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
    """원장이 소비량의 기준이다. 답을 받지 못해 최대치로 적은 호출은 따로도 보여 준다."""
    tokens = TokenUsageLedger.input_tokens + TokenUsageLedger.output_tokens
    cost = TokenUsageLedger.estimated_cost_usd
    guessed = TokenUsageLedger.record_status != "actual"
    row = (
        await conn.execute(
            select(
                func.coalesce(func.sum(tokens), 0),
                func.coalesce(func.sum(cost), 0),
                func.count().filter(guessed),
                func.coalesce(func.sum(cost).filter(guessed), 0),
            ).where(TokenUsageLedger.task_id.in_(list(task_ids)))
        )
    ).one()
    return {
        "tokens": int(row[0]),
        "estimated_cost_usd": str(row[1]),
        "unconfirmed": {"calls": row[2], "cost_usd": str(row[3])},
    }


# ── 사람 판정과 정답지 검수 ──────────────────────────────────────────────────


async def record_judgment(
    engine: AsyncEngine,
    run_id: uuid.UUID,
    item_id: str,
    repeat: int,
    *,
    change: Callable[[Any], dict[str, Any]],
    refresh: Callable[[AsyncConnection, uuid.UUID], Awaitable[None]],
    tags: Sequence[str] | None,
    reason: str,
    actor: Actor,
) -> None:
    """판정·점수·오류 분류를 남기고 지표를 다시 계산한다. tags=None 이면 분류는 그대로 둔다."""
    if unknown := set(tags or ()) - HUMAN_TAGS.keys():
        raise EvalError(f"없는 오류 분류: {', '.join(sorted(unknown))}")
    async with engine.begin() as conn:
        # 두 사람이 동시에 판정하면 서로의 변경이 빠진 지표가 남으므로 실행 단위로 줄을 세운다.
        locked = select(EvalRun.status).where(EvalRun.id == run_id).with_for_update()
        status = await conn.scalar(locked)
        if status is None:
            raise EvalNotFoundError("평가 실행 기록을 찾을 수 없습니다")
        if status == "running":
            raise EvalRunningError("실행 중인 평가입니다. 끝난 뒤 판정해 주세요")
        row = (
            await conn.execute(
                select(EvalRunItem)
                .where(
                    EvalRunItem.eval_run_id == run_id,
                    EvalRunItem.item_id == item_id,
                    EvalRunItem.repeat_idx == repeat - 1,
                )
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            raise EvalNotFoundError("해당 문항의 결과가 없습니다")
        values = change(row)
        if tags is not None:
            values["human_tags"] = [t for t in HUMAN_TAGS if t in tags]
        if not values:
            raise EvalError("바꿀 내용이 없습니다")
        await conn.execute(update(EvalRunItem).where(EvalRunItem.id == row.id).values(values))
        await write_audit(
            conn,
            "EVAL_HUMAN_VERDICT_RECORDED",
            actor_role=actor.role,
            actor_id=actor.id,
            target_type="eval_run_item",
            target_id=str(row.id),
            detail={
                "item_id": item_id,
                "repeat": repeat,
                "auto": row.auto_verdict,
                "before": {k: getattr(row, k) for k in values},
                "after": values,
                "reason": reason,
            },
        )
        await refresh(conn, run_id)


async def latest_reviews(conn: AsyncConnection, hashes: Iterable[str]) -> dict[str, Any]:
    """문항 해시별 마지막 검수."""
    rows = await conn.execute(
        select(EvalDatasetReview)
        .distinct(EvalDatasetReview.item_sha256)
        .where(EvalDatasetReview.item_sha256.in_(list(hashes)))
        .order_by(EvalDatasetReview.item_sha256, EvalDatasetReview.id.desc())
    )
    return {r.item_sha256: r for r in rows}


async def is_reviewed(conn: AsyncConnection, dataset: DatasetBase[Any]) -> bool:
    """모든 문항의 정답을 사람이 맞다고 확인했는가."""
    hashes = {i.sha256 for i in dataset.items}
    reviews = await latest_reviews(conn, hashes)
    return len(reviews) == len(hashes) and all(r.correct for r in reviews.values())
