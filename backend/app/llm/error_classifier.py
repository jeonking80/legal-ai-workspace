from __future__ import annotations

from enum import StrEnum

from app.llm.errors import ProviderError


class ErrorClass(StrEnum):
    HARD_STOP = "hard_stop"  # 지출 한도·결제: 전역 잠금, 폴백·재시도 금지
    FATAL = "fatal"  # 인증·요청 오류: 폴백 금지, 잠금 없음
    TRANSIENT = "transient"  # 일시 장애: allow_fallback 일 때만 폴백


# Claude 의 사용자 설정 지출 한도 400 과 잔액 부족 400 에는 error_code 가 문서화되어 있지 않아
# 메시지로만 구분된다. 문구가 바뀌면 FATAL 로 떨어지며, 이 경우에도 폴백은 일어나지 않는다.
_CLAUDE_SPEND_400 = ("api usage limits", "credit balance is too low")
_GEMINI_SPEND = ("spending cap", "spend cap", "spending limit", "spend limit")


def classify(err: ProviderError) -> ErrorClass:
    message = err.provider_message.lower()
    if err.status == 402:
        return ErrorClass.HARD_STOP
    if err.provider == "claude":
        if err.error_code == "enforced_spend_limit_reached" or err.error_type == "billing_error":
            return ErrorClass.HARD_STOP
        if err.status == 400 and any(s in message for s in _CLAUDE_SPEND_400):
            return ErrorClass.HARD_STOP
    if err.provider == "gemini":
        if err.error_code == "BILLING_DISABLED" or any(s in message for s in _GEMINI_SPEND):
            return ErrorClass.HARD_STOP
    if err.status is None:  # 타임아웃·연결 오류
        return ErrorClass.TRANSIENT
    if err.status == 429 or err.status >= 500:
        return ErrorClass.TRANSIENT
    return ErrorClass.FATAL
