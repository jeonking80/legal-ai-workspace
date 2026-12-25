"""평가 실행기: 화면의 질의응답과 같은 검색·생성·인용 검증 경로를 문항마다 돌리고 채점한다."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.citations.verifier import VerifiedAnswer
from app.core.audit import write_audit
from app.core.errors import AppError
from app.db.models import (
    CitationUnitRow,
    Document,
    EvalDataset,
    EvalRun,
    EvalRunItem,
    TokenUsageLedger,
)
from app.eval.dataset import SCENARIOS, Dataset, Item, NormalItem
from app.eval.grader import Grade, Span, abstain_stage, grade
from app.eval.metrics import ItemResult, report
from app.llm.catalog import ModelSpec, upper_bound_input_tokens
from app.llm.errors import BudgetError, LLMGatewayError, PiiLeakBlockedError, ProviderError
from app.llm.types import Purpose, TaskScope
from app.qa.service import (
    SYSTEM_PROMPT,
    GeneratedAnswer,
    QaService,
    abstained,
    answer_request,
)
from app.retrieval.search import RetrievalResult

MAX_CONSECUTIVE_PROVIDER_ERRORS = 3
OPERATOR = "local_operator"


class EvalError(AppError):
    code = "EVAL_ERROR"
    http_status = 400


@dataclass
class Estimate:
    """LLM 을 부르지 않고 미리 보는 값."""

    questions: int = 0
    llm_calls: int = 0
    max_tokens: int = 0
    max_cost_usd: Decimal = Decimal(0)
    largest_request: int = 0
    # 검색 단계에서 바로 보류되는 문항
    abstained_early: dict[str, list[str]] = field(
        default_factory=lambda: {"normal": [], "adversarial": []}
    )
    # 정답 근거가 모델에 전달되지 않는 정상 문항(모델이 잘해도 맞힐 수 없다)
    unreachable: list[str] = field(default_factory=list)


class EvalRunner:
    def __init__(
        self,
        engine: AsyncEngine,
        qa: QaService,
        spec: ModelSpec,
        llm_mode: Literal["mock", "replay", "live"],
        progress: Callable[[str], None] = lambda _: None,
    ) -> None:
        self._engine = engine
        self._qa = qa
        self._spec = spec
        self._mode = llm_mode
        self._progress = progress

    # ── 실행 ────────────────────────────────────────────────────────────────

    async def start(
        self,
        name: str,
        dataset: Dataset,
        *,
        repeat: int = 1,
        item_ids: list[str] | None = None,
        calibration_demo: bool = False,
    ) -> uuid.UUID:
        """실행 기록을 만들고 끝까지(또는 중단될 때까지) 돌린다."""
        if repeat < 1:
            raise EvalError("반복 횟수는 1 이상이어야 합니다")
        if calibration_demo:
            purpose = Purpose.CALIBRATION_DEMO
        else:
            purpose = Purpose.EVAL_REPEAT if repeat > 1 else Purpose.EVAL_SINGLE
        items = dataset.select(item_ids) if item_ids else dataset.items
        run_id = uuid.uuid4()
        async with self._engine.begin() as conn:
            await self._expected_spans(conn, items)  # 정답 인용이 색인에 없으면 시작하지 않는다
            dataset_id = await self._save_dataset(conn, name, dataset)
            await conn.execute(
                insert(EvalRun).values(
                    id=run_id,
                    dataset_id=dataset_id,
                    item_ids=[i.id for i in items],
                    config_json=await self._config(conn),
                    purpose=purpose.value,
                    llm_mode=self._mode,
                    provider=self._spec.provider,
                    model=self._spec.model,
                    repeat_count=repeat,
                    cache_read_bypassed=True,
                    status="running",
                )
            )
        await self._execute(run_id)
        return run_id

    async def resume(self, run_id: uuid.UUID) -> None:
        """중단된 실행을 남은 문항부터 잇는다. 설정이 바뀌었으면 결과를 섞지 않는다."""
        async with self._engine.connect() as conn:
            run = await _load_run(conn, run_id)
            config = await self._config(conn)
        if run.status == "completed":
            raise EvalError("이미 끝난 실행입니다")
        if (run.config_json, run.llm_mode) != (config, self._mode):
            raise EvalError("모델·프롬프트·검색 설정 또는 자료가 바뀌어 이어서 실행할 수 없습니다")
        await self._execute(run_id, retry_provider_errors=True)

    async def _execute(self, run_id: uuid.UUID, *, retry_provider_errors: bool = False) -> None:
        async with self._exclusive(run_id):
            # 잠금을 기다리지 않으므로 앞 검사 뒤에 다른 실행이 끝냈을 수 있다.
            async with self._engine.connect() as conn:
                if (await _load_run(conn, run_id)).status == "completed":
                    raise EvalError("이미 끝난 실행입니다")
            status, stopped = "interrupted", None
            try:
                status, stopped = await self._loop(run_id, retry_provider_errors)
            finally:
                await self._finish(run_id, status, stopped)

    @asynccontextmanager
    async def _exclusive(self, run_id: uuid.UUID) -> AsyncIterator[None]:
        """같은 실행을 두 곳에서 돌려 비용이 두 번 드는 것을 막는다. 연결이 끊기면 저절로 풀린다."""
        key = func.hashtextextended(str(run_id), 0)
        async with self._engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            if not await conn.scalar(select(func.pg_try_advisory_lock(key))):
                raise EvalError("이 평가는 다른 곳에서 실행 중입니다")
            try:
                yield
            finally:
                await conn.execute(select(func.pg_advisory_unlock(key)))

    async def _loop(
        self, run_id: uuid.UUID, retry_provider_errors: bool
    ) -> tuple[str, dict[str, Any] | None]:
        async with self._engine.begin() as conn:
            run = await _load_run(conn, run_id)
            if retry_provider_errors:
                # 장애로 답을 받지 못한 문항은 복구 뒤 다시 묻는다. 쓴 토큰은 원장에 남아 있다.
                await conn.execute(
                    delete(EvalRunItem).where(
                        EvalRunItem.eval_run_id == run_id,
                        EvalRunItem.error_tags == [ProviderError.code],
                        EvalRunItem.human_verdict.is_(None),
                    )
                )
            dataset = Dataset.model_validate(await _dataset_json(conn, run.dataset_id))
            items = dataset.select(run.item_ids)
            spans = await self._expected_spans(conn, items)
            done = {
                (r.item_id, r.repeat_idx)
                for r in await conn.execute(
                    select(EvalRunItem.item_id, EvalRunItem.repeat_idx).where(
                        EvalRunItem.eval_run_id == run_id
                    )
                )
            }
            await conn.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id)
                .values(status="running", stop_report=None, finished_at=None)
            )
        total = len(items) * run.repeat_count
        errors_in_a_row = 0
        for repeat_idx in range(run.repeat_count):
            for item in items:
                if (item.id, repeat_idx) in done:
                    continue
                at = {"item_id": item.id, "repeat": repeat_idx + 1, "total": total}
                found = await self._search(item.question)
                try:
                    generated = await self._qa.generate(
                        item.question,
                        found,
                        purpose=Purpose(run.purpose),
                        task_scope=TaskScope.EVAL_RUN,
                        task_id=str(run_id),
                    )
                    result = grade(item, generated.answer, spans)
                    errors_in_a_row = 0
                except BudgetError as err:
                    return "paused_budget", {
                        **at,
                        "completed": len(done),
                        "code": err.code,
                        **err.report.as_json(),
                    }
                except (ProviderError, PiiLeakBlockedError) as err:
                    # 폴백하지 않으므로 이 문항은 실패로 남긴다.
                    generated = GeneratedAnswer(abstained(err.code))
                    result = Grade("fail", [err.code])
                    errors_in_a_row += isinstance(err, ProviderError)
                except LLMGatewayError as err:
                    # 실호출 차단·상한 미확정·녹화 없음 등은 다음 문항도 똑같이 실패한다.
                    return "failed", {
                        **at,
                        "completed": len(done),
                        "code": err.code,
                        "reason": str(err),
                    }
                await self._save_item(run_id, item, repeat_idx, generated, found, result)
                done.add((item.id, repeat_idx))
                self._progress(f"[{len(done)}/{total}] {item.id} {result.verdict} {result.tags}")
                if errors_in_a_row >= MAX_CONSECUTIVE_PROVIDER_ERRORS:
                    return "failed", {
                        **at,
                        "completed": len(done),
                        "code": ProviderError.code,
                        "reason": f"공급자 호출이 {errors_in_a_row}회 연속 실패했습니다",
                    }
        return "completed", None

    async def _search(self, question: str) -> RetrievalResult:
        query = await self._qa.encode(question)
        async with self._engine.connect() as conn:
            return await self._qa.retriever.search(conn, query)

    # ── 사전 점검(토큰 0) ───────────────────────────────────────────────────

    async def estimate(self, items: Sequence[Item]) -> Estimate:
        result = Estimate(questions=len(items))
        async with self._engine.connect() as conn:
            spans = await self._expected_spans(conn, items)
        for item in items:
            found = await self._search(item.question)
            if not self._qa.retriever.is_confident(found):
                result.abstained_early[item.kind].append(item.id)
                continue
            req = answer_request(
                item.question,
                found.chunks,
                purpose=Purpose.EVAL_SINGLE,
                task_scope=TaskScope.EVAL_RUN,
                task_id="estimate",
            )
            tokens = upper_bound_input_tokens(req)
            result.llm_calls += 1
            result.max_tokens += tokens + req.max_output_tokens
            result.max_cost_usd += self._spec.cost(tokens, req.max_output_tokens)
            result.largest_request = max(result.largest_request, tokens + req.max_output_tokens)
            if isinstance(item, NormalItem) and not all(
                any(_retrieved(found, spans[i]) for i in group) for group in item.citation_groups
            ):
                result.unreachable.append(item.id)
        return result

    # ── DB ──────────────────────────────────────────────────────────────────

    async def _config(self, conn: AsyncConnection) -> dict[str, Any]:
        """같은 조건인지 비교할 수 있게 결과를 바꿀 수 있는 값을 모두 남긴다."""
        corpus = await conn.execute(
            select(Document.doc_key, Document.file_sha256)
            .where(Document.is_public_corpus, Document.superseded_at.is_(None))
            .order_by(Document.doc_key)
        )
        return {
            "config_version": self._qa.config_version,
            "retrieval": self._qa.retriever.config.model_dump(mode="json"),
            "prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "provider": self._spec.provider,
            "model": self._spec.model,
            "effort": self._spec.effort,
            "corpus": {r.doc_key: r.file_sha256 for r in corpus},
        }

    @staticmethod
    async def _save_dataset(conn: AsyncConnection, name: str, dataset: Dataset) -> uuid.UUID:
        sha256 = dataset.sha256
        found: uuid.UUID | None = await conn.scalar(
            select(EvalDataset.id).where(
                EvalDataset.name == name, EvalDataset.items_sha256 == sha256
            )
        )
        if found:
            return found
        dataset_id = uuid.uuid4()
        await conn.execute(
            insert(EvalDataset).values(
                id=dataset_id,
                name=name,
                scenario=SCENARIOS[name],
                version=dataset.version,
                items_sha256=sha256,
                items_json=dataset.model_dump(mode="json"),
            )
        )
        await write_audit(
            conn,
            "EVAL_DATASET_UPDATED",
            actor_role=OPERATOR,
            target_type="eval_dataset",
            target_id=str(dataset_id),
            detail={"name": name, "version": dataset.version, "sha256": sha256},
        )
        return dataset_id

    @staticmethod
    async def _expected_spans(conn: AsyncConnection, items: Sequence[Item]) -> dict[str, Span]:
        ids = {
            i
            for item in items
            if isinstance(item, NormalItem)
            for g in item.citation_groups
            for i in g
        }
        rows = await conn.execute(
            select(CitationUnitRow)
            .join(Document, Document.id == CitationUnitRow.document_id)
            .where(
                CitationUnitRow.canonical_citation_id.in_(ids),
                Document.is_public_corpus,
                Document.superseded_at.is_(None),
            )
        )
        spans = {
            r.canonical_citation_id: Span(r.document_id, r.char_start, r.char_end) for r in rows
        }
        if missing := sorted(ids - spans.keys()):
            raise EvalError(f"색인한 자료에 없는 정답 인용: {', '.join(missing)}")
        return spans

    async def _save_item(
        self,
        run_id: uuid.UUID,
        item: Item,
        repeat_idx: int,
        generated: GeneratedAnswer,
        found: RetrievalResult,
        result: Grade,
    ) -> None:
        answer, llm = generated.answer, generated.llm
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(EvalRunItem).values(
                    id=uuid.uuid4(),
                    eval_run_id=run_id,
                    item_id=item.id,
                    repeat_idx=repeat_idx,
                    answer_json={
                        "answer": answer.model_dump(mode="json"),
                        "answered_by": generated.answered_by,
                        "stop_reason": llm.stop_reason if llm else None,
                        "tokens": llm.input_tokens + llm.output_tokens if llm else 0,
                        "max_cosine": round(found.max_cosine, 4),
                        "keyword_coverage": round(found.keyword_coverage, 4),
                    },
                    auto_verdict=result.verdict,
                    citation_report=_citation_report(answer),
                    error_tags=result.tags,
                )
            )

    async def _finish(self, run_id: uuid.UUID, status: str, stopped: dict[str, Any] | None) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                update(EvalRun)
                .where(EvalRun.id == run_id)
                .values(status=status, stop_report=stopped, finished_at=func.now())
            )
            await _refresh_metrics(conn, run_id)


# ── 사람 판정과 보고 ─────────────────────────────────────────────────────────


async def review(
    engine: AsyncEngine,
    run_id: uuid.UUID,
    item_id: str,
    repeat: int,
    verdict: Literal["pass", "fail"],
    reason: str,
) -> None:
    """사람의 최종 판정을 남기고 지표를 다시 계산한다."""
    async with engine.begin() as conn:
        row = (
            await conn.execute(
                select(EvalRunItem.id, EvalRunItem.auto_verdict, EvalRunItem.human_verdict)
                .where(
                    EvalRunItem.eval_run_id == run_id,
                    EvalRunItem.item_id == item_id,
                    EvalRunItem.repeat_idx == repeat - 1,
                )
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            raise EvalError("해당 문항의 결과가 없습니다")
        await conn.execute(
            update(EvalRunItem).where(EvalRunItem.id == row.id).values(human_verdict=verdict)
        )
        await write_audit(
            conn,
            "EVAL_HUMAN_VERDICT_RECORDED",
            actor_role=OPERATOR,
            target_type="eval_run_item",
            target_id=str(row.id),
            detail={
                "item_id": item_id,
                "auto": row.auto_verdict,
                "before": row.human_verdict,
                "after": verdict,
                "reason": reason,
            },
        )
        await _refresh_metrics(conn, run_id)


async def load_report(engine: AsyncEngine, run_id: uuid.UUID) -> dict[str, Any]:
    async with engine.connect() as conn:
        run = await _load_run(conn, run_id)
        dataset = Dataset.model_validate(await _dataset_json(conn, run.dataset_id))
        rows = await conn.execute(
            select(EvalRunItem)
            .where(EvalRunItem.eval_run_id == run_id)
            .order_by(EvalRunItem.repeat_idx, EvalRunItem.item_id)
        )
        items = {i.id: i for i in dataset.items}
        return {
            "run_id": str(run.id),
            "status": run.status,
            "purpose": run.purpose,
            "llm_mode": run.llm_mode,
            "model": run.model,
            "human_reviewed_dataset": dataset.human_reviewed,
            "stop_report": run.stop_report,
            "metrics": run.metrics_json,
            "not_passed": [
                {
                    "item_id": r.item_id,
                    "repeat": r.repeat_idx + 1,
                    "verdict": r.human_verdict or r.auto_verdict,
                    "tags": r.error_tags,
                    "question": items[r.item_id].question,
                    "reference_answer": items[r.item_id].reference_answer,
                    "answer": [c["claim"] for c in r.answer_json["answer"]["claims"]],
                }
                for r in rows
                if (r.human_verdict or r.auto_verdict) != "pass"
            ],
        }


async def _load_run(conn: AsyncConnection, run_id: uuid.UUID) -> Any:
    run = (await conn.execute(select(EvalRun).where(EvalRun.id == run_id))).one_or_none()
    if run is None:
        raise EvalError("평가 실행 기록을 찾을 수 없습니다")
    return run


async def _dataset_json(conn: AsyncConnection, dataset_id: uuid.UUID) -> Any:
    return await conn.scalar(select(EvalDataset.items_json).where(EvalDataset.id == dataset_id))


async def _refresh_metrics(conn: AsyncConnection, run_id: uuid.UUID) -> None:
    run = await _load_run(conn, run_id)
    dataset = Dataset.model_validate(await _dataset_json(conn, run.dataset_id))
    items = {i.id: i for i in dataset.items}
    results = []
    for r in await conn.execute(select(EvalRunItem).where(EvalRunItem.eval_run_id == run_id)):
        answer = VerifiedAnswer.model_validate(r.answer_json["answer"])
        results.append(
            ItemResult(
                item_id=r.item_id,
                kind=items[r.item_id].kind,
                category=items[r.item_id].category,
                repeat_idx=r.repeat_idx,
                auto_verdict=r.auto_verdict,
                human_verdict=r.human_verdict,
                tags=r.error_tags,
                stage=abstain_stage(answer),
                answered=not answer.abstained,
                citations_verified=r.citation_report["verified"],
                citations_total=r.citation_report["total"],
                tokens=r.answer_json["tokens"],
                mock=r.answer_json["answered_by"] == "mock",
            )
        )
    # 시간 초과 추정치까지 든 원장이 실제 소비량의 기준이다.
    spent = (
        await conn.execute(
            select(
                func.coalesce(
                    func.sum(TokenUsageLedger.input_tokens + TokenUsageLedger.output_tokens), 0
                ),
                func.coalesce(func.sum(TokenUsageLedger.estimated_cost_usd), 0),
            ).where(TokenUsageLedger.task_id == str(run_id))
        )
    ).one()
    metrics = report(results, len(run.item_ids))
    metrics["spent"] = {"tokens": int(spent[0]), "estimated_cost_usd": str(spent[1])}
    await conn.execute(update(EvalRun).where(EvalRun.id == run_id).values(metrics_json=metrics))


def _citation_report(answer: VerifiedAnswer) -> dict[str, Any]:
    verified = sum(len(c.citations) for c in answer.claims)
    return {
        "verified": verified,
        "total": verified + len(answer.rejected_citations),
        "rejected": [r.reason for r in answer.rejected_citations],
        "unverified_claims": len(answer.unverified_claims),
    }


def _retrieved(found: RetrievalResult, span: Span) -> bool:
    return any(
        u.document_id == span.document_id
        and u.char_start < span.end
        and span.start < u.char_start + len(u.content)
        for chunk in found.chunks
        for u in chunk.units
    )
