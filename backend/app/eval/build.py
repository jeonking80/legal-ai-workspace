"""실행기 조립. 명령줄과 API 서버가 함께 쓴다."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from app.eval.drafts import DraftEvalRunner
from app.eval.runner import EvalRunner
from app.llm.catalog import ModelCatalog, ModelSpec
from app.llm.gateway import LLMGateway
from app.qa.service import QaService
from app.retrieval.indexer import Indexer
from app.retrieval.search import HybridRetriever

Progress = Callable[[str], None]


def _quiet(_: str) -> None:
    pass


def answer_runner(
    engine: AsyncEngine,
    settings: Settings,
    retriever: HybridRetriever,
    gateway: LLMGateway,
    progress: Progress = _quiet,
) -> EvalRunner:
    spec, _ = ModelCatalog.load(settings.config_dir / "models.yaml").route("main")
    qa = QaService(engine, retriever, gateway)
    return EvalRunner(engine, qa, spec, settings.llm_mode, progress)


def draft_runner(
    engine: AsyncEngine,
    settings: Settings,
    retriever: HybridRetriever,
    indexer: Indexer,
    gateway: LLMGateway,
    progress: Progress = _quiet,
) -> DraftEvalRunner:
    catalog = ModelCatalog.load(settings.config_dir / "models.yaml")
    specs: dict[Literal["main", "light"], ModelSpec] = {
        "main": catalog.route("main")[0],
        "light": catalog.route("light")[0],
    }
    return DraftEvalRunner(engine, retriever, indexer, gateway, specs, settings.llm_mode, progress)
