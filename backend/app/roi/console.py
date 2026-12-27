"""성과: 손으로 한 시간과 도구로 한 시간의 비교."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import date, tzinfo
from statistics import median
from typing import Any, get_args

from sqlalchemy import Row, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.audit import write_audit
from app.core.auth import CurrentUser
from app.core.days import between
from app.core.errors import AppError
from app.db.models import RoiBaseline, User, WorkTask, WorkTimeLog
from app.roi.work import TaskType

TARGET = 0.35  # PRD 2장의 시간 단축 목표
RECENT = 50


class BaselineNotFoundError(AppError):
    code = "BASELINE_NOT_FOUND"
    http_status = 404


class RoiConsole:
    def __init__(self, engine: AsyncEngine, tz: tzinfo) -> None:
        self._engine = engine
        self._tz = tz

    async def summary(self, start: date | None = None, end: date | None = None) -> dict[str, Any]:
        """기간은 과업을 시작한 날로 고른다. 손으로 한 시간은 기간과 무관하게 모두 쓴다."""
        active = func.coalesce(func.sum(WorkTimeLog.active_seconds), 0).label("active_seconds")
        query = (
            select(
                WorkTask.id,
                WorkTask.task_type,
                WorkTask.started_at,
                WorkTask.completed_at,
                WorkTask.quality_passed,
                active,
            )
            .outerjoin(WorkTimeLog, WorkTimeLog.task_id == WorkTask.id)
            .where(*between(WorkTask.started_at, start, end, self._tz))
            .group_by(WorkTask.id)
            .order_by(WorkTask.started_at.desc())
        )
        async with self._engine.connect() as conn:
            tasks = (await conn.execute(query)).all()
            manual = (
                await conn.execute(
                    select(RoiBaseline.task_type, RoiBaseline.seconds).where(
                        RoiBaseline.voided_at.is_(None)
                    )
                )
            ).all()
        done = [t for t in tasks if t.completed_at]
        return {
            "target": TARGET,
            "types": [
                _compare(
                    kind,
                    [t for t in tasks if t.task_type == kind],
                    [m.seconds for m in manual if m.task_type == kind],
                )
                for kind in get_args(TaskType)
            ],
            # 누가 했는지는 싣지 않는다. 사람을 견주는 화면이 아니다.
            "recent": [
                {
                    "id": t.id,
                    "task_type": t.task_type,
                    "started_at": t.started_at,
                    "quality_passed": t.quality_passed,
                    "elapsed_seconds": _elapsed(t),
                    "active_seconds": int(t.active_seconds),
                }
                for t in done[:RECENT]
            ],
        }

    async def baselines(self) -> list[dict[str, Any]]:
        query = (
            select(
                RoiBaseline.id,
                RoiBaseline.task_type,
                RoiBaseline.seconds,
                RoiBaseline.note,
                RoiBaseline.created_at,
                RoiBaseline.voided_at,
                User.name.label("author"),
            )
            .join(User, User.id == RoiBaseline.created_by)
            .order_by(RoiBaseline.created_at.desc())
        )
        async with self._engine.connect() as conn:
            return [dict(r) for r in (await conn.execute(query)).mappings()]

    async def add_baseline(
        self, user: CurrentUser, task_type: TaskType, seconds: int, note: str
    ) -> uuid.UUID:
        baseline_id = uuid.uuid4()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(RoiBaseline).values(
                    id=baseline_id,
                    task_type=task_type,
                    seconds=seconds,
                    note=note,
                    created_by=user.id,
                )
            )
            await write_audit(
                conn,
                "ROI_BASELINE_ADDED",
                actor_role=user.role,
                actor_id=user.id,
                target_type="roi_baseline",
                target_id=str(baseline_id),
                detail={"task_type": task_type, "seconds": seconds},
            )
        return baseline_id

    async def void_baseline(self, user: CurrentUser, baseline_id: uuid.UUID) -> None:
        """잘못 적은 값은 지우지 않고 계산에서만 뺀다."""
        async with self._engine.begin() as conn:
            done = await conn.execute(
                update(RoiBaseline)
                .where(RoiBaseline.id == baseline_id, RoiBaseline.voided_at.is_(None))
                .values(voided_at=func.now())
            )
            if done.rowcount != 1:
                raise BaselineNotFoundError("없거나 이미 뺀 기록입니다")
            await write_audit(
                conn,
                "ROI_BASELINE_VOIDED",
                actor_role=user.role,
                actor_id=user.id,
                target_type="roi_baseline",
                target_id=str(baseline_id),
            )


def _elapsed(task: Row[Any]) -> int:
    return int((task.completed_at - task.started_at).total_seconds())


def _compare(kind: str, tasks: Sequence[Row[Any]], manual: Sequence[int]) -> dict[str, Any]:
    """품질 기준을 통과한 과업만 비교에 넣고, 빠진 건수도 함께 알린다."""
    passed = [t for t in tasks if t.quality_passed]
    elapsed = _median([_elapsed(t) for t in passed])
    # 화면이 시간을 보내지 못한 과업을 0초로 세면 단축률이 부풀려진다.
    timed = [int(t.active_seconds) for t in passed if t.active_seconds]
    active = _median(timed)
    by_hand = _median(manual)
    return {
        "task_type": kind,
        "passed": len(passed),
        "failed": sum(t.quality_passed is False for t in tasks),
        "unfinished": sum(t.completed_at is None for t in tasks),
        "elapsed_median": elapsed,
        "active_median": active,
        "active_count": len(timed),
        "manual_count": len(manual),
        "manual_median": by_hand,
        "elapsed_saving": _saving(by_hand, elapsed),
        "active_saving": _saving(by_hand, active),
    }


def _median(values: Sequence[int]) -> float | None:
    return float(median(values)) if values else None


def _saving(manual: float | None, tool: float | None) -> float | None:
    return None if manual is None or tool is None else round(1 - tool / manual, 4)
