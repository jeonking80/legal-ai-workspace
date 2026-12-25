from __future__ import annotations


class AppError(Exception):
    """API 경계에서 code/http_status 로 변환되는 업무 오류. 메시지에 원문 PII 를 담지 않는다."""

    code = "APP_ERROR"
    http_status = 400
