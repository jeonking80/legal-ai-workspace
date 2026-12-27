"""과업마다 걸린 시간. 시작과 완료는 서버가 남기고, 화면은 실제로 일한 시간만 더해 보낸다.

시각은 모두 DB 시계로 적는다. 앱과 DB 의 시계가 달라도 앞뒤가 바뀌지 않는다.
"""

from __future__ import annotations

import uuid
from typing import Literal

from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.drafts import can_view, load_draft
from app.core.auth import CurrentUser
from app.core.errors import AppError
from app.db.models import QaMessage, QaSession, WorkTask, WorkTimeLog

TaskType = Literal["qa", "draft_notice", "draft_opinion"]


class WorkTaskNotFoundError(AppError):
    code = "WORK_TASK_NOT_FOUND"
    http_status = 404


class WorkTaskStateError(AppError):
    code = "INVALID_WORK_TASK_STATE"
    http_status = 409


class InvalidWorkTimeError(AppError):
    code = "INVALID_WORK_TIME"
    http_status = 422


class WorkTimes:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def start_qa(self, user: CurrentUser) -> uuid.UUID:
        task_id = uuid.uuid4()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(WorkTask).values(
                    id=task_id, task_type="qa", user_id=user.id, started_at=func.now()
                )
            )
        return task_id

    async def finish_qa(self, user: CurrentUser, task_id: uuid.UUID, answered: bool) -> None:
        """질문한 사람이 필요한 답을 원문에서 확인했는지 알리며 끝낸다."""
        async with self._engine.begin() as conn:
            task = (
                await conn.execute(
                    select(WorkTask.user_id, WorkTask.started_at, WorkTask.completed_at)
                    .where(WorkTask.id == task_id, WorkTask.task_type == "qa")
                    .with_for_update()
                )
            ).first()
            if task is None or task.user_id != user.id:
                raise WorkTaskNotFoundError("없는 과업입니다")
            if task.completed_at:
                raise WorkTaskStateError("이미 끝낸 과업입니다")
            asked = await conn.scalar(
                select(func.count())
                .select_from(QaMessage)
                .join(QaSession, QaSession.id == QaMessage.session_id)
                .where(QaSession.user_id == user.id, QaMessage.created_at >= task.started_at)
            )
            if not asked:
                raise WorkTaskStateError("질문한 뒤에 끝낼 수 있습니다")
            await conn.execute(
                update(WorkTask)
                .where(WorkTask.id == task_id)
                .values(completed_at=func.now(), quality_passed=answered)
            )

    async def add_time(self, user: CurrentUser, task_id: uuid.UUID, seconds: int) -> None:
        async with self._engine.begin() as conn:
            task = (
                await conn.execute(
                    select(
                        WorkTask.task_type,
                        WorkTask.user_id,
                        WorkTask.completed_at,
                        func.extract("epoch", func.now() - WorkTask.started_at).label("elapsed"),
                    )
                    .where(WorkTask.id == task_id)
                    # 끝내는 중이면 기다렸다가 끝난 과업으로 본다.
                    .with_for_update(read=True)
                )
            ).first()
            if task is None:
                raise WorkTaskNotFoundError("없는 과업입니다")
            allowed = task.user_id == user.id
            if not allowed and task.task_type != "qa":
                # 초안은 검토자가 쓴 시간도 센다. 볼 수 있는 사람만 보낼 수 있다.
                allowed = can_view(user, await load_draft(conn, task_id))
            if not allowed:
                raise WorkTaskNotFoundError("없는 과업입니다")
            if task.completed_at:
                raise WorkTaskStateError("이미 끝낸 과업입니다")
            elapsed = int(task.elapsed)
            log = pg_insert(WorkTimeLog).values(
                task_id=task_id, user_id=user.id, active_seconds=seconds
            )
            total = WorkTimeLog.active_seconds + log.excluded.active_seconds
            saved = seconds <= elapsed and await conn.scalar(
                log.on_conflict_do_update(
                    index_elements=["task_id", "user_id"],
                    set_={"active_seconds": total},
                    where=total <= elapsed,
                ).returning(WorkTimeLog.active_seconds)
            )
            if not saved:
                raise InvalidWorkTimeError("작업 시간이 과업을 시작한 뒤 흐른 시간보다 깁니다")
