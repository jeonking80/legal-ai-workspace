from __future__ import annotations

from typing import Any, ClassVar

import httpx2
from google import genai
from google.genai import errors, types

from app.llm.catalog import ModelSpec
from app.llm.errors import ProviderError
from app.llm.types import LLMRequest, ProviderResponse

_STOP = {"STOP": "end_turn", "MAX_TOKENS": "max_tokens"}


def _error_reason(details: Any) -> str | None:
    """google.rpc.ErrorInfo 의 reason(예: BILLING_DISABLED)."""
    error = details.get("error") if isinstance(details, dict) else None
    items = error.get("details") if isinstance(error, dict) else None
    for item in items if isinstance(items, list) else []:
        if isinstance(item, dict) and isinstance(item.get("reason"), str):
            return str(item["reason"])
    return None


class GeminiProvider:
    is_live: ClassVar[bool] = True

    def __init__(self, api_key: str, base_url: str | None = None) -> None:
        self._client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                base_url=base_url, retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )

    async def generate(
        self, req: LLMRequest, spec: ModelSpec, timeout_seconds: float
    ) -> ProviderResponse:
        config = types.GenerateContentConfig(
            system_instruction=req.system,
            max_output_tokens=req.max_output_tokens,
            response_mime_type="application/json" if req.response_schema else None,
            response_json_schema=req.response_schema,
            http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000)),
        )
        contents: list[Any] = [
            types.Content(
                role="user" if m.role == "user" else "model", parts=[types.Part(text=m.content)]
            )
            for m in req.messages
        ]
        try:
            resp = await self._client.aio.models.generate_content(
                model=spec.model, contents=contents, config=config
            )
        except errors.APIError as e:
            raise ProviderError(
                "gemini",
                e.message or "",
                status=e.code,
                error_type=e.status,
                error_code=_error_reason(e.details),
                maybe_billed=e.code == 504,
            ) from e
        except (httpx2.TransportError, OSError) as e:
            raise ProviderError("gemini", "", error_type=type(e).__name__, maybe_billed=True) from e

        usage = resp.usage_metadata
        if usage is None or usage.prompt_token_count is None:
            # 사용량을 모르면 0 으로 정산하지 않고 추정치를 남기게 한다.
            raise ProviderError("gemini", "usage 누락", status=502, maybe_billed=True)
        candidate = resp.candidates[0] if resp.candidates else None
        finish = candidate.finish_reason.name if candidate and candidate.finish_reason else None
        parts = (candidate.content.parts or []) if candidate and candidate.content else []
        return ProviderResponse(
            text="".join(p.text for p in parts if p.text and not p.thought),
            stop_reason=_STOP.get(finish or "", "refusal"),
            input_tokens=usage.prompt_token_count,
            output_tokens=(usage.candidates_token_count or 0) + (usage.thoughts_token_count or 0),
        )
