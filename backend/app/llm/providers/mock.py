from __future__ import annotations

import json
from pathlib import Path

from app.llm.errors import ReplayFixtureMissingError
from app.llm.types import LLMRequest, ProviderResponse


class MockResponder:
    """mock 모드의 결정적 응답. 토큰·원장·실응답 캐시를 건드리지 않는다."""

    def respond(self, req: LLMRequest) -> ProviderResponse:
        body = {"mock": True, "step": req.step_name, "prompt_version": req.prompt_version}
        return ProviderResponse(
            text=json.dumps(body, ensure_ascii=False),
            stop_reason="end_turn",
            input_tokens=0,
            output_tokens=0,
        )


class ReplayResponder:
    """evals/replay_fixtures/{cache_key}.json 녹화 응답. 없으면 실호출로 넘어가지 않고 실패한다."""

    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def respond(self, key: str) -> ProviderResponse:
        path = self._dir / f"{key}.json"
        if not path.is_file():
            raise ReplayFixtureMissingError(f"녹화 응답이 없습니다: {key}")
        return ProviderResponse.model_validate_json(path.read_text(encoding="utf-8"))
