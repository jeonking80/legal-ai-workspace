"""예산 서킷브레이커: 보정 게이트, 3단계 스코프, 동시성, 고아 예약, override, 해제."""

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.cli import run
from app.core.config import Settings
from app.llm.errors import (
    BudgetHardStopError,
    BudgetInsufficientForRequestError,
    CalibrationRequiredError,
    RequestBudgetExceededError,
    SmokeLimitError,
    TaskBudgetExceededError,
)
from app.llm.types import Message, Purpose, TaskScope
from tests.helpers import (
    CLAUDE,
    RESERVED,
    breaker,
    events,
    policy,
    request,
    rows,
    set_policies,
)


async def spend(runtime, tokens: int, **kw) -> None:
    """실제 사용량 tokens 를 정산한다."""
    b = breaker(runtime)
    res = await b.reserve(request(**kw), CLAUDE)
    assert await b.settle(res, CLAUDE, tokens, 0)


# ── 보정 게이트 ──────────────────────────────────────────────────────────────


async def test_seeded_state_rejects_everything(runtime) -> None:
    b = breaker(runtime)
    for req in (request(), request(purpose=Purpose.CALIBRATION_DEMO), request(purpose="smoke_1_3")):
        with pytest.raises(CalibrationRequiredError):
            await b.reserve(req, CLAUDE)


async def test_calibration_is_judged_per_scope(owner, runtime) -> None:
    await set_policies(owner, draft_agent={"calibration_status": "pending", "max_tokens": 10_000})
    await breaker(runtime).reserve(request(), CLAUDE)
    with pytest.raises(CalibrationRequiredError, match="draft_agent"):
        await breaker(runtime).reserve(
            request(purpose=Purpose.DRAFT, task_scope=TaskScope.DRAFT_AGENT), CLAUDE
        )


async def test_calibrated_without_cap_is_rejected(owner, runtime) -> None:
    await set_policies(owner, monthly=None)
    with pytest.raises(CalibrationRequiredError, match="monthly"):
        await breaker(runtime).reserve(request(), CLAUDE)


async def test_demo_needs_only_temp_cap_and_stops_at_it(owner, runtime) -> None:
    b = breaker(owner)
    await b.set_limit(
        "demo_temp", reason="시연", max_tokens=5_000, max_cost_usd=None, calibrated=False
    )
    await spend(runtime, 5_000, purpose=Purpose.CALIBRATION_DEMO)
    assert (await policy(owner, "demo_temp"))["hard_stop_locked"]
    with pytest.raises(BudgetHardStopError):
        await breaker(runtime).reserve(request(purpose=Purpose.CALIBRATION_DEMO), CLAUDE)


async def test_smoke_is_limited_to_three_calls(owner, runtime) -> None:
    await set_policies(owner)
    for _ in range(3):
        await spend(runtime, 10, purpose=Purpose.SMOKE)
    with pytest.raises(SmokeLimitError):
        await breaker(runtime).reserve(request(purpose=Purpose.SMOKE), CLAUDE)


# ── 3단계 스코프 ─────────────────────────────────────────────────────────────


async def test_request_and_task_limits_do_not_lock_globally(owner, runtime) -> None:
    await set_policies(owner, request=RESERVED)  # 100% 도달도 거부
    with pytest.raises(RequestBudgetExceededError):
        await breaker(runtime).reserve(request(), CLAUDE)

    await set_policies(owner, qa_single=RESERVED + 500)
    await spend(runtime, 600)
    with pytest.raises(TaskBudgetExceededError) as err:
        await breaker(runtime).reserve(request(step_name="STEP_2"), CLAUDE)
    report = err.value.report
    assert (report.exceeded_scope, report.stopped_at_step, report.consumed_tokens) == (
        "qa_single",
        "STEP_2",
        600,
    )
    await breaker(runtime).reserve(request(task_id="other"), CLAUDE)  # 다른 작업은 계속
    assert "TOKEN_HARD_STOP_TRIGGERED" not in await events(owner)


