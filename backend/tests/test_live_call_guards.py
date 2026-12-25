"""실호출 0 강제 장치: 정적 import 검사, 네트워크 차단, ALLOW_LIVE_LLM 게이트."""

import ast
import os
import socket
from pathlib import Path

import httpx2
import pytest

from app.core.config import REPO_ROOT, Settings
from app.llm.errors import LiveLLMDisabledError, ModelNotVerifiedError, ReplayFixtureMissingError
from app.llm.gateway import build_gateway
from app.llm.providers.claude import ClaudeProvider
from app.llm.providers.gemini import GeminiProvider
from tests.conftest import OutboundBlockedError
from tests.helpers import CATALOG, StubProvider, gateway, request, rows, set_policies

APP = Path(__file__).resolve().parents[1] / "app"


def _imports(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            names |= {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if called in {"import_module", "__import__"}:
                names.add(str(node.args[0].value))
    return names


def _is_sdk(name: str) -> bool:
    return any(name == s or name.startswith(s + ".") for s in ("anthropic", "google.genai"))


def test_no_direct_llm_imports() -> None:
    allowed = APP / "llm" / "providers"
    offenders = [
        str(path.relative_to(APP))
        for path in APP.rglob("*.py")
        if allowed not in path.parents
        and any(_is_sdk(n) for n in _imports(ast.parse(path.read_text("utf-8"))))
    ]
    assert offenders == []


def test_provider_modules_are_used_only_by_gateway() -> None:
    allowed = {APP / "llm" / "gateway.py", *(APP / "llm" / "providers").rglob("*.py")}
    offenders = [
        str(path.relative_to(APP))
        for path in set(APP.rglob("*.py")) - allowed
        if any(
            n.startswith("app.llm.providers") for n in _imports(ast.parse(path.read_text("utf-8")))
        )
    ]
    assert offenders == []


def test_keys_in_dotenv_are_not_loaded_during_tests(tmp_path) -> None:
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=dummy\nGEMINI_API_KEY=dummy\n", "utf-8")
    settings = Settings(_env_file=env)
    assert settings.anthropic_api_key is None and settings.gemini_api_key is None


@pytest.mark.parametrize(
    "code",
    [
        "import anthropic",
        "from anthropic import AsyncAnthropic",
        "from google import genai",
        "import importlib; importlib.import_module('google.genai')",
    ],
)
def test_import_checker_detects_each_form(code: str) -> None:
    assert any(_is_sdk(n) for n in _imports(ast.parse(code)))


def test_outbound_network_is_blocked() -> None:
    assert not [k for k in os.environ if k.upper().endswith("_PROXY")]
    with pytest.raises(OutboundBlockedError):
        socket.create_connection(("api.anthropic.com", 443), timeout=1)
    with socket.socket() as s, pytest.raises(OutboundBlockedError):
        s.connect(("93.184.216.34", 443))


async def test_outbound_async_http_is_blocked() -> None:
    async with httpx2.AsyncClient() as client:
        with pytest.raises(OutboundBlockedError):
            await client.get("https://example.com")


@pytest.mark.parametrize("value", ["1", "yes", "on", "ture", "", "false", "True ", "TRUE"])
def test_allow_live_flag_accepts_only_true(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLOW_LIVE_LLM", value)
    assert Settings().allow_live_llm is (value.strip().lower() == "true")


def test_timeout_must_stay_below_reservation_ttl() -> None:
    with pytest.raises(ValueError, match="TTL"):
        Settings(llm_request_timeout_seconds=400, reservation_ttl_seconds=600)


def test_real_providers_are_marked_live() -> None:
    assert ClaudeProvider.is_live and GeminiProvider.is_live


async def test_live_mode_without_flag_is_rejected(owner, runtime) -> None:
    await set_policies(owner)
    with pytest.raises(LiveLLMDisabledError):
        await build_gateway(Settings(llm_mode="live"), runtime).complete(request())

    class LiveStub(StubProvider):
        is_live = True

    provider = LiveStub()
    with pytest.raises(LiveLLMDisabledError):
        await gateway(runtime, provider).complete(request())
    assert provider.calls == 0
    assert await rows(owner, "SELECT 1 FROM token_reservations") == []


async def test_unverified_model_is_rejected(owner, runtime) -> None:
    await set_policies(owner)
    catalog = CATALOG.model_copy(deep=True)
    catalog.models["c"] = catalog.models["c"].model_copy(update={"verified": False})
    provider = StubProvider()
    with pytest.raises(ModelNotVerifiedError):
        await gateway(runtime, provider, catalog=catalog).complete(request())
    assert provider.calls == 0


async def test_mock_and_replay_never_touch_live_cache_or_ledger(owner, runtime, tmp_path) -> None:
    result = await gateway(runtime, llm_mode="mock").complete(request())
    assert result.source == "mock"
    with pytest.raises(ReplayFixtureMissingError):
        await gateway(runtime, llm_mode="replay", replay_dir=tmp_path).complete(request())
    for table in ("llm_response_cache", "token_usage_ledger", "token_reservations"):
        assert await rows(owner, f"SELECT 1 FROM {table}") == []


async def test_replay_returns_recorded_fixture(runtime, tmp_path) -> None:
    from app.llm.cache import cache_key
    from tests.helpers import CLAUDE, OK

    (tmp_path / f"{cache_key(request(), CLAUDE)}.json").write_text(OK.model_dump_json(), "utf-8")
    result = await gateway(runtime, llm_mode="replay", replay_dir=tmp_path).complete(request())
    assert (result.source, result.text) == ("replay", OK.text)


def test_repo_config_loads() -> None:
    from app.llm.catalog import ModelCatalog

    catalog = ModelCatalog.load(REPO_ROOT / "config" / "models.yaml")
    assert catalog.route("main")[0].provider == "claude"
