from __future__ import annotations

import ipaddress
import os
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

# ── 실호출 0 강제: app 모듈을 import 하기 전에 환경을 고정한다 ─────────────────
os.environ["ALLOW_LIVE_LLM"] = "false"
os.environ["LLM_MODE"] = "mock"
os.environ["APP_ENV"] = "test"
for _key in list(os.environ):
    upper = _key.upper()
    # 로컬 프록시(127.0.0.1)를 거치면 소켓 차단을 우회하므로 프록시 설정도 지운다.
    if upper.endswith("_PROXY") or upper in {
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "GOOGLE_API_KEY",
    }:
        del os.environ[_key]
# 지우기만 하면 저장소 루트 .env 의 실제 키가 Settings 로 읽히므로 빈 값으로 덮는다.
os.environ["ANTHROPIC_API_KEY"] = ""
os.environ["GEMINI_API_KEY"] = ""


class OutboundBlockedError(RuntimeError):
    pass


def _is_local(host: object) -> bool:
    if host in (None, "", b"", "localhost", b"localhost"):
        return True
    text = host.decode() if isinstance(host, bytes) else str(host)
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex
_getaddrinfo = socket.getaddrinfo


def _check(sock: socket.socket, address: Any) -> None:
    if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_local(address[0]):
        raise OutboundBlockedError(f"테스트 중 외부 접속 차단: {address[0]}")


def _guarded_connect(self: socket.socket, address: Any) -> None:
    _check(self, address)
    return _connect(self, address)


def _guarded_connect_ex(self: socket.socket, address: Any) -> int:
    _check(self, address)
    return _connect_ex(self, address)


def _guarded_getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
    if not _is_local(host):
        raise OutboundBlockedError(f"테스트 중 외부 이름 조회 차단: {host}")
    return _getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]
socket.getaddrinfo = _guarded_getaddrinfo  # type: ignore[assignment]

import asyncpg  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import make_url, text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine  # noqa: E402

from app.cli import load_policies, seed_policies  # noqa: E402
from app.core.config import REPO_ROOT  # noqa: E402
from tests.helpers import seed_first_config  # noqa: E402
from tests.pgcluster import admin_url  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def db_urls() -> Iterator[dict[str, str]]:
    """임시 DB + 분리된 세 계정을 만들고 실제 마이그레이션을 app_owner 로 적용한다."""
    import asyncio

    with admin_url() as admin:
        db = f"legalai_test_{uuid.uuid4().hex[:8]}"

        async def execute(url: str, *statements: str) -> None:
            conn = await asyncpg.connect(url)
            try:
                for statement in statements:
                    await conn.execute(statement)
            finally:
                await conn.close()

        role = (
            "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='{0}') THEN "
            "CREATE ROLE {0} LOGIN PASSWORD 'test'; END IF; END $$"
        )
        asyncio.run(
            execute(
                admin,
                role.format("app_owner"),
                role.format("app_runtime"),
                role.format("app_console"),
                f"CREATE DATABASE {db}",
            )
        )
        db_admin = make_url(admin).set(database=db)
        asyncio.run(
            execute(
                db_admin.render_as_string(hide_password=False),
                "CREATE EXTENSION IF NOT EXISTS vector",
                "GRANT USAGE, CREATE ON SCHEMA public TO app_owner",
                "GRANT USAGE ON SCHEMA public TO app_runtime, app_console",
            )
        )
        base = db_admin.set(drivername="postgresql+asyncpg")
        password = os.environ.get("TEST_ROLE_PASSWORD", "test")
        urls = {
            name: base.set(username=f"app_{name}", password=password).render_as_string(
                hide_password=False
            )
            for name in ("owner", "runtime", "console")
        }
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=BACKEND,
            env={**os.environ, "OWNER_DATABASE_URL": urls["owner"]},
            check=True,
        )
        try:
            yield urls
        finally:
            asyncio.run(execute(admin, f"DROP DATABASE {db} WITH (FORCE)"))


@pytest.fixture
async def owner(db_urls: dict[str, str]) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(db_urls["owner"])
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE users, budget_policies, token_reservations, token_usage_ledger, "
                "llm_response_cache, audit_logs, eval_datasets, eval_dataset_reviews "
                "RESTART IDENTITY CASCADE"
            )
        )
    await seed_first_config(engine)
    await seed_policies(engine, load_policies(REPO_ROOT / "config" / "budget.yaml"))
    yield engine
    await engine.dispose()


@pytest.fixture
async def runtime(owner: AsyncEngine, db_urls: dict[str, str]) -> AsyncIterator[AsyncEngine]:
    """API 서버와 같은 최소 권한 계정. 게이트웨이 테스트는 이 계정으로 돈다."""
    engine = create_async_engine(db_urls["runtime"], pool_size=10)
    yield engine
    await engine.dispose()


@pytest.fixture
async def console(owner: AsyncEngine, db_urls: dict[str, str]) -> AsyncIterator[AsyncEngine]:
    """평가 화면의 계정."""
    engine = create_async_engine(db_urls["console"])
    yield engine
    await engine.dispose()