async def test_reservation_only_overflow_rejects_without_lock(owner, runtime) -> None:
    await set_policies(owner, daily=RESERVED + 1)
    b = breaker(runtime)
    first = await b.reserve(request(task_id="a"), CLAUDE)
    with pytest.raises(BudgetInsufficientForRequestError):
        await b.reserve(request(task_id="b"), CLAUDE)
    assert not (await policy(owner, "daily"))["hard_stop_locked"]
    await b.release(first)
    await b.reserve(request(task_id="b"), CLAUDE)


async def test_actual_100_percent_locks_with_warning_and_report(owner, runtime) -> None:
    await set_policies(owner, daily=20_000)
    await spend(runtime, 15_900)
    assert await events(owner) == []
    await spend(runtime, 100)  # 80%
    await spend(runtime, 10)  # 다시 넘어도 한 번만 경고
    assert await events(owner) == ["TOKEN_WARNING_80"]
    # 상한이 누적 이하로 낮아져도 다음 예약에서 잠긴다.
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE budget_policies SET max_tokens=16010 WHERE scope='daily'"))
    with pytest.raises(BudgetHardStopError) as err:
        await breaker(runtime).reserve(request(), CLAUDE)
    assert err.value.report.consumed_tokens == 16_010
    assert (await events(owner))[-1] == "TOKEN_HARD_STOP_TRIGGERED"
    with pytest.raises(BudgetHardStopError):  # 다른 작업·평가도 멈춘다
        await breaker(runtime).reserve(
            request(task_id="x", purpose=Purpose.EVAL_SINGLE, task_scope=TaskScope.EVAL_RUN),
            CLAUDE,
        )


async def test_cost_cap_counts_sub_cent_calls(owner, runtime) -> None:
    """호출당 $0.00004 도 0 으로 반올림되지 않고 누적된다."""
    await set_policies(owner)
    for _ in range(5):
        await spend(runtime, 10)
    total = (await rows(owner, "SELECT sum(estimated_cost_usd) c FROM token_usage_ledger"))[0]["c"]
    assert total == Decimal("0.0002")


async def test_cost_only_cap_locks(owner, runtime) -> None:
    await set_policies(owner, monthly={"max_tokens": None, "max_cost_usd": Decimal("0.05")})
    await spend(runtime, 12_500)  # 12500 * $4/M = $0.05
    assert (await policy(owner, "monthly"))["hard_stop_locked"]


async def test_period_uses_korean_calendar_day(owner, runtime) -> None:
    await set_policies(owner, daily=5_000)
    now = datetime(2026, 12, 25, 14, 59, tzinfo=UTC)  # KST 23:59
    b = breaker(runtime, clock=lambda: now)
    res = await b.reserve(request(), CLAUDE)
    await b.settle(res, CLAUDE, 4_000, 0)
    with pytest.raises(BudgetInsufficientForRequestError):
        await b.reserve(request(), CLAUDE)
    now += timedelta(minutes=2)  # KST 다음 날
    await b.reserve(request(), CLAUDE)


# ── 동시성 ───────────────────────────────────────────────────────────────────


async def test_concurrent_reservations_cannot_jointly_exceed(owner, runtime) -> None:
    await set_policies(owner, daily=RESERVED * 3 + 1)
    b = breaker(runtime)
    results = await asyncio.gather(
        *(b.reserve(request(task_id=f"t{i}"), CLAUDE) for i in range(10)), return_exceptions=True
    )
    rejected = [r for r in results if isinstance(r, BudgetInsufficientForRequestError)]
    assert (len(results) - len(rejected), len(rejected)) == (3, 7)


async def test_concurrent_settlement_counts_once(owner, runtime) -> None:
    await set_policies(owner)
    b = breaker(runtime)
    res = await b.reserve(request(), CLAUDE)
    outcomes = await asyncio.gather(*(b.settle(res, CLAUDE, 10, 0) for _ in range(5)))
    assert sorted(outcomes) == [False] * 4 + [True]
    assert len(await rows(owner, "SELECT 1 FROM token_usage_ledger")) == 1


# ── 고아 예약 ────────────────────────────────────────────────────────────────


