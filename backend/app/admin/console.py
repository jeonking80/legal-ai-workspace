"""관리 화면: 감사 기록 조회, 자료 버전, 역할 변경."""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.audit import write_audit
from app.core.auth import CurrentUser, ForbiddenError, lock_role
from app.core.errors import AppError
from app.db.models import AuditLog, Document, User, UserSession

PAGE = 50


class UserNotFoundError(AppError):
    code = "USER_NOT_FOUND"
    http_status = 404


class RoleChangeError(AppError):
    code = "ROLE_CHANGE_REFUSED"
    http_status = 409


class AdminConsole:
    def __init__(self, engine: AsyncEngine, tz: ZoneInfo) -> None:
        self._engine = engine
        self._tz = tz

    # ── 감사 기록 ────────────────────────────────────────────────────────────

    async def audit_logs(
        self,
        *,
        start: date | None = None,
        end: date | None = None,
        event_type: str | None = None,
        actor_id: uuid.UUID | None = None,
        before: int | None = None,
    ) -> dict[str, Any]:
        """최근 것부터 한 쪽씩. before 는 앞 쪽의 마지막 번호다(그사이 쌓인 기록에 밀리지 않게)."""
        query = select(AuditLog, User.name.label("actor")).outerjoin(
            User, User.id == AuditLog.actor_id
        )
        # 달력의 양 끝은 하루를 더하거나 시각대를 옮기면 범위를 벗어난다. 조건이 없는 것과 같다.
        if start and start > date.min:
            query = query.where(AuditLog.created_at >= self._midnight(start))
        if end and end < date.max:
            query = query.where(AuditLog.created_at < self._midnight(end + timedelta(days=1)))
        if event_type:
            query = query.where(AuditLog.event_type == event_type)
        if actor_id:
            query = query.where(AuditLog.actor_id == actor_id)
        if before:
            query = query.where(AuditLog.id < before)
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query.order_by(AuditLog.id.desc()).limit(PAGE + 1))).all()
        items = [
            {
                "id": r.id,
                "event_type": r.event_type,
                "actor": r.actor,
                "actor_role": r.actor_role,
                "target_type": r.target_type,
                "target_id": r.target_id,
                "detail": r.detail_json,
                "created_at": r.created_at,
            }
            for r in rows[:PAGE]
        ]
        return {"items": items, "next": items[-1]["id"] if len(rows) > PAGE else None}

    def _midnight(self, day: date) -> datetime:
        return datetime.combine(day, time.min, self._tz)

    # ── 자료 버전 ────────────────────────────────────────────────────────────

    async def documents(self) -> list[dict[str, Any]]:
        """공개 자료의 모든 버전. 사용자가 올린 문서는 버전이 없어 넣지 않는다."""
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(
                    Document.id,
                    Document.doc_key,
                    Document.doc_type,
                    Document.title,
                    Document.version,
                    Document.source,
                    Document.effective_date,
                    Document.superseded_at,
                    Document.created_at,
                )
                .where(Document.is_public_corpus)
                .order_by(Document.title, Document.doc_key, Document.created_at.desc())
            )
            return [dict(r) for r in rows.mappings()]

    # ── 역할 ─────────────────────────────────────────────────────────────────

    async def users(self) -> list[dict[str, Any]]:
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(User.id, User.email, User.name, User.role, User.is_active, User.created_at)
                .where(User.id != func.eval_account_id())
                .order_by(User.name, User.email)
            )
            return [dict(r) for r in rows.mappings()]

    async def change_role(self, admin: CurrentUser, user_id: uuid.UUID, role: str) -> None:
        if user_id == admin.id:
            raise RoleChangeError("자기 역할은 바꿀 수 없습니다")
        async with self._engine.begin() as conn:
            # 관리자 행을 모두 잠가 역할 변경을 한 줄로 세운다. 바꾸는 사람이 그 안에 있고 자기
            # 역할은 못 바꾸므로, 둘이 서로를 내리려 해도 관리자는 늘 한 명 이상 남는다.
            admins = await conn.scalars(
                select(User.id)
                .where(User.role == "admin", User.is_active)
                .order_by(User.id)
                .with_for_update()
            )
            if admin.id not in admins.all():
                raise ForbiddenError("관리자만 할 수 있습니다")
            await lock_role(conn, user_id)
            before = await conn.scalar(
                select(User.role).where(User.id == user_id, User.id != func.eval_account_id())
            )
            if before is None:
                raise UserNotFoundError("없는 사용자입니다")
            if before == role:
                raise RoleChangeError("이미 그 역할입니다")
            await conn.execute(update(User).where(User.id == user_id).values(role=role))
            ended = await conn.execute(delete(UserSession).where(UserSession.user_id == user_id))
            released = await conn.scalars(select(func.release_reviews(user_id)))
            await write_audit(
                conn,
                "RBAC_ROLE_UPDATED",
                actor_role=admin.role,
                actor_id=admin.id,
                target_type="user",
                target_id=str(user_id),
                detail={
                    "before": before,
                    "after": role,
                    "sessions_ended": ended.rowcount,
                    "released_drafts": [str(d) for d in released],
                },
            )
