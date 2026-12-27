"""Argon2id 비밀번호 + 서버 저장 세션(HttpOnly 쿠키)."""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.errors import AppError
from app.db.models import User, UserSession

SESSION_TTL = timedelta(hours=12)
ROLES = ("practitioner", "reviewer", "admin")
MIN_PASSWORD_CHARS = 10

_hasher = PasswordHasher()  # 라이브러리 기본값이 Argon2id
# 없는 계정도 같은 시간이 걸리게 해 계정 존재 여부가 드러나지 않게 한다.
_DUMMY_HASH = _hasher.hash(secrets.token_hex(16))


class InvalidCredentialsError(AppError):
    code = "INVALID_CREDENTIALS"
    http_status = 401


class NotAuthenticatedError(AppError):
    code = "NOT_AUTHENTICATED"
    http_status = 401


class ForbiddenError(AppError):
    code = "FORBIDDEN"
    http_status = 403


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    email: str
    name: str
    role: str


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _verify(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


async def create_user(
    engine: AsyncEngine, *, email: str, name: str, role: str, password: str
) -> uuid.UUID:
    """로컬 운영자 CLI 전용(app_owner)."""
    if role not in ROLES:
        raise ValueError(f"역할은 {ROLES} 중 하나여야 합니다")
    if len(password) < MIN_PASSWORD_CHARS:
        raise ValueError(f"비밀번호는 {MIN_PASSWORD_CHARS}자 이상이어야 합니다")
    user_id = uuid.uuid4()
    password_hash = await asyncio.to_thread(_hasher.hash, password)
    async with engine.begin() as conn:
        await conn.execute(
            insert(User).values(
                id=user_id,
                email=email.strip().lower(),
                name=name,
                role=role,
                password_hash=password_hash,
            )
        )
    return user_id


async def lock_role(conn: AsyncConnection, user_id: uuid.UUID, *, shared: bool = False) -> None:
    """역할을 바꾸는 일과 그 역할을 믿고 배정하는 일이 엇갈리지 않게 거래가 끝날 때까지 잠근다.

    app_runtime 은 users 를 고칠 권한이 없어 행 잠금을 쓸 수 없다.
    """
    lock = func.pg_advisory_xact_lock_shared if shared else func.pg_advisory_xact_lock
    await conn.execute(select(lock(func.hashtextextended(f"role:{user_id}", 0))))


async def login(engine: AsyncEngine, email: str, password: str) -> tuple[str, CurrentUser]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(select(User.__table__).where(User.email == email.strip().lower()))
        ).first()
    ok = await asyncio.to_thread(_verify, row.password_hash if row else _DUMMY_HASH, password)
    if row is None or not ok or not row.is_active:
        raise InvalidCredentialsError("이메일 또는 비밀번호가 맞지 않습니다")
    token = secrets.token_urlsafe(32)
    now = datetime.now(UTC)
    async with engine.begin() as conn:
        await conn.execute(delete(UserSession).where(UserSession.expires_at <= now))
        await conn.execute(
            insert(UserSession).values(
                token_sha256=_digest(token), user_id=row.id, expires_at=now + SESSION_TTL
            )
        )
    return token, CurrentUser(row.id, row.email, row.name, row.role)


async def logout(engine: AsyncEngine, token: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(delete(UserSession).where(UserSession.token_sha256 == _digest(token)))


async def resolve(engine: AsyncEngine, token: str | None) -> CurrentUser:
    """역할·활성 여부를 매 요청 DB 에서 읽는다(권한 회수가 바로 적용되게)."""
    if token:
        async with engine.connect() as conn:
            row = (
                await conn.execute(
                    select(User.id, User.email, User.name, User.role)
                    .join(UserSession, UserSession.user_id == User.id)
                    .where(
                        UserSession.token_sha256 == _digest(token),
                        UserSession.expires_at > datetime.now(UTC),
                        User.is_active,
                    )
                )
            ).first()
        if row is not None:
            return CurrentUser(row.id, row.email, row.name, row.role)
    raise NotAuthenticatedError("로그인이 필요합니다")
