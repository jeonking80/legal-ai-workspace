"""API 서버: uvicorn app.main:app (작업 프로세스 1개 — 검수 중 원본을 메모리에만 두기 때문)"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.formparsers import MultiPartParser

from app.admin.console import AdminConsole
from app.agents.drafts import DraftService
from app.agents.workflow import DraftWorkflowEngine
from app.api.admin import router as admin_router
from app.api.deps import Services
from app.api.evals import router as evals_router
from app.api.roi import router as roi_router
from app.api.routes import MAX_REQUEST_BYTES, router
from app.core.config import Settings
from app.core.errors import AppError
from app.eval.build import answer_runner, draft_runner
from app.eval.configs import ConfigConsole
from app.eval.console import EvalConsole
from app.eval.launcher import EvalLauncher, Runners
from app.ingestion.documents import DocumentService
from app.llm.circuit_breaker import BudgetCircuitBreaker
from app.llm.errors import BudgetError, LLMGatewayError
from app.llm.gateway import build_gateway
from app.pii.engine import load_ner
from app.pii.review_store import EphemeralReviewStore
from app.pii.rules import PiiEngines, PiiRuleConsole
from app.qa.service import QaService
from app.retrieval.config import RetrievalConfig
from app.retrieval.embedding import E5Embedding
from app.retrieval.indexer import Indexer
from app.retrieval.keywords import KeywordTokenizer
from app.retrieval.search import HybridRetriever
from app.roi.console import RoiConsole
from app.roi.work import WorkTimes

logger = logging.getLogger(__name__)
PURGE_INTERVAL_SECONDS = 60

# 기본값(1MB)을 넘는 업로드는 디스크 임시 파일에 쓰인다. 원본은 메모리에만 둔다.
MultiPartParser.spool_max_size = MAX_REQUEST_BYTES


async def _purge_loop(documents: DocumentService) -> None:
    while True:
        await asyncio.sleep(PURGE_INTERVAL_SECONDS)
        try:
            await documents.purge_expired()
        except Exception:
            logger.exception("임시 원본 청소 실패")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = Settings()
    engine = create_async_engine(settings.database_url)
    console = create_async_engine(settings.console_database_url)
    config = RetrievalConfig.load(settings.config_dir)
    embedder = await asyncio.to_thread(
        E5Embedding.from_config, config.embedding, settings.models_dir
    )
    tokenizer = await asyncio.to_thread(KeywordTokenizer)
    store = EphemeralReviewStore()
    indexer = Indexer(embedder, tokenizer)
    documents = DocumentService(engine, store, indexer)
    retriever = HybridRetriever(config, embedder, tokenizer)
    gateway = build_gateway(settings, engine)
    # 평가는 권한이 따로인 계정으로 돌린다. 예산 원장은 같은 표를 쓴다.
    eval_gateway = build_gateway(settings, console)
    runners: Runners = {
        "answers": answer_runner(console, settings, retriever, eval_gateway),
        "drafts": draft_runner(console, settings, retriever, indexer, eval_gateway),
    }
    console_breaker = BudgetCircuitBreaker(
        console, tz=settings.tz, ttl_seconds=settings.reservation_ttl_seconds
    )
    launcher = EvalLauncher(
        console,
        runners,
        console_breaker,
        settings.evals_dir,
        live=settings.llm_mode == "live" and settings.allow_live_llm,
    )
    pii = PiiEngines(
        engine, lambda: load_ner(settings.config_dir / "pii_model.yaml", settings.models_dir)
    )
    try:
        await launcher.recover()
    except (SQLAlchemyError, OSError):
        logger.exception("끊긴 평가를 정리하지 못했습니다")
    app.state.services = Services(
        settings=settings,
        engine=engine,
        breaker=BudgetCircuitBreaker(
            engine, tz=settings.tz, ttl_seconds=settings.reservation_ttl_seconds
        ),
        documents=documents,
        drafts=DraftService(engine, store),
        qa=QaService(engine, retriever, gateway),
        workflow=DraftWorkflowEngine(engine, retriever, gateway),
        evals=EvalConsole(console, engine, settings.evals_dir),
        configs=ConfigConsole(console, runners, settings.evals_dir, config.top_k),
        launcher=launcher,
        pii=pii,
        admin=AdminConsole(console, settings.tz),
        admin_breaker=console_breaker,
        pii_rules=PiiRuleConsole(console, pii.model, settings.evals_dir),
        work=WorkTimes(engine),
        roi=RoiConsole(console, settings.tz),
    )
    purge = asyncio.create_task(_purge_loop(documents))
    try:
        yield
    finally:
        purge.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await purge
        await launcher.close()
        await console.dispose()
        await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(title="리걸AI 워크스페이스", lifespan=lifespan)
    app.include_router(router)
    app.include_router(evals_router)
    app.include_router(admin_router)
    app.include_router(roi_router)

    @app.exception_handler(AppError)
    @app.exception_handler(LLMGatewayError)
    async def app_error(_: Request, err: Exception) -> JSONResponse:
        assert isinstance(err, AppError | LLMGatewayError)  # noqa: S101 - 등록한 예외만 온다
        body: dict[str, Any] = {"code": err.code, "message": str(err)}
        if isinstance(err, BudgetError):
            body |= {"report": err.report.as_json()}
        return JSONResponse(body, status_code=err.http_status)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, err: RequestValidationError) -> JSONResponse:
        # 기본 응답은 입력값을 되돌려 주므로(개인정보 포함 가능) 위치와 이유만 남긴다.
        errors = [{"loc": e["loc"], "msg": e["msg"]} for e in err.errors()]
        return JSONResponse(
            jsonable_encoder(
                {"code": "INVALID_REQUEST", "message": "요청 형식 오류", "errors": errors}
            ),
            status_code=422,
        )

    return app


app = create_app()