async def test_orphan_is_expired_once_and_late_settlement_ignored(owner, runtime) -> None:
    await set_policies(owner)
    now = datetime.now(UTC)
    b = breaker(runtime, clock=lambda: now)
    orphan = await b.reserve(request(), CLAUDE)
    now += timedelta(seconds=599)
    assert await b.expire_stale() == 0
    now += timedelta(seconds=2)
    await b.reserve(request(task_id="next"), CLAUDE)  # 다음 예약이 자동으로 정리한다
    assert await b.settle(orphan, CLAUDE, 10, 0) is False
    ledger = await rows(owner, "SELECT * FROM token_usage_ledger")
    assert [(r["record_status"], r["input_tokens"] + r["output_tokens"]) for r in ledger] == [
        ("expired_estimated", RESERVED)
    ]


# ── override · 해제 ──────────────────────────────────────────────────────────


async def test_override_is_consumed_then_relocks(owner, runtime) -> None:
    await set_policies(owner, daily=5_000)
    await spend(runtime, 5_000)
    await breaker(owner).unlock("daily", reason="추가 1회", one_time_override_tokens=3_000)
    await spend(runtime, 1_000)
    state = await policy(owner, "daily")
    assert (state["one_time_override_tokens"], state["hard_stop_locked"]) == (2_000, False)
    with pytest.raises(BudgetInsufficientForRequestError):  # 남은 허용량 2000 은 한 건만 감당
        b = breaker(runtime)
        await b.reserve(request(), CLAUDE)
        await b.reserve(request(), CLAUDE)
    async with owner.begin() as conn:
        await conn.execute(
            text("UPDATE token_reservations SET status='released' WHERE status='reserved'")
        )
    await spend(runtime, 2_000)
    state = await policy(owner, "daily")
    assert (state["one_time_override_tokens"], state["hard_stop_locked"]) == (0, True)


async def test_override_only_charges_the_part_over_limit(owner, runtime) -> None:
    await set_policies(owner, daily={"max_tokens": 5_000, "one_time_override_tokens": 3_000})
    await spend(runtime, 4_000)
    await spend(runtime, 1_500)
    assert (await policy(owner, "daily"))["one_time_override_tokens"] == 2_500


async def test_override_does_not_bypass_cost_cap(owner, runtime) -> None:
    """토큰 상한에 여유가 있어도 비용 상한을 넘는 몫은 override 로만 감당한다."""
    await set_policies(
        owner,
        daily={
            "max_tokens": 1_000_000,
            "max_cost_usd": Decimal("0.01"),
            "one_time_override_tokens": 100,
        },
    )
    with pytest.raises(BudgetInsufficientForRequestError):
        await breaker(runtime).reserve(request(max_output_tokens=16_000), CLAUDE)


@pytest.mark.parametrize(("scope", "days"), [("daily", 1), ("monthly", 7)])
async def test_override_expires_with_its_period(owner, runtime, scope: str, days: int) -> None:
    await set_policies(owner, **{scope: 5_000})
    now = datetime(2026, 12, 25, 3, tzinfo=UTC)
    b, operator = (breaker(e, clock=lambda: now) for e in (runtime, owner))
    await b.settle(await b.reserve(request(), CLAUDE), CLAUDE, 5_000, 0)
    await operator.unlock(scope, reason="r", one_time_override_tokens=3_000)
    await b.release(await b.reserve(request(), CLAUDE))  # 같은 기간에는 유효
    now += timedelta(days=days)
    await b.settle(await b.reserve(request(task_id="next"), CLAUDE), CLAUDE, 5_000, 0)
    assert (await policy(owner, scope))["hard_stop_locked"]


async def test_set_limit_keeps_unspecified_values_and_drops_override(owner) -> None:
    await set_policies(
        owner,
        daily={"max_tokens": 10, "max_cost_usd": Decimal(1), "one_time_override_tokens": 5},
    )
    b = breaker(owner)
    await b.set_limit("daily", reason="r", max_tokens=20)
    p = await policy(owner, "daily")
    assert (p["max_tokens"], p["max_cost_usd"], p["calibration_status"]) == (20, 1, "calibrated")
    assert p["one_time_override_tokens"] == 0
    await b.set_limit("daily", reason="r", clear_cost=True, calibrated=False)
    p = await policy(owner, "daily")
    assert (p["max_tokens"], p["max_cost_usd"], p["calibration_status"]) == (20, None, "pending")
    with pytest.raises(ValueError, match="하나는 필요"):
        await b.set_limit("daily", reason="r", clear_tokens=True)
    with pytest.raises(ValueError, match="demo_temp"):
        await b.set_limit("daily", reason="r", new_window=True)


