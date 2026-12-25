"""로컬 운영자 CLI (app_owner 계정 사용).

python -m app.cli budget seed
python -m app.cli budget status
python -m app.cli budget set-limit --scope demo_temp --max-tokens 200000 --reason "..."
python -m app.cli budget set-limit --scope qa_single --max-tokens 30000 --calibrated --reason "..."
python -m app.cli budget set-limit --scope demo_temp --max-tokens 80000 --new-window --reason "..."
python -m app.cli budget calibration-report
python -m app.cli budget unlock --scope monthly --new-limit 3000000 --reason "..."
python -m app.cli budget expire-stale
python -m app.cli corpus ingest [--force]
python -m app.cli user create --email a@example.com --name "이름" --role practitioner
python -m app.cli eval estimate|run|resume|report|review ...
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.auth import ROLES, create_user
from app.core.config import Settings
from app.core.errors import AppError
from app.db.models import BudgetPolicy
from app.eval.cli import add_commands, run_command
from app.llm.circuit_breaker import ALL_SCOPES, BudgetCircuitBreaker


def load_policies(path: Path) -> dict[str, dict[str, Any]]:
    policies: dict[str, dict[str, Any]] = yaml.safe_load(path.read_text("utf-8"))["policies"]
    if set(policies) != ALL_SCOPES:
        raise ValueError(f"budget.yaml 의 scope 는 {sorted(ALL_SCOPES)} 와 같아야 합니다")
    return policies


async def seed_policies(engine: AsyncEngine, policies: dict[str, dict[str, Any]]) -> int:
    """없는 scope 만 추가한다. 운영 중 조정한 상한·잠금은 덮어쓰지 않는다."""
    async with engine.begin() as conn:
        result = await conn.execute(
            insert(BudgetPolicy)
            .values([{"scope": s, "updated_by": "seed", **v} for s, v in policies.items()])
            .on_conflict_do_nothing(index_elements=["scope"])
            .returning(BudgetPolicy.scope)
        )
        return len(result.all())


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    groups = parser.add_subparsers(dest="group", required=True)
    budget = groups.add_parser("budget")
    cmd = budget.add_subparsers(dest="command", required=True)
    for name in ("seed", "status", "expire-stale", "calibration-report"):
        cmd.add_parser(name)

    limit = cmd.add_parser("set-limit", help="시연 임시 상한 설정 / 실측 후 상한 확정")
    limit.add_argument("--scope", required=True, choices=sorted(ALL_SCOPES))
    limit.add_argument("--max-tokens", type=int)
    limit.add_argument("--max-cost-usd", type=Decimal)
    limit.add_argument("--clear-token-limit", action="store_true")
    limit.add_argument("--clear-cost-limit", action="store_true")
    status = limit.add_mutually_exclusive_group()
    status.add_argument("--calibrated", dest="calibrated", action="store_true", default=None)
    status.add_argument("--pending", dest="calibrated", action="store_false")
    limit.add_argument(
        "--new-window", action="store_true", help="demo_temp 누적을 지금부터 다시 센다"
    )
    limit.add_argument("--reason", required=True)

    unlock = cmd.add_parser("unlock", help="Hard Stop 해제")
    unlock.add_argument("--scope", required=True, choices=["daily", "monthly", "demo_temp"])
    unlock.add_argument("--new-limit", type=int)
    unlock.add_argument("--new-cost-limit", type=Decimal)
    unlock.add_argument("--one-time-override-tokens", type=int)
    unlock.add_argument("--reason", required=True)

    corpus = groups.add_parser("corpus").add_subparsers(dest="command", required=True)
    ingest = corpus.add_parser("ingest", help="corpus/housing_lease 의 공개 자료를 색인")
    ingest.add_argument("--force", action="store_true", help="바뀐 것이 없어도 다시 색인")

    user = groups.add_parser("user").add_subparsers(dest="command", required=True)
    create = user.add_parser("create", help="비밀번호는 화면에서 입력받는다")
    create.add_argument("--email", required=True)
    create.add_argument("--name", required=True)
    create.add_argument("--role", required=True, choices=ROLES)
    add_commands(groups)
    return parser


async def _ingest(engine: AsyncEngine, settings: Settings, *, force: bool) -> list[str]:
    from app.retrieval.config import RetrievalConfig
    from app.retrieval.corpus import ingest_corpus
    from app.retrieval.embedding import E5Embedding
    from app.retrieval.indexer import Indexer
    from app.retrieval.keywords import KeywordTokenizer

    config = RetrievalConfig.load(settings.config_dir)
    embedder = E5Embedding.from_config(config.embedding, settings.models_dir)
    indexer = Indexer(embedder, KeywordTokenizer())
    return await ingest_corpus(engine, settings.corpus_dir, indexer, force=force)


async def run(argv: list[str], settings: Settings) -> int:
    args = _parser().parse_args(argv)
    engine = create_async_engine(settings.owner_database_url)
    breaker = BudgetCircuitBreaker(
        engine, tz=settings.tz, ttl_seconds=settings.reservation_ttl_seconds
    )
    try:
        if args.group == "corpus":
            done = await _ingest(engine, settings, force=args.force)
            print(f"색인 완료: {', '.join(done)}" if done else "바뀐 자료가 없습니다")
        elif args.group == "user":
            password = await asyncio.to_thread(getpass.getpass, "비밀번호(10자 이상): ")
            await create_user(
                engine, email=args.email, name=args.name, role=args.role, password=password
            )
            print("계정을 만들었습니다")
        elif args.group == "eval":
            return await run_command(args, engine, settings)
        elif args.command == "seed":
            added = await seed_policies(engine, load_policies(settings.config_dir / "budget.yaml"))
            print(f"예산 정책 {added}건 추가")
        elif args.command == "status":
            for item in await breaker.status():
                print(" ".join(f"{k}={v}" for k, v in item.items()))
        elif args.command == "calibration-report":
            for item in await breaker.calibration_report():
                print(" ".join(f"{k}={v}" for k, v in item.items()))
        elif args.command == "expire-stale":
            print(f"고아 예약 {await breaker.expire_stale()}건 정리")
        elif args.command == "set-limit":
            await breaker.set_limit(
                args.scope,
                reason=args.reason,
                max_tokens=args.max_tokens,
                max_cost_usd=args.max_cost_usd,
                clear_tokens=args.clear_token_limit,
                clear_cost=args.clear_cost_limit,
                calibrated=args.calibrated,
                new_window=args.new_window,
            )
            print(f"{args.scope} 상한을 변경했습니다")
        elif args.command == "unlock":
            await breaker.unlock(
                args.scope,
                reason=args.reason,
                new_limit_tokens=args.new_limit,
                new_limit_cost_usd=args.new_cost_limit,
                one_time_override_tokens=args.one_time_override_tokens,
            )
            print(f"{args.scope} 잠금을 해제했습니다")
    except IntegrityError:
        print("오류: 이미 있는 값입니다", file=sys.stderr)
        return 2
    except (ValueError, AppError) as err:
        print(f"오류: {err}", file=sys.stderr)
        return 2
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run(sys.argv[1:], Settings())))
