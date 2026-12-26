"""LLMGateway 파이프라인: PII 차단, 캐시, 오류 분류, 폴백, 타임아웃·취소 정산."""

import asyncio

import pytest

from app.llm.errors import (
    BudgetHardStopError,
    BudgetInsufficientForRequestError,
    PiiLeakBlockedError,
    ProviderError,
)
from app.llm.types import Message, ProviderResponse, Purpose, TaskScope
from app.pii.patterns import scan_kinds
from tests.helpers import (
    OK,
    RESERVED,
    StubProvider,
    events,
    forever,
    gateway,
    policy,
    request,
    rows,
    set_policies,
)

SPEND_429 = ProviderError(
    "claude",
    "",
    status=429,
    error_type="rate_limit_error",
    error_code="enforced_spend_limit_reached",
)
OVERLOADED = ProviderError("claude", "", status=529, error_type="overloaded_error")
EVAL = {"purpose": Purpose.EVAL_REPEAT, "task_scope": TaskScope.EVAL_RUN}


@pytest.fixture(autouse=True)
async def _open_budget(owner) -> None:
    await set_policies(owner)


async def ledger(owner):
    return await rows(owner, "SELECT * FROM token_usage_ledger ORDER BY created_at")


async def reservations(owner):
    return [
        r["status"]
        for r in await rows(owner, "SELECT status FROM token_reservations ORDER BY created_at")
    ]


async def test_success_settles_actual_usage(owner, runtime) -> None:
    result = await gateway(runtime, StubProvider(OK)).complete(request())
    assert result.is_complete and result.source == "live"
    row = (await ledger(owner))[0]
    assert (row["input_tokens"], row["output_tokens"], row["record_status"]) == (100, 50, "actual")
    assert row["estimated_cost_usd"] == result.estimated_cost_usd
    assert await reservations(owner) == ["settled"]


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("주민번호 900101-1234567", "주민등록번호"),
        ("연락처 010-1234-5678", "전화번호"),
        ("+82 10 1234 5678", "전화번호"),
        ("02-123-4567", "전화번호"),
        ("hong@example.com", "이메일"),
        ("국민은행 123456-78-901234", "계좌번호"),
        ("4111 1111 1111 1111", "카드번호"),
    ],
)
async def test_pii_is_blocked_before_any_call(owner, runtime, text: str, kind: str) -> None:
    provider = StubProvider()
    with pytest.raises(PiiLeakBlockedError) as err:
        await gateway(runtime, provider).complete(
            request(messages=(Message(role="user", content=text),))
        )
    assert err.value.kinds == [kind] and text not in str(err.value)
    assert provider.calls == 0 and await reservations(owner) == []


async def test_legal_text_is_not_mistaken_for_pii(runtime) -> None:
    text = (
        "주택임대차보호법 제3조의2 제2항(2023. 7. 11. 시행) 보증금 100,000,000원, "
        "대법원 2020. 5. 21. 선고 2017다220744 판결, [인물A] 은 [계좌1] 로 송금"
    )
    await gateway(runtime, StubProvider()).complete(
        request(messages=(Message(role="user", content=text),))
    )


async def test_source_ids_are_not_mistaken_for_phone_numbers(runtime) -> None:
    source = '<source chunk_id="8d1e6b18-48c0-4261-a3d0-f0620087753c">'
    assert scan_kinds(source) == {"전화번호"}
    ask = gateway(runtime, StubProvider()).complete
    await ask(request(messages=(Message(role="user", content=source),)))
    for leak in ("010-1234-5678", "f0620087753c"):  # ID 옆이나 ID 가 아닌 곳의 번호는 막는다
        with pytest.raises(PiiLeakBlockedError):
            await ask(request(messages=(Message(role="user", content=f"{source} {leak}"),)))


async def test_cache_is_used_for_qa_but_never_read_for_eval(owner, runtime) -> None:
    provider = StubProvider()
    gw = gateway(runtime, provider)
    await gw.complete(request())
    cached = await gw.complete(request(task_id="task-2"))
    assert cached.cache_hit and provider.calls == 1
    assert (await ledger(owner))[-1]["cache_hit"]
    await gw.complete(request(**EVAL))
    await gw.complete(request(purpose=Purpose.CALIBRATION_DEMO))
    assert provider.calls == 3


@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "schema_enforcement_failed"])
async def test_incomplete_responses_are_billed_but_not_cached(owner, runtime, reason) -> None:
    provider = StubProvider(OK.model_copy(update={"stop_reason": reason}))
    result = await gateway(runtime, provider).complete(request())
    assert not result.is_complete
    assert len(await ledger(owner)) == 1
    assert await rows(owner, "SELECT 1 FROM llm_response_cache") == []