async def test_demo_window_restarts_only_when_asked(owner, runtime) -> None:
    await set_policies(owner, demo_temp=6_000)
    demo = {"purpose": Purpose.CALIBRATION_DEMO}
    await spend(runtime, 5_000, **demo)
    operator = breaker(owner)
    # 상한만 바꾸면 누적은 이어진다(중간 조정으로 누적이 지워지지 않게).
    await operator.set_limit("demo_temp", reason="조정", max_tokens=4_000)
    with pytest.raises(BudgetHardStopError):
        await breaker(runtime).reserve(request(**demo), CLAUDE)
    await operator.set_limit("demo_temp", reason="Phase 2 시연", new_window=True)
    await operator.unlock("demo_temp", reason="Phase 2 시연", new_limit_tokens=4_000)
    await spend(runtime, 100, **demo)
    status = {p["scope"]: p for p in await operator.status()}
    assert status["demo_temp"]["consumed_tokens"] == 100
    assert status["daily"]["consumed_tokens"] == 5_100  # 기간 누적은 그대로


async def test_calibration_report_gives_limits_that_admit_the_same_work(owner, runtime) -> None:
    await set_policies(owner)
    demo = request(
        purpose=Purpose.CALIBRATION_DEMO, messages=(Message(role="user", content="가" * 3_000),)
    )
    b = breaker(runtime)
    await b.settle(await b.reserve(demo, CLAUDE), CLAUDE, 3_500, 500)
    (item,) = await breaker(owner).calibration_report()
    assert item["max_call_reserved"] > item["max_call_actual"] * 1.5  # 1.5배만으로는 거부됨
    await set_policies(owner, request=item["min_request_limit"], qa_single=item["min_task_limit"])
    await b.reserve(demo.model_copy(update={"purpose": Purpose.QA}), CLAUDE)


async def test_unlock_rules(owner, runtime) -> None:
    await set_policies(owner, daily=5_000)
    b = breaker(owner)
    with pytest.raises(ValueError, match="잠겨 있지"):
        await b.unlock("daily", reason="r", new_limit_tokens=9_000)
    await spend(runtime, 6_000)
    with pytest.raises(ValueError, match="반드시"):
        await b.unlock("daily", reason="r")
    with pytest.raises(ValueError, match="즉시 다시"):
        await b.unlock("daily", reason="r", new_limit_tokens=6_000)
    with pytest.raises(ValueError, match="사유"):
        await b.unlock("daily", reason=" ", new_limit_tokens=9_000)
    assert (await policy(owner, "daily"))["hard_stop_locked"]
    await b.unlock("daily", reason="승인됨", new_limit_tokens=9_000)
    assert (await events(owner))[-1] == "TOKEN_HARD_STOP_RELEASED"
    await breaker(runtime).reserve(request(), CLAUDE)


async def test_cli_roundtrip(owner, db_urls, capsys) -> None:
    settings = Settings(owner_database_url=db_urls["owner"])
    assert await run(["budget", "seed"], settings) == 0
    assert "0건" in capsys.readouterr().out  # 기존 정책을 덮어쓰지 않음
    args = ["budget", "set-limit", "--scope", "daily", "--max-tokens", "100", "--reason", "보정"]
    assert await run([*args, "--calibrated"], settings) == 0
    assert (await policy(owner, "daily"))["max_tokens"] == 100
    assert await run(["budget", "status"], settings) == 0
    assert "scope=daily" in capsys.readouterr().out
    demo = ["budget", "set-limit", "--scope", "demo_temp", "--max-cost-usd", "1"]
    assert await run([*demo, "--new-window", "--reason", "r"], settings) == 0
    assert await run(["budget", "calibration-report"], settings) == 0
    unlock = ["budget", "unlock", "--scope", "daily", "--new-limit", "200", "--reason", "r"]
    assert await run(unlock, settings) == 2  # 잠겨 있지 않음
