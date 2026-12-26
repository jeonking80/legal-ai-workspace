"""평가 잠금. 웹과 명령줄을 합쳐 한 번에 하나만 돌리고, 같은 실행을 두 곳에서 잇지 못하게 한다."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import AsyncIterator

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.aio import uninterrupted
from app.core.errors import AppError

_GLOBAL = "eval:global"


class EvalBusyError(AppError):
    code = "EVAL_BUSY"
    http_status = 409


class EvalLockLostError(AppError):
    code = "EVAL_LOCK_LOST"
    http_status = 503


class EvalLock:
    """전역 잠금과 실행별 잠금을 한 연결이 쥔다. 연결이 끊기면 DB 가 둘 다 푼다."""

    def __init__(self, conn: AsyncConnection, pid: int) -> None:
        self._conn = conn
        self._pid = pid
        self.released = False

    @classmethod
    async def acquire(cls, engine: AsyncEngine) -> EvalLock:
        conn = await engine.connect()
        try:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            pid = await conn.scalar(select(func.pg_backend_pid()))
            lock = cls(conn, pid or 0)
            if not await lock._try(_GLOBAL):
                raise EvalBusyError("다른 평가가 실행 중입니다. 끝난 뒤 다시 시작해 주세요")
        except BaseException:
            await conn.invalidate()
            await conn.close()
            raise
        return lock

    @classmethod
    @contextlib.asynccontextmanager
    async def hold(cls, engine: AsyncEngine) -> AsyncIterator[EvalLock]:
        lock = await cls.acquire(engine)
        try:
            yield lock
        finally:
            await lock.release()

    async def _try(self, key: str) -> bool:
        locked = func.pg_try_advisory_lock(func.hashtextextended(key, 0))
        return bool(await self._conn.scalar(select(locked)))

    async def try_run(self, run_id: uuid.UUID) -> bool:
        return await self._try(str(run_id))

    async def take_run(self, run_id: uuid.UUID) -> None:
        if not await self.try_run(run_id):
            raise EvalBusyError("이 평가는 다른 곳에서 실행 중입니다")

    async def release_run(self, run_id: uuid.UUID) -> None:
        key = func.hashtextextended(str(run_id), 0)
        await self._conn.execute(select(func.pg_advisory_unlock(key)))

    async def alive(self) -> bool:
        """같은 연결이 그대로 살아 있는가. 다시 이은 연결에는 잠금이 없다."""
        try:
            return await self._conn.scalar(select(func.pg_backend_pid())) == self._pid
        except SQLAlchemyError:
            return False

    async def check(self) -> None:
        if not await self.alive():
            raise EvalLockLostError(
                "잠금 연결이 끊겨 평가를 멈췄습니다. 끝낸 문항은 남아 있으니 이어서 실행해 주세요"
            )

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        await uninterrupted(self._release())

    async def _release(self) -> None:
        try:
            await self._conn.execute(select(func.pg_advisory_unlock_all()))
        except SQLAlchemyError:
            await self._conn.invalidate()
        finally:
            await self._conn.close()