async def test_response_containing_pii_is_not_cached(owner, runtime) -> None:
    leaked = ProviderResponse(
        text="010-1234-5678", stop_reason="end_turn", input_tokens=1, output_tokens=1
    )
    await gateway(runtime, StubProvider(leaked)).complete(request())
    assert await rows(owner, "SELECT 1 FROM llm_response_cache") == []


async def test_spend_limit_hard_stops_without_fallback(owner, runtime) -> None:
    claude, gemini = StubProvider(SPEND_429), StubProvider()
    gw = gateway(runtime, claude, gemini)
    with pytest.raises(BudgetHardStopError) as err:
        await gw.complete(request(allow_fallback=True))
    assert err.value.report.reason == "provider_spend_limit:claude"
    assert (claude.calls, gemini.calls) == (1, 0)
    assert (await policy(owner, "monthly"))["hard_stop_locked"]
    assert await events(owner) == ["TOKEN_HARD_STOP_TRIGGERED"]
    assert await reservations(owner) == ["released"]
    with pytest.raises(BudgetHardStopError):
        await gw.complete(request(allow_fallback=True))
    assert (claude.calls, gemini.calls) == (1, 0)


async def test_transient_error_falls_back_with_separate_reservation(owner, runtime) -> None:
    claude, gemini = StubProvider(OVERLOADED), StubProvider()
    result = await gateway(runtime, claude, gemini).complete(request(allow_fallback=True))
    assert (result.provider, result.fallback_used) == ("gemini", True)
    assert await reservations(owner) == ["released", "settled"]
    row = (await ledger(owner))[0]
    assert (row["provider"], row["fallback_used"]) == ("gemini", True)


async def test_fallback_response_is_not_cached(owner, runtime) -> None:
    claude, gemini = StubProvider(OVERLOADED), StubProvider()
    gw = gateway(runtime, claude, gemini)
    await gw.complete(request(allow_fallback=True))
    assert await rows(owner, "SELECT 1 FROM llm_response_cache") == []
    again = await gw.complete(request(allow_fallback=True))
    assert (again.provider, again.cache_hit) == ("claude", False)


@pytest.mark.parametrize("overrides", [{}, {"allow_fallback": True, **EVAL}])
async def test_no_fallback_unless_allowed(runtime, overrides) -> None:
    gemini = StubProvider()
    with pytest.raises(ProviderError):
        await gateway(runtime, StubProvider(OVERLOADED), gemini).complete(request(**overrides))
    assert gemini.calls == 0


async def test_auth_error_fails_without_lock_or_fallback(owner, runtime) -> None:
    gemini = StubProvider()
    err = ProviderError("claude", "", status=401, error_type="authentication_error")
    with pytest.raises(ProviderError):
        await gateway(runtime, StubProvider(err), gemini).complete(request(allow_fallback=True))
    assert gemini.calls == 0 and await events(owner) == []


async def test_fallback_is_also_subject_to_budget(owner, runtime) -> None:
    """타임아웃 추정분이 쌓인 뒤 폴백 예약이 상한을 넘으면 폴백으로 우회할 수 없다."""
    await set_policies(owner, daily=RESERVED + 1)
    timeout = ProviderError("claude", "", error_type="APITimeoutError", maybe_billed=True)
    gemini = StubProvider()
    with pytest.raises(BudgetInsufficientForRequestError):
        await gateway(runtime, StubProvider(timeout), gemini).complete(request(allow_fallback=True))
    assert gemini.calls == 0


async def test_wall_clock_timeout_records_worst_case(owner, runtime) -> None:
    gw = gateway(runtime, StubProvider(forever), llm_request_timeout_seconds=0.05)
    with pytest.raises(ProviderError):
        await gw.complete(request())
    row = (await ledger(owner))[0]
    assert row["record_status"] == "timeout_estimated"
    assert row["input_tokens"] + row["output_tokens"] == RESERVED


async def test_client_cancellation_still_records_usage(owner, runtime) -> None:
    provider = StubProvider(forever)
    task = asyncio.create_task(gateway(runtime, provider).complete(request()))
    while provider.calls == 0:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r["record_status"] for r in await ledger(owner)] == ["timeout_estimated"]


async def test_unexpected_exception_is_not_treated_as_free(owner, runtime) -> None:
    with pytest.raises(KeyError):
        await gateway(runtime, StubProvider(KeyError("bug"))).complete(request())
    assert await reservations(owner) == ["timeout_estimated"]
