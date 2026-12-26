"""시나리오 B: 화면과 같은 초안 실행기로 서면을 쓰게 하고, 사람이 루브릭으로 채점한다.

자동 점검은 채점을 돕는 자료일 뿐이다. 근거를 확인하지 못한 인용이 본문에 남았거나 초안이
만들어지지 않은 경우만 자동으로 실패 처리한다.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.agents import prompts
from app.agents.content import DraftContent, Issue, recheck_sources, report
from app.agents.drafts import load_draft
from app.agents.entity_binding import FACTS, bind, to_aliases
from app.agents.states import RUN_STEPS, STOPPED, DraftStatus
from app.agents.workflow import (
    DRAFT_CALL,
    FACTS_CALL,
    ISSUES_CALL,
    MAX_ATTACHED_BYTES,
    MAX_PRECEDENTS,
    MAX_SOURCES,
    VERIFY_CALL,
    Billing,
    DraftMockModeError,
    DraftWorkflowEngine,
    LlmCall,
)
from app.core.audit import write_audit
from app.core.auth import CurrentUser
from app.db.models import (
    Document,
    DocumentChunk,
    DraftRun,
    DraftStep,
    EvalRun,
    EvalRunItem,
    User,
)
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
from app.eval.dataset import DatasetBase, DraftDataset, DraftItem
from app.eval.grader import Span
from app.eval.metrics import ratio
from app.ingestion.documents import id_prefix_of, store_document
from app.ingestion.legal_chunker import chunk_document
from app.llm.catalog import ModelSpec, upper_bound_input_tokens
from app.llm.errors import LLMGatewayError, ProviderError
from app.llm.gateway import LLMGateway
from app.llm.types import Purpose, TaskScope
from app.qa.service import render_sources
from app.retrieval.indexer import Indexer, load_corpus_laws
from app.retrieval.search import HybridRetriever, RetrievedChunk

RUBRIC = {
    "party": "당사자 혼선 없음",
    "issues": "핵심 쟁점 완전성",
    "citations": "인용 존재·원문 일치",
    "reasoning": "인용 논리 부합",
    "form": "서면 구조·한계 고지",
}
MAX_SCORE = 2
_EVAL_EMAIL = "eval-runner@local.invalid"
# 앞 단계의 답이 다음 단계의 입력이 된다. 길이를 미리 알 수 없어 출력 상한을 바이트로 바꿔 본다.
_BYTES_PER_TOKEN = 4
_MAX_RETRIES = 2


# ── 자동 점검 ────────────────────────────────────────────────────────────────

# `임대인 [케이스:임차인1]` 처럼 역할과 별칭이 어긋난 표기
_ROLES = ("임대인", "임차인")
_SWAPPED = re.compile(
    "|".join(rf"(?<![가-힣]){a}[ \t]*\(?\[케이스:{b}\d+\]" for a, b in (_ROLES, _ROLES[::-1]))
)


def pass_by_rubric(scores: Mapping[str, int]) -> bool:
    """당사자 혼선과 미검증 인용은 하나도 없어야 하고, 나머지 축은 0점이 없어야 한다."""
    return scores["party"] == scores["citations"] == MAX_SCORE and min(scores.values()) > 0


def inspect_draft(
    item: DraftItem,
    content: DraftContent,
    spans: Mapping[str, Span],
    texts: Mapping[str, str],
    binding: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    """사람이 채점할 때 볼 단서. spans·texts·binding 은 이 초안에 쓴 문서 기준이다."""
    _, broken = recheck_sources(content, texts, binding)
    cited = [c for _, c in content.citations()]

    def covers(span: Span) -> bool:
        return any(
            c.document_id == str(span.document_id)
            and c.char_start < span.end
            and span.start < c.char_end
            for c in cited
        )

    paragraphs = [p for s in content.sections for p in s.paragraphs]
    return {
        "unverified_exposed": broken + sum(c.verdict is None for c in cited),
        "issues": [
            {"title": i.title, "cited": any(covers(spans[c]) for c in i.citations)}
            for i in item.issues
        ],
        "party_suspects": [p.text for p in paragraphs if _SWAPPED.search(p.text)],
        **report(content, 0),
    }


def _tags(checks: Mapping[str, Any]) -> list[str]:
    paragraphs = checks["paragraphs"]
    found = {
        "UNVERIFIED_CITATION_EXPOSED": checks["unverified_exposed"],
        "PARTY_SUSPECT": checks["party_suspects"],
        "ISSUE_NOT_CITED": [i for i in checks["issues"] if not i["cited"]],
        "CONTRADICTED": paragraphs.get("contradicted"),
        "NEEDS_SOURCE": paragraphs.get("needs_source"),
    }
    return [tag for tag, hit in found.items() if hit]


# ── 실행 ─────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DraftEstimate:
    drafts: int
    calls: int  # 재시도를 뺀 호출 수
    max_tokens: int
    max_cost_usd: Decimal
    largest_request: int
    largest_request_cost_usd: Decimal
    # 가장 비싼 한 건: (문항, 토큰, 비용)
    largest_draft: tuple[str, int, Decimal]


class DraftEvalRunner(RunnerBase[DraftItem]):
    def __init__(
        self,
        engine: AsyncEngine,
        retriever: HybridRetriever,
        indexer: Indexer,
        gateway: LLMGateway,
        specs: Mapping[Literal["main", "light"], ModelSpec],
        llm_mode: Literal["mock", "replay", "live"],
        progress: Callable[[str], None] = lambda _: None,
    ) -> None:
        super().__init__(engine, specs["main"], llm_mode, progress)
        self._retriever = retriever
        self._indexer = indexer
        self._gateway = gateway
        self._specs = specs

    async def start(
        self,
        name: str,
        dataset: DatasetBase[DraftItem],
        *,
        repeat: int = 1,
        item_ids: list[str] | None = None,
        calibration_demo: bool = False,
    ) -> uuid.UUID:
        if calibration_demo and (repeat != 1 or not item_ids or len(set(item_ids)) != 1):
            raise EvalError("초안 상한 보정은 --items 로 고른 1건을 한 번만 실행합니다")
        return await super().start(
            name, dataset, repeat=repeat, item_ids=item_ids, calibration_demo=calibration_demo
        )

    async def _check(self, conn: AsyncConnection, items: list[DraftItem]) -> None:
        await expected_spans(conn, _public_ids(items))
        for item in items:
            units = _document_spans(item, uuid.uuid4())
            missing = {c for i in item.issues for c in i.citations if _is_local(c)} - units.keys()
            if missing:
                raise EvalError(f"{item.id} 의 첨부 문서에 없는 인용: {', '.join(sorted(missing))}")

    async def _config(self, conn: AsyncConnection) -> dict[str, Any]:
        calls = (FACTS_CALL, ISSUES_CALL, DRAFT_CALL, VERIFY_CALL)
        systems = "\n".join(c.system for c in calls)
        return {
            "prompt_version": prompts.PROMPT_VERSION,
            "prompt_sha256": hashlib.sha256(systems.encode()).hexdigest(),
            "retrieval": self._retriever.config.model_dump(mode="json"),
            "models": {
                tier: {"provider": s.provider, "model": s.model, "effort": s.effort}
                for tier, s in self._specs.items()
            },
            "corpus": await corpus_hashes(conn),
        }

    async def _refresh(self, conn: AsyncConnection, run_id: uuid.UUID) -> None:
        await _refresh_metrics(conn, run_id)

    async def _loop(self, run_id: uuid.UUID, resuming: bool) -> tuple[str, dict[str, Any] | None]:
        async with self._engine.begin() as conn:
            run = await load_run(conn, run_id)
            dataset = DraftDataset.model_validate(await dataset_json(conn, run.dataset_id))
            items = dataset.select(run.item_ids)
            spans = await expected_spans(conn, _public_ids(items))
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
            user = await _eval_user(conn)
        purpose = Purpose(run.purpose)
        billing = (
            # 화면에서 쓸 때와 같은 칸에 기록해야 draft_agent 상한을 정할 수 있다.
            Billing(purpose, TaskScope.DRAFT_AGENT)
            if purpose is Purpose.CALIBRATION_DEMO
            else Billing(purpose, TaskScope.EVAL_RUN, str(run_id))
        )
        workflow = DraftWorkflowEngine(self._engine, self._retriever, self._gateway, billing)
        total = len(items) * run.repeat_count
        for repeat_idx in range(run.repeat_count):
            for item in items:
                if (item.id, repeat_idx) in done:
                    continue
                draft_id = _draft_id(run_id, item.id, repeat_idx)
                at = {"item_id": item.id, "repeat": repeat_idx + 1, "completed": len(done)}
                await self._prepare(draft_id, item, user)
                try:
                    stopped = await self._write(workflow, user, draft_id)
                except (LLMGatewayError, DraftMockModeError) as err:
                    # 실호출 차단·상한 미확정 등은 다음 문항도 똑같이 실패한다.
                    await self._discard_unstarted(draft_id)
                    return "failed", {**at, "total": total, "code": err.code, "reason": str(err)}
                if stopped and "report" in stopped:
                    return "paused_budget", {
                        **at,
                        "total": total,
                        "code": stopped["error"],
                        **stopped["report"],
                    }
                if stopped and stopped["error"] == ProviderError.code:
                    # 쓰던 초안을 남겨 두어 재개하면 멈춘 단계부터 잇는다.
                    return "failed", {
                        **at,
                        "total": total,
                        "code": ProviderError.code,
                        "reason": "공급자 호출에 실패했습니다",
                    }
                tags = await self._collect(run_id, item, repeat_idx, draft_id, spans, stopped)
                done.add((item.id, repeat_idx))
                self._progress(f"[{len(done)}/{total}] {item.id} {tags}")
        return "completed", None

    async def _prepare(self, draft_id: uuid.UUID, item: DraftItem, user: CurrentUser) -> None:
        """화면에서 검수·매칭까지 마친 것과 같은 상태를 만든다. 멈춘 초안이 있으면 그대로 쓴다."""
        async with self._engine.connect() as conn:
            if await conn.scalar(select(DraftRun.id).where(DraftRun.id == draft_id)):
                return
            laws = await load_corpus_laws(conn)
        ids = [_document_id(draft_id, n) for n, _ in enumerate(item.documents, 1)]
        indexes = [
            await asyncio.to_thread(
                self._indexer.prepare, d.text, d.doc_type, id_prefix_of(d.doc_type, i), laws
            )
            for i, d in zip(ids, item.documents, strict=True)
        ]
        async with self._engine.begin() as conn:
            for i, d, index in zip(ids, item.documents, indexes, strict=True):
                await store_document(conn, i, d.doc_type, d.title, d.text, user.id, index)
            await conn.execute(
                insert(DraftRun).values(
                    id=draft_id,
                    author_id=user.id,
                    doc_type=item.doc_type,
                    attached_doc_ids=[str(i) for i in ids],
                    facts_masked=item.facts,
                    entity_binding_json=_binding(item, draft_id),
                    status=DraftStatus.FACT_STRUCTURING,
                )
            )

    async def _write(
        self, workflow: DraftWorkflowEngine, user: CurrentUser, draft_id: uuid.UUID
    ) -> dict[str, Any] | None:
        async with self._engine.connect() as conn:
            status = (await load_draft(conn, draft_id)).status
        while status in RUN_STEPS or status in STOPPED:
            result = await workflow.run(user, draft_id)
            if result["stopped"]:
                stopped: dict[str, Any] = result["stopped"]
                return stopped
            status = result["status"]
        return None

    async def _collect(
        self,
        run_id: uuid.UUID,
        item: DraftItem,
        repeat_idx: int,
        draft_id: uuid.UUID,
        spans: Mapping[str, Span],
        stopped: dict[str, Any] | None,
    ) -> list[str]:
        """결과를 평가 기록으로 옮기고 초안·문서는 지운다(검토자의 대기 목록에 섞이지 않게)."""
        async with self._engine.begin() as conn:
            row = await load_draft(conn, draft_id, lock=True)
            steps = (
                await conn.execute(
                    select(DraftStep)
                    .where(DraftStep.draft_run_id == draft_id)
                    .order_by(DraftStep.created_at, DraftStep.attempt_no)
                )
            ).all()
            content = checks = None
            if stopped is None:
                content = DraftContent.model_validate(row.final_draft_json)
                cited = {uuid.UUID(c.document_id) for _, c in content.citations()}
                texts = {
                    str(r.id): r.masked_text
                    for r in await conn.execute(
                        select(Document.id, Document.masked_text).where(Document.id.in_(cited))
                    )
                }
                checks = inspect_draft(
                    item,
                    content,
                    {**spans, **_document_spans(item, draft_id)},
                    texts,
                    row.entity_binding_json,
                )
            tags = [stopped["error"]] if stopped else _tags(checks or {})
            failed = checks is None or checks["unverified_exposed"] > 0
            generated = [s for s in steps if s.step_name == DraftStatus.DRAFT_GENERATION]
            await conn.execute(
                insert(EvalRunItem).values(
                    id=uuid.uuid4(),
                    eval_run_id=run_id,
                    item_id=item.id,
                    repeat_idx=repeat_idx,
                    answer_json={
                        "draft": content.model_dump(mode="json") if content else None,
                        "steps": [
                            {"step": s.step_name, "attempt": s.attempt_no, **s.output_snapshot}
                            for s in steps
                        ],
                    },
                    auto_verdict="fail" if failed else "needs_human_review",
                    citation_report={
                        "checks": checks,
                        "generated": generated[-1].citation_report if generated else None,
                    },
                    error_tags=tags,
                )
            )
            await self._delete(conn, draft_id, row.attached_doc_ids)
        return tags

    async def _discard_unstarted(self, draft_id: uuid.UUID) -> None:
        """한 단계도 하지 못한 초안은 남겨 둘 것이 없다. 재개하면 다시 만든다."""
        async with self._engine.begin() as conn:
            row = await load_draft(conn, draft_id, lock=True)
            if not await conn.scalar(
                select(DraftStep.id).where(DraftStep.draft_run_id == draft_id).limit(1)
            ):
                await self._delete(conn, draft_id, row.attached_doc_ids)

    @staticmethod
    async def _delete(conn: AsyncConnection, draft_id: uuid.UUID, documents: list[str]) -> None:
        await conn.execute(delete(DraftStep).where(DraftStep.draft_run_id == draft_id))
        await conn.execute(delete(DraftRun).where(DraftRun.id == draft_id))
        ids = [uuid.UUID(d) for d in documents]
        await conn.execute(delete(Document).where(Document.id.in_(ids)))

    # ── 사전 점검(토큰 0) ───────────────────────────────────────────────────

    async def estimate(self, items: Sequence[DraftItem]) -> DraftEstimate:
        """가장 긴 자료만 뽑히고 모든 답이 출력 상한까지 차며 재시도를 다 쓴다고 본다."""
        async with self._engine.connect() as conn:
            await self._check(conn, list(items))
            ids = (
                await conn.scalars(
                    select(DocumentChunk.id)
                    .join(Document, Document.id == DocumentChunk.document_id)
                    .where(Document.is_public_corpus, Document.superseded_at.is_(None))
                )
            ).all()
            loaded = await self._retriever.load(conn, ids)
        longest = sorted(loaded, key=_source_size, reverse=True)
        chunks = [c for c in longest if not c.is_precedent][:MAX_SOURCES]
        chunks += [c for c in longest if c.is_precedent][:MAX_PRECEDENTS]
        per_draft = [(item.id, *self._bound(item, chunks)) for item in items]
        largest = max(per_draft, key=lambda d: d[2])
        return DraftEstimate(
            drafts=len(items),
            calls=4 * len(items),
            max_tokens=sum(d[1] for d in per_draft),
            max_cost_usd=sum((d[2] for d in per_draft), Decimal(0)),
            largest_request=max(d[3] for d in per_draft),
            largest_request_cost_usd=max(d[4] for d in per_draft),
            largest_draft=largest[:3],
        )

    def _bound(
        self, item: DraftItem, chunks: Sequence[RetrievedChunk]
    ) -> tuple[int, Decimal, int, Decimal]:
        def filler(call: LlmCall[Any]) -> str:
            return "x" * (call.max_tokens * _BYTES_PER_TOKEN)

        if item.documents:  # 첨부 문서는 허용량을 다 채운다고 본다
            document = replace(
                chunks[0], content="x" * MAX_ATTACHED_BYTES, units=[], cross_references=[]
            )
            chunks = [*chunks, document]
        facts = [filler(FACTS_CALL)]
        issues = [Issue(title="", point=filler(ISSUES_CALL))]
        masked = to_aliases(item.facts, bind(item.sources, item.aliases)[FACTS])
        plans: list[tuple[LlmCall[Any], str]] = [
            (
                FACTS_CALL,
                prompts.facts_prompt(item.doc_type, masked, chunks[-1:] if item.documents else []),
            ),
            (ISSUES_CALL, prompts.issues_prompt(item.doc_type, facts, [], chunks)),
            (DRAFT_CALL, prompts.draft_prompt(item.doc_type, facts, issues, [], chunks)),
            (VERIFY_CALL, prompts.verify_prompt([(filler(DRAFT_CALL), "", "")])),
        ]
        calls = []
        for call, prompt in plans:
            req = call.request(
                prompt + prompts.RETRY_NOTE,
                step="ESTIMATE",
                billing=Billing(),
                task_id="estimate",
                prompt_version=prompts.PROMPT_VERSION,
            )
            tokens = upper_bound_input_tokens(req)
            cost = self._specs[call.tier].cost(tokens, call.max_tokens)
            calls.append((cost, tokens + call.max_tokens))
        calls += sorted(calls, reverse=True)[:_MAX_RETRIES]
        return (
            sum(tokens for _, tokens in calls),
            sum((cost for cost, _ in calls), Decimal(0)),
            max(tokens for _, tokens in calls),
            max(cost for cost, _ in calls),
        )


def _source_size(chunk: RetrievedChunk) -> int:
    return len(render_sources([chunk]).encode())


def _is_local(citation: str) -> bool:
    return re.match(r"doc\d+:", citation) is not None


def _public_ids(items: Sequence[DraftItem]) -> set[str]:
    return {c for item in items for i in item.issues for c in i.citations if not _is_local(c)}


def _draft_id(run_id: uuid.UUID, item_id: str, repeat_idx: int) -> uuid.UUID:
    return uuid.uuid5(run_id, f"{item_id}#{repeat_idx}")


def _document_id(draft_id: uuid.UUID, n: int) -> uuid.UUID:
    return uuid.uuid5(draft_id, f"doc{n}")


def _document_spans(item: DraftItem, draft_id: uuid.UUID) -> dict[str, Span]:
    return {
        u.canonical_id: Span(_document_id(draft_id, n), u.char_start, u.char_end)
        for n, d in enumerate(item.documents, 1)
        for u in chunk_document(d.text, d.doc_type, f"doc{n}").units
    }


def _binding(item: DraftItem, draft_id: uuid.UUID) -> dict[str, dict[str, str]]:
    keys = {f"doc{n}": str(_document_id(draft_id, n)) for n, _ in enumerate(item.documents, 1)}
    return {keys.get(k, k): v for k, v in bind(item.sources, item.aliases).items()}


async def _eval_user(conn: AsyncConnection) -> CurrentUser:
    """초안의 작성자 자리를 채우는 계정. 비활성이고 비밀번호가 없어 로그인할 수 없다."""
    await conn.execute(
        pg_insert(User)
        .values(
            id=uuid.uuid4(),
            email=_EVAL_EMAIL,
            name="평가 실행기",
            role="practitioner",
            password_hash="!",  # noqa: S106 - 어떤 비밀번호와도 맞지 않는 값
            is_active=False,
        )
        .on_conflict_do_nothing(index_elements=["email"])
    )
    row = (await conn.execute(select(User.__table__).where(User.email == _EVAL_EMAIL))).one()
    return CurrentUser(id=row.id, email=row.email, name=row.name, role=row.role)


# ── 사람 채점과 보고 ─────────────────────────────────────────────────────────


async def score_draft(
    engine: AsyncEngine,
    run_id: uuid.UUID,
    item_id: str,
    repeat: int,
    scores: Mapping[str, int],
    reason: str,
) -> Literal["pass", "fail"]:
    if scores.keys() != RUBRIC.keys() or not all(0 <= s <= MAX_SCORE for s in scores.values()):
        raise EvalError(f"점수는 {', '.join(RUBRIC.values())} 순서로 0~{MAX_SCORE} 다섯 개입니다")
    verdict: Literal["pass", "fail"] = "pass" if pass_by_rubric(scores) else "fail"
    async with engine.begin() as conn:
        row = (
            await conn.execute(
                select(EvalRunItem.id, EvalRunItem.answer_json, EvalRunItem.rubric_scores)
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
        if row.answer_json["draft"] is None:
            raise EvalError("초안이 만들어지지 않은 문항은 채점할 수 없습니다")
        await conn.execute(
            update(EvalRunItem)
            .where(EvalRunItem.id == row.id)
            .values(rubric_scores=dict(scores), human_verdict=verdict)
        )
        await write_audit(
            conn,
            "EVAL_HUMAN_VERDICT_RECORDED",
            actor_role=OPERATOR,
            target_type="eval_run_item",
            target_id=str(row.id),
            detail={
                "item_id": item_id,
                "before": row.rubric_scores,
                "after": dict(scores),
                "verdict": verdict,
                "reason": reason,
            },
        )
        await _refresh_metrics(conn, run_id)
    return verdict


async def _results(conn: AsyncConnection, run_id: uuid.UUID) -> Sequence[Any]:
    rows = await conn.execute(
        select(EvalRunItem)
        .where(EvalRunItem.eval_run_id == run_id)
        .order_by(EvalRunItem.repeat_idx, EvalRunItem.item_id)
    )
    return rows.all()


async def _refresh_metrics(conn: AsyncConnection, run_id: uuid.UUID) -> None:
    run = await load_run(conn, run_id)
    rows = await _results(conn, run_id)
    checks = [r.citation_report["checks"] for r in rows if r.citation_report["checks"]]
    issues = [i["cited"] for c in checks for i in c["issues"]]
    scored = [r.rubric_scores for r in rows if r.rubric_scores]
    task_ids = [str(run_id)]
    if run.purpose == Purpose.CALIBRATION_DEMO:
        task_ids = [str(_draft_id(run_id, i, 0)) for i in run.item_ids]
    metrics = {
        "is_measurement": run.llm_mode != "mock" and bool(rows),
        "expected": len(run.item_ids) * run.repeat_count,
        "drafted": ratio(len(checks), len(rows)),
        "passed": ratio(sum(r.human_verdict == "pass" for r in rows), len(rows)),
        "pending_review": [
            f"{r.item_id}({r.repeat_idx + 1}회차)"
            for r in rows
            if r.human_verdict is None and r.auto_verdict == "needs_human_review"
        ],
        "rubric": {
            axis: {
                "mean": sum(s[axis] for s in scored) / len(scored) if scored else None,
                "scored": len(scored),
            }
            for axis in RUBRIC
        },
        "issues_cited": ratio(sum(issues), len(issues)),
        "unverified_exposed": sum(c["unverified_exposed"] for c in checks),
        "party_suspects": sum(len(c["party_suspects"]) for c in checks),
        "verdicts": dict(sum((Counter(c["verdicts"]) for c in checks), Counter())),
        "paragraphs": dict(sum((Counter(c["paragraphs"]) for c in checks), Counter())),
        "llm_calls": sum(s["calls"] for r in rows for s in r.answer_json["steps"]),
        "spent": await spent(conn, task_ids),
    }
    await conn.execute(update(EvalRun).where(EvalRun.id == run_id).values(metrics_json=metrics))


async def load_draft_report(engine: AsyncEngine, run_id: uuid.UUID) -> dict[str, Any]:
    async with engine.connect() as conn:
        run = await load_run(conn, run_id)
        dataset = DraftDataset.model_validate(await dataset_json(conn, run.dataset_id))
        rows = await _results(conn, run_id)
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
        "items": [
            {
                "item_id": r.item_id,
                "repeat": r.repeat_idx + 1,
                "verdict": r.human_verdict or r.auto_verdict,
                "tags": r.error_tags,
                "scores": r.rubric_scores,
                "checks": r.citation_report["checks"],
                "draft": r.answer_json["draft"],
                "situation": items[r.item_id].situation,
                "facts": items[r.item_id].facts,
                "aliases": items[r.item_id].aliases,
                "pitfalls": items[r.item_id].pitfalls,
                "reference": items[r.item_id].reference,
            }
            for r in rows
        ],
    }
