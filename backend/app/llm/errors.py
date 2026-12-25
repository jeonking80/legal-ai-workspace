from __future__ import annotations

from dataclasses import asdict, dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class BudgetReport:
    """중단 보고: 소비량·초과 항목·중단 지점."""

    exceeded_scope: str
    task_id: str
    stopped_at_step: str
    consumed_tokens: int
    estimated_cost_usd: Decimal
    reserved_tokens: int
    requested_tokens: int
    max_tokens: int | None
    max_cost_usd: Decimal | None
    reason: str

    def as_json(self) -> dict[str, Any]:
        return {k: str(v) if isinstance(v, Decimal) else v for k, v in asdict(self).items()}


class LLMGatewayError(Exception):
    code = "LLM_ERROR"
    http_status = 502


class PiiLeakBlockedError(LLMGatewayError):
    """메시지에는 탐지 유형만 담고 원문은 절대 담지 않는다."""

    code = "PII_LEAK_BLOCKED"
    http_status = 422

    def __init__(self, kinds: set[str]) -> None:
        self.kinds = sorted(kinds)
        super().__init__(f"마스킹되지 않은 개인정보 유형: {', '.join(self.kinds)}")


class LiveLLMDisabledError(LLMGatewayError):
    code = "LIVE_LLM_DISABLED"
    http_status = 503


class ReplayFixtureMissingError(LLMGatewayError):
    code = "REPLAY_FIXTURE_MISSING"
    http_status = 500


class ModelNotVerifiedError(LLMGatewayError):
    code = "MODEL_NOT_VERIFIED"
    http_status = 503


class CalibrationRequiredError(LLMGatewayError):
    code = "CALIBRATION_REQUIRED"
    http_status = 503


class SmokeLimitError(LLMGatewayError):
    code = "SMOKE_LIMIT_EXCEEDED"
    http_status = 429


class BudgetError(LLMGatewayError):
    def __init__(self, report: BudgetReport) -> None:
        self.report = report
        super().__init__(
            f"{self.code}: scope={report.exceeded_scope} step={report.stopped_at_step} "
            f"consumed={report.consumed_tokens} requested={report.requested_tokens} "
            f"({report.reason})"
        )


class RequestBudgetExceededError(BudgetError):
    """요청 1건 상한 초과. 잠금 없음."""

    code = "REQUEST_BUDGET_EXCEEDED"
    http_status = 422


class TaskBudgetExceededError(BudgetError):
    """작업 단위 상한. 호출자는 PAUSED_BUDGET + resume_step 으로 전이한다. 전역 잠금 없음."""

    code = "TASK_BUDGET_EXCEEDED"
    http_status = 429


class BudgetInsufficientForRequestError(BudgetError):
    """예약분을 더하면 기간 상한에 닿는 경우. 해당 요청만 거부하고 잠그지 않는다."""

    code = "BUDGET_INSUFFICIENT_FOR_REQUEST"
    http_status = 429


class BudgetHardStopError(BudgetError):
    code = "BUDGET_HARD_STOP"
    http_status = 429


class ProviderError(LLMGatewayError):
    """공급자 SDK 예외를 정규화한 것. SDK 타입은 providers/ 밖으로 새지 않는다."""

    code = "PROVIDER_ERROR"

    def __init__(
        self,
        provider: str,
        message: str,
        *,
        status: int | None = None,
        error_type: str | None = None,
        error_code: str | None = None,
        maybe_billed: bool = False,
    ) -> None:
        self.provider = provider
        self.status = status
        self.error_type = error_type
        self.error_code = error_code
        # 요청이 공급자에 도달해 과금됐을 수 있으면 True → 예약 추정치를 원장에 남긴다.
        self.maybe_billed = maybe_billed
        self.provider_message = message
        super().__init__(f"{provider} 호출 실패 (status={status}, type={error_type})")
