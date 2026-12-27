"""토큰 예산 서킷브레이커.

모든 판정은 `budget_policies` 전 행을 scope 순서로 `FOR UPDATE` 잠근 트랜잭션 안에서 한다.
예약·정산·만료·잠금 해제가 한 줄로 직렬화되므로 동시 요청이 상한을 함께 통과할 수 없다.
거부 시에도 잠금·감사 로그는 커밋되어야 하므로, 예외는 트랜잭션을 닫은 뒤에 던진다.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.audit import write_audit
from app.core.auth import CurrentUser
from app.db.models import BudgetPolicy, TokenReservation, TokenUsageLedger
from app.llm.catalog import ModelSpec, upper_bound_input_tokens
from app.llm.errors import (
    BudgetHardStopError,
    BudgetInsufficientForRequestError,
    BudgetReport,
    CalibrationRequiredError,
    LLMGatewayError,
    RequestBudgetExceededError,
    SmokeLimitError,
    TaskBudgetExceededError,
)
from app.llm.types import DEMO_PURPOSES, LLMRequest, Purpose

logger = logging.getLogger(__name__)

ALL_SCOPES = frozenset(
    {"request", "demo_temp", "qa_single", "draft_agent", "eval_run", "daily", "monthly"}
)
PERIOD_SCOPES = ("daily", "monthly")
SMOKE_MAX_CALLS = 3
WARNING_RATIO = Decimal("0.8")
_DEMO_VALUES = [p.value for p in DEMO_PURPOSES]

RecordStatus = Literal["actual", "timeout_estimated", "expired_estimated"]


@dataclass(frozen=True)
class Usage:
    tokens: int
    cost: Decimal

    def __add__(self, other: Usage) -> Usage:
        return Usage(self.tokens + other.tokens, self.cost + other.cost)


@dataclass
class Policy:
    """잠근 행의 사본. 정산 중 바뀐 override·잠금 상태를 같은 트랜잭션에서 이어 쓴다."""

    scope: str
    max_tokens: int | None
    max_cost_usd: Decimal | None
    override: int
    locked: bool
    locked_reason: str | None
    calibrated: bool
    window_started_at: datetime | None = None

    @property
    def has_cap(self) -> bool:
        return self.max_tokens is not None or self.max_cost_usd is not None

    def ratio(self, used: Usage) -> Decimal:
        """토큰·비용 상한 중 더 많이 찬 쪽의 비율. 상한이 없으면 0."""
        ratios = [Decimal(0)]
        if self.max_tokens is not None:
            ratios.append(Decimal(used.tokens) / self.max_tokens)
        if self.max_cost_usd is not None:
            ratios.append(used.cost / self.max_cost_usd)
        return max(ratios)

    def fits(self, actual: Usage, pending: Usage) -> bool:
        """actual + pending 이 상한 100% 미만이거나 1회성 추가 허용량으로 감당되는가."""
        if self.ratio(actual + pending) < 1:
            return True
        if self.override <= 0:
            return False
        return self.over_limit_tokens(actual, pending) <= self.override

    def over_limit_tokens(self, before: Usage, added: Usage) -> int:
        """added 중 상한을 넘긴 몫. 비용 상한은 토큰으로 나눌 수 없어 전량으로 본다.

        예약 판정(fits)과 정산 차감이 같은 계산을 쓰게 해 둘이 어긋나지 않게 한다.
        """
        cost_hit = self.max_cost_usd is not None and (before + added).cost >= self.max_cost_usd
        if self.max_tokens is None or cost_hit or self.ratio(before) >= 1:
            return added.tokens
        return max(0, before.tokens + added.tokens - self.max_tokens)


@dataclass(frozen=True)
class Reservation:
    id: uuid.UUID
    input_tokens: int
    output_tokens: int


class BudgetCircuitBreaker:
    def __init__(
        self,
        engine: AsyncEngine,
        *,
        tz: ZoneInfo,
        ttl_seconds: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._tz = tz
        self._ttl = timedelta(seconds=ttl_seconds)
        self._clock = clock

    # ── 공개 API ────────────────────────────────────────────────────────────

    async def reserve(
        self, req: LLMRequest, spec: ModelSpec, *, fallback_used: bool = False
    ) -> Reservation:
        async with self._engine.begin() as conn:
            outcome = await self._reserve(conn, req, spec, fallback_used)
        if isinstance(outcome, LLMGatewayError):
            raise outcome
        return outcome

    async def settle(
        self, reservation: Reservation, spec: ModelSpec, input_tokens: int, output_tokens: int
    ) -> bool:
        """실제 사용량으로 정산한다. 이미 만료 처리된 예약이면 False(이중 계상하지 않음)."""
        return await self._close(
            reservation,
            "settled",
            "actual",
            input_tokens,
            output_tokens,
            spec.cost(input_tokens, output_tokens),
        )

    async def settle_estimated(self, reservation: Reservation, spec: ModelSpec) -> bool:
        """과금 여부를 알 수 없는 실패: 예약한 최악 추정치를 원장에 남긴다."""
        return await self._close(
            reservation,
            "timeout_estimated",
            "timeout_estimated",
            reservation.input_tokens,
            reservation.output_tokens,
            spec.cost(reservation.input_tokens, reservation.output_tokens),
        )

    async def release(self, reservation: Reservation) -> None:
        async with self._engine.begin() as conn:
            await self._lock_policies(conn)
            await conn.execute(
                update(TokenReservation)
                .where(TokenReservation.id == reservation.id, TokenReservation.status == "reserved")
                .values(status="released", settled_at=self._clock())
            )

    async def hard_stop_for_provider(
        self, reservation: Reservation, req: LLMRequest, provider: str
    ) -> BudgetHardStopError:
        """공급자 지출 한도·결제 오류: 예약을 풀고 월 정책 행을 잠가 모든 실호출을 멈춘다."""
        async with self._engine.begin() as conn:
            policies = await self._lock_policies(conn)
            await conn.execute(
                update(TokenReservation)
                .where(TokenReservation.id == reservation.id, TokenReservation.status == "reserved")
                .values(status="released", settled_at=self._clock())
            )
            policy = policies["monthly"]
            report = await self._report(
                conn, policy, req.task_id, req.step_name, 0, f"provider_spend_limit:{provider}"
            )
            # 이미 다른 사유로 잠겨 있어도 공급자 한도 사유가 가려지지 않게 덮어쓴다.
            await self._lock_policy(conn, policy, report, force=True)
        return BudgetHardStopError(report)

    async def expire_stale(self) -> int:
        """TTL 이 지난 고아 예약 정리(CLI·주기 작업용). 매 예약 시에도 자동 수행된다."""
        async with self._engine.begin() as conn:
            return await self._expire_stale(conn, await self._lock_policies(conn))

    async def expire_tasks(self, task_ids: Sequence[str]) -> int:
        """실행이 죽은 것이 확실한 작업의 예약을 TTL 을 기다리지 않고 정리한다."""
        async with self._engine.begin() as conn:
            policies = await self._lock_policies(conn)
            return await self._expire(conn, policies, TokenReservation.task_id.in_(task_ids))

    async def record_cache_hit(self, req: LLMRequest, spec: ModelSpec) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(TokenUsageLedger).values(
                    task_id=req.task_id,
                    purpose=req.purpose.value,
                    provider=spec.provider,
                    model=spec.model,
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=Decimal(0),
                    record_status="actual",
                    cache_hit=True,
                    user_id=req.user_id,
                    created_at=self._clock(),
                )
            )

    async def status(self) -> list[dict[str, Any]]:
        """기간·시연 정책의 누적/예약/비율. 잠금 없이 읽는다."""
        async with self._engine.connect() as conn:
            rows = (await conn.execute(select(BudgetPolicy.__table__))).mappings().all()
            out = []
            for policy in sorted((self._to_policy(r) for r in rows), key=lambda p: p.scope):
                item: dict[str, Any] = {
                    "scope": policy.scope,
                    "calibration_status": "calibrated" if policy.calibrated else "pending",
                    "max_tokens": policy.max_tokens,
                    "max_cost_usd": policy.max_cost_usd,
                    "one_time_override_tokens": policy.override,
                    "hard_stop_locked": policy.locked,
                    "locked_reason": policy.locked_reason,
                }
                if policy.scope in (*PERIOD_SCOPES, "demo_temp"):
                    actual = await self._actual(conn, policy)
                    reserved = await self._reserved(conn, policy.scope, None)
                    item |= {
                        "consumed_tokens": actual.tokens,
                        "consumed_cost_usd": actual.cost,
                        "reserved_tokens": reserved.tokens,
                        "reserved_cost_usd": reserved.cost,
                        "ratio": policy.ratio(actual),
                        "warning_80": policy.ratio(actual) >= WARNING_RATIO,
                    }
                out.append(item)
            return out

    # ── 운영자 작업: 명령줄(app_owner)과 관리 화면(app_console) ────────────────

    async def unlock(
        self,
        scope: str,
        *,
        reason: str,
        new_limit_tokens: int | None = None,
        new_limit_cost_usd: Decimal | None = None,
        one_time_override_tokens: int | None = None,
        actor: CurrentUser | None = None,
    ) -> None:
        """Hard Stop 해제. 해제 직후 다시 잠길 설정이면 거부한다."""
        if scope not in (*PERIOD_SCOPES, "demo_temp"):
            raise ValueError("해제 대상은 daily, monthly, demo_temp 입니다")
        if not reason.strip():
            raise ValueError("해제 사유가 필요합니다")
        given = (new_limit_tokens, new_limit_cost_usd, one_time_override_tokens)
        if all(v is None for v in given):
            raise ValueError("새 상한 또는 1회성 추가 허용량 중 하나는 반드시 지정해야 합니다")
        if any(v is not None and v <= 0 for v in given):
            raise ValueError("상한과 추가 허용량은 0 보다 커야 합니다")

        async with self._engine.begin() as conn:
            policy = (await self._lock_policies(conn))[scope]
            if not policy.locked:
                raise ValueError(f"{scope} 는 잠겨 있지 않습니다")
            before = {"max_tokens": policy.max_tokens, "max_cost_usd": str(policy.max_cost_usd)}
            for new, old in (
                (new_limit_tokens, policy.max_tokens),
                (new_limit_cost_usd, policy.max_cost_usd),
            ):
                if new is not None and old is not None and new < old:
                    raise ValueError("해제 시 상한을 낮출 수 없습니다")
            policy.max_tokens = new_limit_tokens or policy.max_tokens
            policy.max_cost_usd = new_limit_cost_usd or policy.max_cost_usd
            policy.override = one_time_override_tokens or 0
            actual = await self._actual(conn, policy)
            if policy.ratio(actual) >= 1 and policy.override <= 0:
                raise ValueError("누적 사용량이 새 상한 이상이라 즉시 다시 잠깁니다")
            await conn.execute(
                update(BudgetPolicy)
                .where(BudgetPolicy.scope == scope)
                .values(
                    max_tokens=policy.max_tokens,
                    max_cost_usd=policy.max_cost_usd,
                    one_time_override_tokens=policy.override,
                    override_granted_at=self._clock() if policy.override else None,
                    hard_stop_locked=False,
                    locked_reason=None,
                    updated_by=str(actor.id) if actor else "local_operator",
                    updated_at=self._clock(),
                )
            )
            await write_audit(
                conn,
                "TOKEN_HARD_STOP_RELEASED",
                actor_role=actor.role if actor else "local_operator",
                actor_id=actor.id if actor else None,
                target_type="budget_policy",
                target_id=scope,
                detail={
                    "reason": reason,
                    "previous_lock_reason": policy.locked_reason,
                    "before": before,
                    "max_tokens": policy.max_tokens,
                    "max_cost_usd": str(policy.max_cost_usd),
                    "one_time_override_tokens": policy.override,
                },
            )

    async def set_limit(
        self,
        scope: str,
        *,
        reason: str,
        max_tokens: int | None = None,
        max_cost_usd: Decimal | None = None,
        clear_tokens: bool = False,
        clear_cost: bool = False,
        calibrated: bool | None = None,
        new_window: bool = False,
        actor: CurrentUser | None = None,
    ) -> None:
        """시연 임시 상한 설정 또는 실측 후 상한 확정.

        지정하지 않은 값은 유지한다. 잠금은 풀지 않으며(unlock 전용), 남은 1회성 허용량은
        새 상한에 얹히지 않도록 없앤다. new_window 는 시연 누적을 지금부터 다시 센다.
        """
        if scope not in ALL_SCOPES:
            raise ValueError(f"알 수 없는 scope: {scope}")
        if not reason.strip():
            raise ValueError("변경 사유가 필요합니다")
        if any(v is not None and v <= 0 for v in (max_tokens, max_cost_usd)):
            raise ValueError("상한은 0 보다 커야 합니다")
        if (clear_tokens and max_tokens is not None) or (clear_cost and max_cost_usd is not None):
            raise ValueError("같은 상한을 설정하면서 동시에 지울 수 없습니다")
        if new_window and scope != "demo_temp":
            raise ValueError("누적 구간을 새로 시작할 수 있는 scope 는 demo_temp 뿐입니다")
        async with self._engine.begin() as conn:
            before = (await self._lock_policies(conn))[scope]
            tokens = None if clear_tokens else max_tokens or before.max_tokens
            cost = None if clear_cost else max_cost_usd or before.max_cost_usd
            if tokens is None and cost is None:
                raise ValueError("토큰 또는 비용 상한 중 하나는 필요합니다")
            is_calibrated = before.calibrated if calibrated is None else calibrated
            status = "calibrated" if is_calibrated else "pending"
            # 관리 화면의 계정은 시연 구간을 바꿀 권한이 없어 필요할 때만 쓴다.
            window = {"window_started_at": self._clock()} if new_window else {}
            await conn.execute(
                update(BudgetPolicy)
                .where(BudgetPolicy.scope == scope)
                .values(
                    max_tokens=tokens,
                    max_cost_usd=cost,
                    calibration_status=status,
                    one_time_override_tokens=0,
                    override_granted_at=None,
                    **window,
                    updated_by=str(actor.id) if actor else "local_operator",
                    updated_at=self._clock(),
                )
            )
            await write_audit(
                conn,
                "CONFIG_UPDATED",
                actor_role=actor.role if actor else "local_operator",
                actor_id=actor.id if actor else None,
                target_type="budget_policy",
                target_id=scope,
                detail={
                    "reason": reason,
                    "before": {
                        "max_tokens": before.max_tokens,
                        "max_cost_usd": str(before.max_cost_usd),
                        "calibrated": before.calibrated,
                        "one_time_override_tokens": before.override,
                    },
                    "max_tokens": tokens,
                    "max_cost_usd": str(cost),
                    "calibration_status": status,
                    "new_window": new_window,
                },
            )

    async def calibration_report(self) -> list[dict[str, Any]]:
        """현재 시연 구간의 작업별 실측치와 예약치.

        예약은 입력을 UTF-8 바이트로 잡아 한국어에서 실측보다 크다. 실측 x 여유율만으로
        상한을 정하면 정상 요청이 예약 단계에서 거부되므로 필요한 하한을 함께 보여 준다.
        """
        async with self._engine.connect() as conn:
            row = (
                (
                    await conn.execute(
                        select(BudgetPolicy.__table__).where(BudgetPolicy.scope == "demo_temp")
                    )
                )
                .mappings()
                .one()
            )
            start = row["window_started_at"]
            reserved = (
                TokenReservation.reserved_input_tokens + TokenReservation.reserved_output_tokens
            )
            used = TokenUsageLedger.input_tokens + TokenUsageLedger.output_tokens
            query = (
                select(
                    TokenReservation.policy_scope.label("scope"),
                    TokenReservation.task_id,
                    func.count().label("calls"),
                    func.max(used).label("max_call_actual"),
                    func.sum(used).label("task_actual"),
                    func.max(reserved).label("max_call_reserved"),
                )
                .join(TokenUsageLedger, TokenUsageLedger.reservation_id == TokenReservation.id)
                .where(TokenReservation.purpose.in_(_DEMO_VALUES))
                .group_by(TokenReservation.policy_scope, TokenReservation.task_id)
                .order_by(TokenReservation.policy_scope, TokenReservation.task_id)
            )
            if start is not None:
                query = query.where(TokenUsageLedger.created_at >= start)
            report = [dict(r) for r in (await conn.execute(query)).mappings()]
        for item in report:
            item["task_actual"] = int(item["task_actual"])
            # 상한과 같아도 거부되므로 +1. 작업은 누적 실측 위에 마지막 예약이 얹힌다.
            item["min_request_limit"] = item["max_call_reserved"] + 1
            item["min_task_limit"] = item["task_actual"] + item["max_call_reserved"] + 1
        return report

    # ── 예약 판정 ────────────────────────────────────────────────────────────

    async def _reserve(
        self, conn: AsyncConnection, req: LLMRequest, spec: ModelSpec, fallback_used: bool
    ) -> Reservation | LLMGatewayError:
        policies = await self._lock_policies(conn)
        await self._expire_stale(conn, policies)

        if error := self._calibration_error(req, policies):
            return error

        reservation = Reservation(
            uuid.uuid4(), upper_bound_input_tokens(req), req.max_output_tokens
        )
        need = Usage(
            reservation.input_tokens + reservation.output_tokens,
            spec.cost(reservation.input_tokens, reservation.output_tokens),
        )

        async def report(policy: Policy, reason: str) -> BudgetReport:
            return await self._report(conn, policy, req.task_id, req.step_name, need.tokens, reason)

        # 전역 잠금과 실제 누적 100% 를 가장 먼저 본다.
        gates = [policies[s] for s in PERIOD_SCOPES]
        if req.is_demo:
            gates.append(policies["demo_temp"])
        for policy in gates:
            if policy.locked:
                return BudgetHardStopError(await report(policy, policy.locked_reason or "locked"))
            actual = await self._actual(conn, policy)
            if policy.ratio(actual) >= 1 and policy.override <= 0:
                stop = await report(policy, "limit_reached")
                await self._lock_policy(conn, policy, stop)
                return BudgetHardStopError(stop)

        if req.purpose is Purpose.SMOKE and await self._smoke_calls(conn, req) >= SMOKE_MAX_CALLS:
            return SmokeLimitError(f"스모크는 작업당 {SMOKE_MAX_CALLS}회까지입니다")

        request_policy = policies["request"]
        if not request_policy.fits(Usage(0, Decimal(0)), need):
            return RequestBudgetExceededError(await report(request_policy, "request_limit"))

        task_policy = policies[req.task_scope.value]
        task_actual = await self._actual(conn, task_policy, req.task_id)
        task_reserved = await self._reserved(conn, task_policy.scope, req.task_id)
        if not task_policy.fits(task_actual, task_reserved + need):
            return TaskBudgetExceededError(await report(task_policy, "task_limit"))

        for policy in gates:
            actual = await self._actual(conn, policy)
            reserved = await self._reserved(conn, policy.scope, None)
            if not policy.fits(actual, reserved + need):
                return BudgetInsufficientForRequestError(
                    await report(policy, "reservation_would_reach_limit")
                )

        await conn.execute(
            insert(TokenReservation).values(
                id=reservation.id,
                policy_scope=req.task_scope.value,
                task_id=req.task_id,
                purpose=req.purpose.value,
                provider=spec.provider,
                model=spec.model,
                reserved_input_tokens=reservation.input_tokens,
                reserved_output_tokens=reservation.output_tokens,
                reserved_cost_usd=need.cost,
                fallback_used=fallback_used,
                user_id=req.user_id,
                created_at=self._clock(),
            )
        )
        return reservation

    @staticmethod
    def _calibration_error(
        req: LLMRequest, policies: dict[str, Policy]
    ) -> CalibrationRequiredError | None:
        if req.is_demo:
            if not policies["demo_temp"].has_cap:
                return CalibrationRequiredError("시연·스모크 전에 demo_temp 상한을 설정해야 합니다")
            return None
        missing = [
            s
            for s in ("request", req.task_scope.value, *PERIOD_SCOPES)
            if not (policies[s].calibrated and policies[s].has_cap)
        ]
        if missing:
            return CalibrationRequiredError(f"상한이 확정되지 않은 scope: {', '.join(missing)}")
        return None

    # ── 정산 ────────────────────────────────────────────────────────────────

    async def _close(
        self,
        reservation: Reservation,
        reservation_status: str,
        record_status: RecordStatus,
        input_tokens: int,
        output_tokens: int,
        cost: Decimal,
    ) -> bool:
        async with self._engine.begin() as conn:
            policies = await self._lock_policies(conn)
            row = (
                (
                    await conn.execute(
                        update(TokenReservation)
                        .where(
                            TokenReservation.id == reservation.id,
                            TokenReservation.status == "reserved",
                        )
                        .values(status=reservation_status, settled_at=self._clock())
                        .returning(*TokenReservation.__table__.c)
                    )
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                logger.warning(
                    "이미 종료된 예약의 늦은 정산을 무시합니다 (reservation=%s, tokens=%d)",
                    reservation.id,
                    input_tokens + output_tokens,
                )
                return False
            await self._post_usage(
                conn, policies, dict(row), record_status, input_tokens, output_tokens, cost
            )
            return True

    async def _expire_stale(self, conn: AsyncConnection, policies: dict[str, Policy]) -> int:
        old = TokenReservation.created_at < self._clock() - self._ttl
        return await self._expire(conn, policies, old)

    async def _expire(
        self, conn: AsyncConnection, policies: dict[str, Policy], target: ColumnElement[bool]
    ) -> int:
        rows = (
            (
                await conn.execute(
                    update(TokenReservation)
                    .where(TokenReservation.status == "reserved", target)
                    .values(status="expired_estimated", settled_at=self._clock())
                    .returning(*TokenReservation.__table__.c)
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            logger.warning(
                "고아 예약을 최악 추정치로 원장에 기록합니다 (reservation=%s, task=%s)",
                row["id"],
                row["task_id"],
            )
            await self._post_usage(
                conn,
                policies,
                dict(row),
                "expired_estimated",
                row["reserved_input_tokens"],
                row["reserved_output_tokens"],
                row["reserved_cost_usd"],
            )
        return len(rows)

    async def _post_usage(
        self,
        conn: AsyncConnection,
        policies: dict[str, Policy],
        row: dict[str, Any],
        record_status: RecordStatus,
        input_tokens: int,
        output_tokens: int,
        cost: Decimal,
    ) -> None:
        """원장 INSERT + override 차감 + 80% 경고 + 100% 잠금."""
        added = Usage(input_tokens + output_tokens, cost)
        scopes = [*PERIOD_SCOPES, *(["demo_temp"] if row["purpose"] in _DEMO_VALUES else [])]
        before = {s: await self._actual(conn, policies[s]) for s in scopes}
        await conn.execute(
            insert(TokenUsageLedger).values(
                reservation_id=row["id"],
                task_id=row["task_id"],
                purpose=row["purpose"],
                provider=row["provider"],
                model=row["model"],
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                estimated_cost_usd=cost,
                record_status=record_status,
                fallback_used=row["fallback_used"],
                user_id=row["user_id"],
                created_at=self._clock(),
            )
        )
        for scope in scopes:
            policy = policies[scope]
            old_ratio = policy.ratio(before[scope])
            new_ratio = policy.ratio(before[scope] + added)
            if old_ratio < WARNING_RATIO <= new_ratio:
                await write_audit(
                    conn,
                    "TOKEN_WARNING_80",
                    actor_role="system",
                    target_type="budget_policy",
                    target_id=scope,
                    detail={"ratio": f"{new_ratio:.4f}", "task_id": row["task_id"]},
                )
            if new_ratio < 1:
                continue
            if policy.override > 0:
                over = policy.over_limit_tokens(before[scope], added)
                policy.override = max(0, policy.override - over)
                await conn.execute(
                    update(BudgetPolicy)
                    .where(BudgetPolicy.scope == scope)
                    .values(one_time_override_tokens=policy.override, updated_at=self._clock())
                )
            if policy.override <= 0 and not policy.locked:
                report = await self._report(
                    conn, policy, row["task_id"], "post_settlement", 0, "limit_reached"
                )
                await self._lock_policy(conn, policy, report)

    # ── 조회·잠금 도우미 ─────────────────────────────────────────────────────

    def _effective_override(self, row: Any) -> int:
        """지난 기간·지난 시연 구간에 부여한 허용량은 0 으로 본다."""
        granted_at = row["override_granted_at"]
        if granted_at is None:
            return 0
        if row["scope"] in PERIOD_SCOPES:
            start = self._period_start(row["scope"])
        else:
            start = row["window_started_at"]
        return 0 if start is not None and granted_at < start else row["one_time_override_tokens"]

    def _to_policy(self, row: Any) -> Policy:
        return Policy(
            scope=row["scope"],
            max_tokens=row["max_tokens"],
            max_cost_usd=row["max_cost_usd"],
            override=self._effective_override(row),
            locked=row["hard_stop_locked"],
            locked_reason=row["locked_reason"],
            calibrated=row["calibration_status"] == "calibrated",
            window_started_at=row["window_started_at"],
        )

    async def _lock_policies(self, conn: AsyncConnection) -> dict[str, Policy]:
        rows = (
            await conn.execute(
                select(BudgetPolicy.__table__).order_by(BudgetPolicy.scope).with_for_update()
            )
        ).mappings()
        policies = {r["scope"]: self._to_policy(r) for r in rows}
        if missing := ALL_SCOPES - policies.keys():
            raise CalibrationRequiredError(
                f"예산 정책이 없습니다: {', '.join(sorted(missing))} (budget seed 필요)"
            )
        return policies

    async def _lock_policy(
        self, conn: AsyncConnection, policy: Policy, report: BudgetReport, *, force: bool = False
    ) -> None:
        if policy.locked and not force:
            return
        policy.locked, policy.locked_reason = True, report.reason
        await conn.execute(
            update(BudgetPolicy)
            .where(BudgetPolicy.scope == policy.scope)
            .values(hard_stop_locked=True, locked_reason=report.reason, updated_at=self._clock())
        )
        await write_audit(
            conn,
            "TOKEN_HARD_STOP_TRIGGERED",
            actor_role="system",
            target_type="budget_policy",
            target_id=policy.scope,
            detail=report.as_json(),
        )

    def _period_start(self, scope: str) -> datetime:
        local = self._clock().astimezone(self._tz)
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return start.replace(day=1) if scope == "monthly" else start

    async def _actual(
        self, conn: AsyncConnection, policy: Policy, task_id: str | None = None
    ) -> Usage:
        """정산된 누적(추정 기록 포함). task_id 가 있으면 작업 단위."""
        where: ColumnElement[bool]
        if policy.scope in PERIOD_SCOPES:
            where = TokenUsageLedger.created_at >= self._period_start(policy.scope)
        elif policy.scope == "demo_temp":
            where = TokenUsageLedger.purpose.in_(_DEMO_VALUES)
            if policy.window_started_at is not None:
                where &= TokenUsageLedger.created_at >= policy.window_started_at
        else:
            where = TokenUsageLedger.task_id == task_id
        tokens = func.sum(TokenUsageLedger.input_tokens + TokenUsageLedger.output_tokens)
        row = (
            await conn.execute(
                select(
                    func.coalesce(tokens, 0),
                    func.coalesce(func.sum(TokenUsageLedger.estimated_cost_usd), 0),
                ).where(where)
            )
        ).one()
        return Usage(int(row[0]), Decimal(row[1]))

    async def _reserved(self, conn: AsyncConnection, scope: str, task_id: str | None) -> Usage:
        """열린 예약. 기간 경계를 넘긴 예약도 포함한다(정산은 새 기간에 잡히므로)."""
        where = [TokenReservation.status == "reserved"]
        if scope == "demo_temp":
            where.append(TokenReservation.purpose.in_(_DEMO_VALUES))
        elif scope not in PERIOD_SCOPES:
            where.append(TokenReservation.task_id == task_id)
        tokens = func.sum(
            TokenReservation.reserved_input_tokens + TokenReservation.reserved_output_tokens
        )
        row = (
            await conn.execute(
                select(
                    func.coalesce(tokens, 0),
                    func.coalesce(func.sum(TokenReservation.reserved_cost_usd), 0),
                ).where(*where)
            )
        ).one()
        return Usage(int(row[0]), Decimal(row[1]))

    async def _smoke_calls(self, conn: AsyncConnection, req: LLMRequest) -> int:
        return (
            await conn.scalar(
                select(func.count())
                .select_from(TokenReservation)
                .where(
                    TokenReservation.task_id == req.task_id,
                    TokenReservation.purpose == Purpose.SMOKE.value,
                )
            )
        ) or 0

    async def _report(
        self,
        conn: AsyncConnection,
        policy: Policy,
        task_id: str,
        step: str,
        requested_tokens: int,
        reason: str,
    ) -> BudgetReport:
        if policy.scope == "request":
            actual = reserved = Usage(0, Decimal(0))
        else:
            actual = await self._actual(conn, policy, task_id)
            reserved = await self._reserved(conn, policy.scope, task_id)
        return BudgetReport(
            exceeded_scope=policy.scope,
            task_id=task_id,
            stopped_at_step=step,
            consumed_tokens=actual.tokens,
            estimated_cost_usd=actual.cost,
            reserved_tokens=reserved.tokens,
            requested_tokens=requested_tokens,
            max_tokens=policy.max_tokens,
            max_cost_usd=policy.max_cost_usd,
            reason=reason,
        )
