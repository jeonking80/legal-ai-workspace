"""평가 실행기: 화면의 질의응답과 같은 검색·생성·인용 검증 경로를 문항마다 돌리고 채점한다."""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.citations.verifier import VerifiedAnswer
from app.core.audit import write_audit
from app.db.models import EvalRun, EvalRunItem
from app.eval.base import (
    OPERATOR,
    EvalError,
    RunnerBase,
    corpus_hashes,
    dataset_json,
    expected_spans,
    load_run,
    spent,
)
from app.eval.dataset import Dataset, Item, NormalItem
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


class EvalRunner(RunnerBase[Item]):
    def __init__(
        self,
        engine: AsyncEngine,
        qa: QaService,
        spec: ModelSpec,
        llm_mode: Literal["mock", "replay", "live"],
        progress: Callable[[str], None] = lambda _: None,
    ) -> None:
        super().__init__(engine, spec, llm_mode, progress)
        self._qa = qa

    async def _loop(self, run_id: uuid.UUID, resuming: bool) -> tuple[str, dict[str, Any] | None]:
        async with self._engine.begin() as conn:
            run = await load_run(conn, run_id)
            if resuming:
                # 장애로 답을 받지 못한 문항은 복구 뒤 다시 묻는다. 쓴 토큰은 원장에 남아 있다.
                await conn.execute(
                    delete(EvalRunItem).where(
                        EvalRunItem.eval_run_id == run_id,
                        EvalRunItem.error_tags == [ProviderError.code],
                        EvalRunItem.human_verdict.is_(None),
                    )
                )
            dataset = Dataset.model_validate(await dataset_json(conn, run.dataset_id))
            items = dataset.select(run.item_ids)
            spans = await expected_spans(conn, _expected_ids(items))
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
            spans = await expected_spans(conn, _expected_ids(items))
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
        return {
            "config_version": self._qa.config_version,
            "retrieval": self._qa.retriever.config.model_dump(mode="json"),
            "prompt_sha256": hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest(),
            "provider": self._spec.provider,
            "model": self._spec.model,
            "effort": self._spec.effort,
            "corpus": await corpus_hashes(conn),
        }

    async def _check(self, conn: AsyncConnection, items: list[Item]) -> None:
        await expected_spans(conn, _expected_ids(items))

    async def _refresh(self, conn: AsyncConnection, run_id: uuid.UUID) -> None:
        await _refresh_metrics(conn, run_id)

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
        run = await load_run(conn, run_id)
        dataset = Dataset.model_validate(await dataset_json(conn, run.dataset_id))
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


def _expected_ids(items: Sequence[Item]) -> set[str]:
    normal = [i for i in items if isinstance(i, NormalItem)]
    return {i for item in normal for group in item.citation_groups for i in group}


async def _refresh_metrics(conn: AsyncConnection, run_id: uuid.UUID) -> None:
    run = await load_run(conn, run_id)
    dataset = Dataset.model_validate(await dataset_json(conn, run.dataset_id))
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
    metrics = report(results, len(run.item_ids))
    metrics["spent"] = await spent(conn, [str(run_id)])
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
