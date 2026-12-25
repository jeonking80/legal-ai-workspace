from __future__ import annotations

from typing import ClassVar

import anthropic
from anthropic.types import MessageParam, OutputConfigParam

from app.llm.catalog import ModelSpec
from app.llm.errors import ProviderError
from app.llm.types import LLMRequest, ProviderResponse


class ClaudeProvider:
    is_live: ClassVar[bool] = True

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        # max_retries=0: SDK 재시도는 예약 밖에서 토큰을 더 쓰므로 끈다.
        self._client = anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url, max_retries=0)

    async def generate(
        self, req: LLMRequest, spec: ModelSpec, timeout_seconds: float
    ) -> ProviderResponse:
        output_config = OutputConfigParam()
        if spec.effort is not None:
            output_config["effort"] = spec.effort
        if req.response_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": req.response_schema}
        messages: list[MessageParam] = [
            {"role": "user", "content": m.content}
            if m.role == "user"
            else {"role": "assistant", "content": m.content}
            for m in req.messages
        ]
        try:
            msg = await self._client.messages.create(
                model=spec.model,
                max_tokens=req.max_output_tokens,
                system=req.system,
                messages=messages,
                output_config=output_config,
                thinking={"type": "adaptive"},
                timeout=timeout_seconds,
            )
        except anthropic.APIStatusError as e:
            raise ProviderError(
                "claude",
                e.api_message or "",
                status=e.status_code,
                error_type=e.type,
                error_code=e.error_code,
                # 504 외에 500 등으로도 timeout_error 가 올 수 있다(공식 오류 문서).
                maybe_billed=e.status_code == 504 or e.type == "timeout_error",
            ) from e
        except anthropic.APIConnectionError as e:  # APITimeoutError 포함
            raise ProviderError("claude", "", error_type=type(e).__name__, maybe_billed=True) from e

        usage = msg.usage
        return ProviderResponse(
            text="".join(b.text for b in msg.content if b.type == "text"),
            stop_reason=msg.stop_reason or "unknown",
            input_tokens=usage.input_tokens
            + (usage.cache_creation_input_tokens or 0)
            + (usage.cache_read_input_tokens or 0),
            output_tokens=usage.output_tokens,
        )
