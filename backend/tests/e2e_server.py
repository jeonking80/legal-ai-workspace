"""화면 시험용 서버: 임시 DB + 실제 검색·개인정보 모델 + 정해진 답을 내는 가짜 공급자(실호출 0).

실행: uv run python -m tests.e2e_server [포트]
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import asyncpg
import uvicorn
from sqlalchemy.ext.asyncio import create_async_engine

BACKEND = Path(__file__).resolve().parents[1]
PASSWORD = "e2e-only-password"
ACCOUNTS = {"worker": "practitioner", "reviewer": "reviewer", "admin": "admin"}


def draft_step(prompt: str) -> dict[str, Any]:
    """초안 단계별 답. 첫 초안에는 확인이 필요한 문단이 있고, 반려 뒤에는 고쳐 쓴다."""
    from tests.test_draft_workflow import ISSUES, STRUCTURED, cite, draft_of, paragraph

    if "<pairs>" in prompt:
        pairs = json.loads(prompt.split("<pairs>")[1].split("</pairs>")[0])
        return {
            "results": [
                {"n": e["n"], "reason": "구절은 5%입니다.", "verdict": "CONTRADICTED"}
                if "10분의 1" in p["claim"]
                else {"n": e["n"], "reason": "일치합니다.", "verdict": "SUPPORTED"}
                for p in pairs
                for e in p["evidence"]
            ]
        }
    if "<issues>" not in prompt:
        return ISSUES if "<sources>" in prompt else STRUCTURED
    limit = cite(prompt, "20분의 1의 금액을 초과하지 못한다")
    rate = "20분의 1" if "<reviewer_feedback>" in prompt else "10분의 1"
    landlord = "[케이스:임대인1]" if "[케이스:임대인1]" in prompt else "임대인"
    return draft_of(
        paragraph(f"{landlord}은 약정한 금액의 {rate}까지만 올릴 수 있습니다.", limit),
        paragraph(
            "보증금은 두 배로 올려도 됩니다.", {**limit, "quoted_span": "지어낸 구절은 화면에"}
        ),
        paragraph("7일 안에 답하여 주시기 바랍니다."),
    )


def respond(prompt: str) -> dict[str, Any]:
    from tests.test_api import quote

    if "<question>" not in prompt:
        return draft_step(prompt)
    question = prompt.rsplit("<question>", 1)[1]
    if "예치" in question:
        return {
            "abstained": True,
            "abstain_reason": "자료에 보증금 예치 의무를 정한 조문이 없습니다.",
            "conclusion_polarity": "not_applicable",
            "answer_segments": [],
        }
    if "반려동물" in question:
        return quote(prompt, "반려동물은 사육하지", "계약서 특약은 반려동물 사육을 금지합니다.")
    body = quote(
        prompt,
        "20분의 1의 금액을 초과하지 못한다",
        "보증금 증액은 약정한 금액의 20분의 1(5%)을 넘을 수 없습니다.",
    )
    body["conclusion_polarity"] = "conditional"
    invented = {**body["answer_segments"][0]["citations"][0], "quoted_span": "지어낸 구절은 화면에"}
    body["answer_segments"].append(
        {"claim": "보증금은 언제든 두 배로 올릴 수 있습니다.", "citations": [invented]}
    )
    return body


async def create_database(admin: str) -> None:
    conn = await asyncpg.connect(admin)
    for role in ("app_owner", "app_runtime", "app_console"):
        await conn.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'test'")
    await conn.execute("CREATE DATABASE legal_ai")
    await conn.close()
    conn = await asyncpg.connect(admin.rsplit("/", 1)[0] + "/legal_ai")
    await conn.execute("CREATE EXTENSION vector")
    await conn.execute("GRANT USAGE, CREATE ON SCHEMA public TO app_owner")
    await conn.execute("GRANT USAGE ON SCHEMA public TO app_runtime, app_console")
    await conn.close()


async def fill() -> None:
    from app import cli
    from app.core.auth import create_user
    from app.core.config import Settings
    from tests.helpers import set_policies
    from tests.test_eval_console import SMALL_DRAFTS, seed

    settings = Settings()
    await cli.run(["budget", "seed"], settings)
    await cli.run(["corpus", "ingest"], settings)
    engine = create_async_engine(settings.owner_database_url)
    await set_policies(engine)
    for name, role in ACCOUNTS.items():
        await create_user(
            engine, email=f"{name}@example.com", name=f"시험 {role}", role=role, password=PASSWORD
        )
    # 평가 화면에 보일 결과. 평가를 실제로 돌리지는 않는다.
    await seed(engine, {"n1": "fail", "x1": "pass"}, retrieval={"top_k": 5})
    await seed(engine, {"n1": "needs_human_review", "x1": "pass"}, retrieval={"top_k": 8})
    await seed(engine, {"t1": "needs_human_review"}, dataset=SMALL_DRAFTS)
    await engine.dispose()


def stop(*_: object) -> None:
    """종료 신호를 예외로 바꿔 임시 DB 정리(finally)가 실행되게 한다."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise SystemExit(0)


def main() -> None:
    signal.signal(signal.SIGTERM, stop)
    # 실제 키가 있어도 쓰지 못하게 앱을 불러오기 전에 막는다.
    os.environ |= {
        "ALLOW_LIVE_LLM": "false",
        "LLM_MODE": "mock",
        "ANTHROPIC_API_KEY": "",
        "GEMINI_API_KEY": "",
    }
    from tests.pgcluster import admin_url

    if os.environ.get("TEST_ADMIN_DATABASE_URL"):
        raise SystemExit(
            "이 서버는 임시 PostgreSQL 만 씁니다. TEST_ADMIN_DATABASE_URL 을 지워 주세요"
        )
    with admin_url() as admin:
        asyncio.run(create_database(admin))
        pg_port = admin.rsplit(":", 1)[1].split("/")[0]
        for name, variable in (
            ("owner", "OWNER_DATABASE_URL"),
            ("runtime", "DATABASE_URL"),
            ("console", "CONSOLE_DATABASE_URL"),
        ):
            url = f"postgresql+asyncpg://app_{name}:test@127.0.0.1:{pg_port}/legal_ai"
            os.environ[variable] = url
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=BACKEND, check=True
        )
        asyncio.run(fill())
        import app.main as main_module
        from tests.helpers import gateway
        from tests.test_api import AnswerProvider

        provider = AnswerProvider()
        provider.respond = respond
        main_module.build_gateway = lambda _settings, engine: gateway(engine, provider)
        port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
        uvicorn.run(main_module.app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
