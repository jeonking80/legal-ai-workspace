from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.models import AuditLog


async def write_audit(
    conn: AsyncConnection,
    event_type: str,
    *,
    actor_role: str,
    actor_id: uuid.UUID | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """호출자의 트랜잭션 안에서 기록한다(업무 변경과 감사 로그가 함께 커밋/롤백)."""
    await conn.execute(
        insert(AuditLog).values(
            event_type=event_type,
            actor_id=actor_id,
            actor_role=actor_role,
            target_type=target_type,
            target_id=target_id,
            detail_json=detail or {},
        )
    )
