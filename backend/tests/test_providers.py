"""실제 SDK 를 로컬(127.0.0.1) 가짜 서버에 붙여 요청 형식·오류 변환·재시도 금지를 확인한다."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from app.llm.error_classifier import ErrorClass, classify
from app.llm.errors import ProviderError
from app.llm.providers.claude import ClaudeProvider
from app.llm.providers.gemini import GeminiProvider
from tests.helpers import CLAUDE, GEMINI, request


class FakeApi:
    def __init__(self) -> None:
        self.status, self.body = 200, {}
        self.requests: list[dict[str, Any]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                api.requests.append(json.loads(raw))
                data = json.dumps(api.body).encode()
                self.send_response(api.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None: ...

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def api() -> Iterator[FakeApi]:
    fake = FakeApi()
    threading.Thread(target=fake.server.serve_forever, args=(0.01,), daemon=True).start()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def claude_error(type_: str, message: str = "m", code: str | None = None) -> dict[str, Any]:
    error: dict[str, Any] = {"type": type_, "message": message}
    if code:
        error["details"] = {"error_code": code}
    return {"type": "error", "error": error}


def gemini_error(code: int, status: str, message: str = "m", reason: str | None = None) -> Any:
    details = [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason}]
    return {
        "error": {
            "code": code,
            "status": status,
            "message": message,
            "details": details if reason else [],
        }
    }


async def test_claude_request_and_usage(api: FakeApi) -> None:
    api.body = {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-test",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "x"},
            {"type": "text", "text": '{"a":1}'},
        ],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 10,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 2,
            "output_tokens": 7,
        },
    }
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    spec = CLAUDE.model_copy(update={"effort": "medium"})
    resp = await ClaudeProvider("k", api.url).generate(request(response_schema=schema), spec, 5)
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ('{"a":1}', 15, 7)
    sent = api.requests[0]
    assert sent["output_config"] == {
        "effort": "medium",
        "format": {"type": "json_schema", "schema": schema},
    }
    assert sent["max_tokens"] == 998 and "temperature" not in sent


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (429, claude_error("rate_limit_error", code="enforced_spend_limit_reached"), "hard_stop"),
        (
            400,
            claude_error(
                "invalid_request_error",
                "You have reached your specified workspace API usage limits.",
            ),
            "hard_stop",
        ),
        (
            400,
            claude_error("invalid_request_error", "Your credit balance is too low to access"),
            "hard_stop",
        ),
        (402, claude_error("billing_error"), "hard_stop"),
        (429, claude_error("rate_limit_error"), "transient"),
        (500, claude_error("api_error"), "transient"),
        (500, claude_error("timeout_error"), "transient"),
        (502, claude_error("api_error"), "transient"),
        (503, claude_error("api_error"), "transient"),
        (504, claude_error("timeout_error"), "transient"),
        (529, claude_error("overloaded_error"), "transient"),
        (400, claude_error("invalid_request_error", "bad schema"), "fatal"),
        (401, claude_error("authentication_error"), "fatal"),
        (403, claude_error("permission_error"), "fatal"),
        (404, claude_error("not_found_error"), "fatal"),
    ],
)
async def test_claude_errors(api: FakeApi, status: int, body: Any, expected: str) -> None:
    api.status, api.body = status, body
    with pytest.raises(ProviderError) as err:
        await ClaudeProvider("k", api.url).generate(request(), CLAUDE, 5)
    assert classify(err.value) == ErrorClass(expected)
    assert err.value.maybe_billed is (body["error"]["type"] == "timeout_error")
    assert len(api.requests) == 1, "SDK 자체 재시도가 꺼져 있어야 한다"


async def test_connection_failure_is_maybe_billed(api: FakeApi) -> None:
    api.server.shutdown()
    api.server.server_close()
    for provider, spec in (
        (ClaudeProvider("k", api.url), CLAUDE),
        (GeminiProvider("k", api.url), GEMINI),
    ):
        with pytest.raises(ProviderError) as err:
            await provider.generate(request(), spec, 5)
        assert err.value.maybe_billed and classify(err.value) is ErrorClass.TRANSIENT


async def test_gemini_request_and_usage(api: FakeApi) -> None:
    api.body = {
        "candidates": [
            {
                "finishReason": "STOP",
                "content": {
                    "role": "model",
                    "parts": [{"text": "생각", "thought": True}, {"text": "답"}],
                },
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 5,
            "thoughtsTokenCount": 20,
        },
    }
    resp = await GeminiProvider("k", api.url).generate(request(), GEMINI, 5)
    assert (resp.text, resp.input_tokens, resp.output_tokens) == ("답", 10, 25)
    assert api.requests[0]["generationConfig"]["maxOutputTokens"] == 998


async def test_gemini_missing_usage_is_not_free(api: FakeApi) -> None:
    api.body = {"candidates": []}
    with pytest.raises(ProviderError) as err:
        await GeminiProvider("k", api.url).generate(request(), GEMINI, 5)
    assert err.value.maybe_billed


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, gemini_error(403, "PERMISSION_DENIED", reason="BILLING_DISABLED"), "hard_stop"),
        (
            429,
            gemini_error(429, "RESOURCE_EXHAUSTED", "project exceeded its monthly spending cap"),
            "hard_stop",
        ),
        (429, gemini_error(429, "RESOURCE_EXHAUSTED"), "transient"),
        (503, gemini_error(503, "UNAVAILABLE"), "transient"),
        (400, gemini_error(400, "INVALID_ARGUMENT"), "fatal"),
        (403, gemini_error(403, "PERMISSION_DENIED"), "fatal"),
    ],
)
async def test_gemini_errors(api: FakeApi, status: int, body: Any, expected: str) -> None:
    api.status, api.body = status, body
    with pytest.raises(ProviderError) as err:
        await GeminiProvider("k", api.url).generate(request(), GEMINI, 5)
    assert classify(err.value) == ErrorClass(expected)
    assert len(api.requests) == 1
