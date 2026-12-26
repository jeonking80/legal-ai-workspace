from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Coroutine, Mapping
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.llm.cache import ResponseCache, cache_key
from app.llm.catalog import ModelCatalog, ModelSpec
from app.llm.circuit_breaker import BudgetCircuitBreaker, Reservation
from app.llm.error_classifier import ErrorClass, classify
from app.llm.errors import (
    LiveLLMDisabledError,
    ModelNotVerifiedError,
    PiiLeakBlockedError,
    ProviderError,
)
from app.llm.providers.base import LLMProvider
from app.llm.providers.mock import MockResponder, ReplayResponder
from app.llm.types import LLMRequest, LLMResult, ProviderResponse
from app.pii.patterns import scan_kinds

logger = logging.getLogger(__name__)
_UUID = re.compile(r"(?<![0-9a-f-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f-])")


async def _uninterrupted[T](coro: Coroutine[Any, Any, T]) -> T:
    """호출자가 취소돼도 정산을 끝까지 수행한 뒤 취소를 전파한다."""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class LLMGateway:
    """모든 LLM 호출의 유일한 진입점."""

    def __init__(
        self,
        *,
        settings: Settings,
        catalog: ModelCatalog,
        breaker: BudgetCircuitBreaker,
        cache: ResponseCache,
        providers: Mapping[str, LLMProvider],
        pii_scanner: Callable[[str], set[str]] = scan_kinds,
    ) -> None:
        self._settings = settings
        self._catalog = catalog
        self._breaker = breaker
        self._cache = cache
        self._providers = providers
        self._scan = pii_scanner
        self._mock = MockResponder()
        self._replay = ReplayResponder(settings.replay_dir)

    async def complete(self, req: LLMRequest) -> LLMResult:
        # 1. PII 최종 차단
        texts = [req.system, *(m.content for m in req.messages)]
        kinds = {kind for text in texts for kind in self._found(text)}
        if kinds:
            raise PiiLeakBlockedError(kinds)

        primary, fallback = self._catalog.route(req.tier)

        # mock/replay 는 실응답 캐시·예산 원장을 읽지도 쓰지도 않는다.
        if self._settings.llm_mode == "mock":
            return self._result(self._mock.respond(req), primary, source="mock")
        if self._settings.llm_mode == "replay":
            key = cache_key(req, primary)
            return self._result(self._replay.respond(key), primary, source="replay")

        # 2. 실응답 캐시
        if not req.bypass_cache_read:
            cached = await self._cache.get(cache_key(req, primary))
            if cached is not None:
                await self._breaker.record_cache_hit(req, primary)
                return self._result(cached, primary, source="cache")

        # 3~6. 게이트 → 예약 → 호출 → 정산
        try:
            return await self._call(req, primary, fallback_used=False)
        except ProviderError as err:
            if classify(err) is not ErrorClass.TRANSIENT or not req.fallback_allowed:
                raise
            if fallback is None or not self._usable(fallback):
                raise
            logger.warning("1순위 장애로 폴백합니다 (%s → %s)", primary.model, fallback.model)
            return await self._call(req, fallback, fallback_used=True)

    def _usable(self, spec: ModelSpec) -> bool:
        return spec.verified and spec.provider in self._providers

    def _provider(self, spec: ModelSpec) -> LLMProvider:
        provider = self._providers.get(spec.provider)
        if provider is None or (provider.is_live and not self._settings.allow_live_llm):
            raise LiveLLMDisabledError("ALLOW_LIVE_LLM=true 가 아니므로 실호출을 차단했습니다")
        if not spec.verified:
            raise ModelNotVerifiedError(f"모델 ID·단가 미확인: {spec.model}")
        return provider

    async def _call(self, req: LLMRequest, spec: ModelSpec, *, fallback_used: bool) -> LLMResult:
        provider = self._provider(spec)
        reservation = await self._breaker.reserve(req, spec, fallback_used=fallback_used)
        response = await self._invoke(provider, req, spec, reservation)
        await _uninterrupted(
            self._breaker.settle(reservation, spec, response.input_tokens, response.output_tokens)
        )
        result = self._result(response, spec, source="live", fallback_used=fallback_used)
        # 캐시는 1순위 모델 키로만 읽으므로 폴백 응답은 저장하지 않는다.
        if not fallback_used and result.is_complete and not self._found(response.text):
            await self._cache.put(cache_key(req, spec), spec, response)
        return result

    def _found(self, text: str) -> set[str]:
        """근거 ID(UUID)의 숫자가 전화번호처럼 보여 정상 요청이 막히지 않게 ID 는 빼고 찾는다."""
        return self._scan(_UUID.sub(" ", text))

    async def _invoke(
        self, provider: LLMProvider, req: LLMRequest, spec: ModelSpec, reservation: Reservation
    ) -> ProviderResponse:
        timeout = self._settings.llm_request_timeout_seconds
        try:
            # SDK 의 timeout 은 읽기 간격 기준일 수 있어 벽시계 제한을 따로 건다.
            async with asyncio.timeout(timeout):
                return await provider.generate(req, spec, timeout)
        except ProviderError as err:
            if classify(err) is ErrorClass.HARD_STOP:
                raise await _uninterrupted(
                    self._breaker.hard_stop_for_provider(reservation, req, spec.provider)
                ) from err
            if err.maybe_billed:
                await _uninterrupted(self._breaker.settle_estimated(reservation, spec))
            else:
                await _uninterrupted(self._breaker.release(reservation))
            raise
        except TimeoutError as err:
            await _uninterrupted(self._breaker.settle_estimated(reservation, spec))
            raise ProviderError(spec.provider, "", error_type="Timeout", maybe_billed=True) from err
        except BaseException:
            # 취소·예상 못 한 예외: 과금 여부를 모르므로 추정치를 남긴다.
            await _uninterrupted(self._breaker.settle_estimated(reservation, spec))
            raise

    @staticmethod
    def _result(
        resp: ProviderResponse, spec: ModelSpec, *, source: Any, fallback_used: bool = False
    ) -> LLMResult:
        return LLMResult(
            text=resp.text,
            stop_reason=resp.stop_reason,
            provider=spec.provider,
            model=spec.model,
            input_tokens=resp.input_tokens,
            output_tokens=resp.output_tokens,
            estimated_cost_usd=(
                spec.cost(resp.input_tokens, resp.output_tokens) if source == "live" else 0
            ),
            cache_hit=source == "cache",
            fallback_used=fallback_used,
            source=source,
        )


def build_gateway(settings: Settings, engine: AsyncEngine) -> LLMGateway:
    """실호출이 허용되지 않으면 공급자 클라이언트를 아예 만들지 않는다."""
    providers: dict[str, LLMProvider] = {}
    if settings.llm_mode == "live" and settings.allow_live_llm:
        from app.llm.providers.claude import ClaudeProvider
        from app.llm.providers.gemini import GeminiProvider

        key = settings.anthropic_api_key
        providers["claude"] = ClaudeProvider(key.get_secret_value() if key else None)
        if settings.gemini_api_key:
            providers["gemini"] = GeminiProvider(settings.gemini_api_key.get_secret_value())
    return LLMGateway(
        settings=settings,
        catalog=ModelCatalog.load(settings.config_dir / "models.yaml"),
        breaker=BudgetCircuitBreaker(
            engine, tz=settings.tz, ttl_seconds=settings.reservation_ttl_seconds
        ),
        cache=ResponseCache(engine),
        providers=providers,
    )
