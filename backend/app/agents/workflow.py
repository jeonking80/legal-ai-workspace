"""초안 작성 실행기. 한 번 부르면 한 단계만 실행하고 결과를 저장한다.

화면은 멈추거나 검토 대기가 될 때까지 되풀이해 부른다. 중간에 끊겨도 끝낸 단계는 다시 하지 않는다.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
import uuid
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, insert, or_, select
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.agents import prompts
from app.agents.content import (
    MAX_PAIRS,
    DraftContent,
    EditedDraft,
    GeneratedDraft,
    IssueChecklist,
    PairVerdicts,
    StructuredFacts,
    apply_edit,
    apply_verdicts,
    link_citations,
    recheck_sources,
    report,
)
from app.agents.drafts import (
    VersionConflictError,
    content_sha256,
    current_reviewer,
    load_draft,
    update_draft,
    write_draft_audit,
)
from app.agents.entity_binding import FACTS, BindingError, to_aliases, unknown_tokens
from app.agents.states import RUN_STEPS, STOPPED, DraftStatus, InvalidDraftStateError, check_move
from app.aiconfig.config import AiConfig, load_config
from app.aiconfig.templates import VERIFY_SYSTEM, Stage
from app.citations.verifier import CitationVerifier
from app.core.auth import CurrentUser, ForbiddenError
from app.core.errors import AppError
from app.db.models import Document, DocumentChunk, DraftStep
from app.ingestion.documents import UnmaskedPiiError, reject_unmasked
from app.llm.errors import BudgetError, PiiLeakBlockedError, ProviderError
from app.llm.gateway import LLMGateway
from app.llm.types import LLMRequest, Message, Purpose, TaskScope
from app.qa.service import render_sources, searchable
from app.retrieval.search import HybridRetriever, RetrievedChunk

MAX_CALLS = 6  # 한 번의 작성(또는 수정)에서 부르는 LLM 횟수
_LLM_STEPS = 4
MAX_QUERIES = 8
MAX_SOURCES = 15
# 계약 조항을 다루려면 강행규정을 늘 함께 봐야 하는데, 조항 내용으로는 잘 찾아지지 않는다.
MANDATORY_RULE_QUERY = "법에 위반된 약정으로 임차인에게 불리한 것은 효력이 없다"
MANDATORY_RULES = 2  # 주택임대차보호법과 민법에 하나씩 있어 둘 다 앞자리에 둔다
MAX_PRECEDENTS = 3  # 판결 수. 조문 자리를 빼앗지 않게 따로 센다
# 한 판결의 여러 판시사항을 함께 담되 길이로 묶어 요청 상한을 지킨다. 가장 긴 셋이 들어가는 크기다.
MAX_PRECEDENT_BYTES = 11_600
SIGNATURE = "서명란"
# 첨부 문서는 검색 순위와 상관없이 넣는다. 순위로 고르면 보증금·기간 같은 조항이 법령에 밀려 빠진다.
MAX_ATTACHED_BYTES = 24_000
EDIT, REVISE = "USER_EDITING", "AI_REVISION"
_S = DraftStatus


class DraftBusyError(AppError):
    code = "DRAFT_BUSY"
    http_status = 409


class DraftMockModeError(AppError):
    code = "MOCK_MODE"
    http_status = 503


class DraftStepError(AppError):
    """같은 입력으로는 진행할 수 없는 오류. 초안은 FAILED 가 된다."""

    http_status = 502

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass
class _Run:
    """한 단계를 실행하는 동안의 상태."""

    row: Row[Any]
    step: DraftStatus  # 멈춘 초안이면 row.status 와 다르다(재개할 단계)
    user: CurrentUser
    attempt: int
    results: dict[str, dict[str, Any]]  # 단계별 마지막 성공 결과
    instruction: str | None
    revising: bool
    retries_left: int
    config: AiConfig  # 초안을 만들 때의 버전을 끝까지 쓴다
    retriever: HybridRetriever
    calls: int = 0

    @property
    def binding(self) -> dict[str, dict[str, str]]:
        binding: dict[str, dict[str, str]] = self.row.entity_binding_json
        return binding


@dataclass(frozen=True)
class _Outcome:
    result: dict[str, Any]
    input: dict[str, Any] = field(default_factory=dict)
    citation_report: dict[str, Any] | None = None
    content: DraftContent | None = None


@dataclass(frozen=True)
class LlmCall[T: BaseModel]:
    """단계별 LLM 호출 조건. 비용 상한을 미리 셈할 때도 같은 값을 쓴다."""

    schema: type[T]
    tier: Literal["main", "light"]
    stage: Stage | None  # None: 재검증. 지시문을 화면에서 고칠 수 없다.
    max_tokens: int

    def system(self, config: AiConfig) -> str:
        return config.system(self.stage) if self.stage else VERIFY_SYSTEM

    def request(
        self, prompt: str, config: AiConfig, *, step: str, billing: Billing, **kw: Any
    ) -> LLMRequest:
        return LLMRequest(
            purpose=billing.purpose,
            task_scope=billing.task_scope,
            step_name=step,
            tier=self.tier,
            system=self.system(config),
            messages=(Message(role="user", content=prompt),),
            max_output_tokens=self.max_tokens,
            response_schema=self.schema.model_json_schema(),
            # 평가·실측에 다른 모델의 결과가 섞이지 않게 한다.
            allow_fallback=billing.purpose is Purpose.DRAFT,
            **kw,
        )


@dataclass(frozen=True)
class Billing:
    """어느 상한으로 셀 호출인가. task_id 가 없으면 초안마다 따로 센다."""

    purpose: Purpose = Purpose.DRAFT
    task_scope: TaskScope = TaskScope.DRAFT_AGENT
    task_id: str | None = None


FACTS_CALL = LlmCall(StructuredFacts, "light", "facts", 4_000)
ISSUES_CALL = LlmCall(IssueChecklist, "main", "issues", 8_000)
# 추론까지 함께 센다. 더 늘리면 llm_request_timeout_seconds 안에 끝나지 않을 수 있다.
DRAFT_CALL = LlmCall(GeneratedDraft, "main", "draft", 20_000)
VERIFY_CALL = LlmCall(PairVerdicts, "light", None, 10_000)


class DraftWorkflowEngine:
    def __init__(
        self,
        engine: AsyncEngine,
        retriever: HybridRetriever,
        gateway: LLMGateway,
        billing: Billing | None = None,
    ) -> None:
        self._engine = engine
        self._retriever = retriever
        self._gateway = gateway
        self._billing = billing or Billing()

    # ── 실행 ─────────────────────────────────────────────────────────────────

    async def run(self, user: CurrentUser, draft_id: uuid.UUID) -> dict[str, Any]:
        # 잠금부터 잡으면 권한 없는 사람이 실행 중인지 알 수 있다.
        async with self._engine.connect() as conn:
            _check_runner(user, await load_draft(conn, draft_id))
        async with self._exclusive(draft_id):
            run = await self._begin(user, draft_id)
            try:
                outcome = await self._execute(run)
                # LLM 이 지어낸 번호가 개인정보 형식이면 저장하지 않는다.
                reject_unmasked(*_strings(outcome.result))
            except BudgetError as err:
                stop = {"error": err.code, "report": err.report.as_json()}
                return await self._stop(run, _S.PAUSED_BUDGET, stop)
            except (ProviderError, PiiLeakBlockedError, UnmaskedPiiError, DraftStepError) as err:
                return await self._stop(run, _S.FAILED, {"error": err.code})
            # 그 밖의 설정 오류(실호출 꺼짐·상한 미보정)는 상태를 바꾸지 않고 그대로 알린다.
            return await self._advance(run, outcome)

    @contextlib.asynccontextmanager
    async def _exclusive(self, draft_id: uuid.UUID) -> AsyncIterator[None]:
        """같은 단계를 동시에 돌려 비용이 두 번 드는 것을 막는다. 연결이 끊기면 저절로 풀린다."""
        key = func.hashtextextended(f"draft:{draft_id}", 0)
        async with self._engine.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            if not await conn.scalar(select(func.pg_try_advisory_lock(key))):
                raise DraftBusyError("이 초안은 이미 작성 중입니다")
            try:
                yield
            finally:
                await conn.execute(select(func.pg_advisory_unlock(key)))

    async def _begin(self, user: CurrentUser, draft_id: uuid.UUID) -> _Run:
        """실행할 단계만 정한다. 상태는 결과를 저장할 때 바꿔야 도중에 끊겨도 재개 지점이 남는다."""
        async with self._engine.connect() as conn:
            row = await load_draft(conn, draft_id)
            _check_runner(user, row)
            step = _S(row.status)
            if step in STOPPED:
                step = _S(row.resume_step)
                check_move(row.status, step, row.resume_step)
            elif step not in RUN_STEPS:
                raise InvalidDraftStateError(
                    f"지금 상태({row.status})에서는 실행할 단계가 없습니다"
                )
            history = await _history(conn, draft_id)
            config = await load_config(conn, row.config_id)
        results: dict[str, dict[str, Any]] = {}
        instruction, revising, retried = None, False, 0
        for past in history:
            if past.step_name in (EDIT, REVISE) or "error" in past.output_snapshot:
                retried = 0  # 사용자가 다시 시작할 때마다 새로 센다
            elif past.output_snapshot["calls"] > 1:
                retried += 1
            if past.step_name == REVISE:
                revising, instruction = True, past.input_snapshot["instruction"]
            if "result" in past.output_snapshot:
                results[past.step_name] = past.output_snapshot["result"]
        return _Run(
            row=row,
            step=step,
            user=user,
            attempt=1 + sum(p.step_name == step for p in history),
            results=results,
            instruction=instruction,
            revising=revising,
            retries_left=MAX_CALLS - _LLM_STEPS - retried,
            config=config,
            retriever=self._retriever.using(config.search),
        )

    async def _advance(self, run: _Run, outcome: _Outcome) -> dict[str, Any]:
        step = run.step
        following = (*RUN_STEPS[1:], _S.PENDING_REVIEWER_APPROVAL)[RUN_STEPS.index(step)]
        values: dict[str, Any] = {"status": following, "resume_step": None}
        if outcome.content is not None:
            stored = outcome.content.model_dump(mode="json")
            verified = step is _S.INDEPENDENT_VERIFICATION
            values |= {
                "final_draft_json": stored,
                "verified_content_sha256": content_sha256(stored) if verified else None,
            }
        await self._save(
            run,
            values,
            {"calls": run.calls, "result": outcome.result},
            input_snapshot=outcome.input,
            citation_report=outcome.citation_report,
        )
        return {"status": following, "resume_step": None, "stopped": None}

    async def _stop(self, run: _Run, status: DraftStatus, stop: dict[str, Any]) -> dict[str, Any]:
        step = run.step
        await self._save(run, {"status": status, "resume_step": step}, {"calls": run.calls, **stop})
        return {"status": status, "resume_step": step, "stopped": stop}

    async def _save(
        self,
        run: _Run,
        values: dict[str, Any],
        output: dict[str, Any],
        *,
        input_snapshot: dict[str, Any] | None = None,
        citation_report: dict[str, Any] | None = None,
    ) -> None:
        step, draft_id = run.step, run.row.id
        async with self._engine.begin() as conn:
            current = await load_draft(conn, draft_id, lock=True)
            if current.status in STOPPED:
                check_move(current.status, step, current.resume_step)
            elif current.status != step:
                raise InvalidDraftStateError("그사이 초안의 상태가 바뀌었습니다")
            check_move(step, values["status"])
            await conn.execute(
                insert(DraftStep).values(
                    draft_run_id=draft_id,
                    step_name=step,
                    attempt_no=run.attempt,
                    input_snapshot={
                        "prompt_version": prompts.PROMPT_VERSION,
                        "config": run.config.version_tag,
                        **(input_snapshot or {}),
                    },
                    output_snapshot=output,
                    citation_report=citation_report,
                )
            )
            await update_draft(conn, draft_id, **values)
            await write_draft_audit(
                conn,
                run.user,
                draft_id,
                "DRAFT_STEP_EXECUTED",
                step=step,
                status=values["status"],
                calls=run.calls,
                **({"error": output["error"]} if "error" in output else {}),
            )

    # ── 단계 ─────────────────────────────────────────────────────────────────

    async def _execute(self, run: _Run) -> _Outcome:
        match run.step:
            case _S.FACT_STRUCTURING:
                return await self._structure_facts(run)
            case _S.RETRIEVAL:
                return await self._retrieve(run)
            case _S.ISSUE_CHECKLIST:
                return await self._list_issues(run)
            case _S.DRAFT_GENERATION:
                return await self._generate(run)
            case _:
                return await self._verify(run)

    async def _structure_facts(self, run: _Run) -> _Outcome:
        facts = to_aliases(run.row.facts_masked, run.binding[FACTS])
        attached, _ = await self._attached(run, {})
        out = await self._ask(
            run,
            FACTS_CALL,
            prompts.facts_prompt(run.row.doc_type, facts, attached),
        )
        return _Outcome(out.model_dump(mode="json"))

    async def _retrieve(self, run: _Run) -> _Outcome:
        facts = StructuredFacts.model_validate(run.results[_S.FACT_STRUCTURING])
        queries = [q for q in (searchable(q).strip()[:300] for q in facts.queries) if q]
        queries = queries[:MAX_QUERIES] or [searchable(facts.dispute)[:300]]
        documents = [uuid.UUID(d) for d in run.row.attached_doc_ids]
        if documents:
            queries.append(MANDATORY_RULE_QUERY)
        scores: dict[uuid.UUID, float] = {}
        best: dict[uuid.UUID, int] = {}
        private: dict[uuid.UUID, float] = {}
        precedents: dict[uuid.UUID, RetrievedChunk] = {}
        confident = False
        for query in queries:
            encoded = await asyncio.to_thread(run.retriever.encode, query)
            async with self._engine.connect() as conn:
                # 첨부 문서는 따로 모두 넣으므로 공개 자료의 자리를 차지하지 않게 나눠 찾는다.
                found = await run.retriever.search(conn, encoded)
                if documents:
                    own = await run.retriever.search(conn, encoded, documents)
                    if query != MANDATORY_RULE_QUERY:
                        confident = confident or run.retriever.is_confident(own)
                    for rank, chunk in enumerate(own.chunks, 1):
                        if not chunk.is_public:
                            private[chunk.chunk_id] = private.get(chunk.chunk_id, 0.0) + 1 / rank
            if not run.retriever.is_confident(found):
                continue
            confident = confident or query != MANDATORY_RULE_QUERY
            # 서명란은 순위에서도 뺀다. 남겨 두면 뒤의 자료가 한 칸씩 밀린다.
            chunks = [c for c in found.chunks if not _is_signature(c)]
            precedents |= {c.chunk_id: c for c in chunks if c.is_precedent}
            # 조문을 적어 찾았는데 그 조문을 인용한 다른 조문이 1위가 되기도 한다.
            named = _named_articles(query, {c.title for c in chunks})
            for rank, chunk in enumerate(chunks, 1):
                mandatory = query == MANDATORY_RULE_QUERY and rank <= MANDATORY_RULES
                if mandatory or _is_named(chunk, named):
                    best[chunk.chunk_id] = 1
                best[chunk.chunk_id] = min(rank, best.get(chunk.chunk_id, rank))
                scores[chunk.chunk_id] = scores.get(chunk.chunk_id, 0.0) + 1 / (
                    run.retriever.config.rrf_k + rank
                )
        if not confident:
            raise DraftStepError("LOW_RETRIEVAL_CONFIDENCE", "관련 자료를 찾지 못했습니다")
        attached, omitted = await self._attached(run, private)
        names = [f"문서{n}" for n, d in enumerate(documents, 1) if d in omitted.values()]
        # 점수만 더하면 여러 질의에 두루 걸린 조문이 앞을 다 차지한다. 질의마다 1위부터 담는다.
        ranked = sorted(scores, key=lambda c: (best[c], -scores[c], str(c)))
        top = [c for c in ranked if c not in precedents][:MAX_SOURCES]
        top += _pick_precedents([precedents[c] for c in ranked if c in precedents])
        return _Outcome(
            {
                "chunk_ids": [str(c) for c in (*(a.chunk_id for a in attached), *top)],
                "omitted": len(omitted),
                "omitted_documents": names,
            },
            input={"queries": queries},
        )

    async def _attached(
        self, run: _Run, scores: Mapping[uuid.UUID, float]
    ) -> tuple[list[RetrievedChunk], dict[uuid.UUID, uuid.UUID]]:
        """첨부 문서의 청크를 문서 순서대로. 너무 길면 검색 점수가 높은 것부터 담는다.

        함께 돌려주는 것은 담지 못한 청크와 그 문서다.
        """
        order = {uuid.UUID(d): n for n, d in enumerate(run.row.attached_doc_ids)}
        async with self._engine.connect() as conn:
            found = await conn.execute(
                select(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.chunk_index)
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(
                    Document.id.in_(order),
                    Document.superseded_at.is_(None),
                    Document.uploaded_by == run.row.author_id,
                )
            )
            rows = sorted(found, key=lambda r: (order[r.document_id], r.chunk_index))
            if {r.document_id for r in rows} != set(order):
                raise DraftStepError("SOURCES_CHANGED", "첨부 문서가 바뀌었거나 쓸 수 없습니다")
            ids = [r.id for r in rows]
            chunks = _aliased(await self._retriever.load(conn, ids), run)
        kept: set[uuid.UUID] = set()
        left = MAX_ATTACHED_BYTES
        for chunk in sorted(chunks, key=lambda c: -scores.get(c.chunk_id, 0.0)):
            size = len(render_sources([chunk]).encode())
            if size <= left:
                kept.add(chunk.chunk_id)
                left -= size
        return [c for c in chunks if c.chunk_id in kept], {
            r.id: r.document_id for r in rows if r.id not in kept
        }

    async def _list_issues(self, run: _Run) -> _Outcome:
        facts = StructuredFacts.model_validate(run.results[_S.FACT_STRUCTURING])
        out = await self._ask(
            run,
            ISSUES_CALL,
            prompts.issues_prompt(
                run.row.doc_type,
                facts.facts,
                facts.missing_facts,
                _aliased(await self._chunks(run), run),
            ),
        )
        return _Outcome(out.model_dump(mode="json"))

    async def _generate(self, run: _Run) -> _Outcome:
        facts = StructuredFacts.model_validate(run.results[_S.FACT_STRUCTURING])
        checklist = IssueChecklist.model_validate(run.results[_S.ISSUE_CHECKLIST])
        missing = list(checklist.missing_facts)  # 첨부 문서까지 보고 정리한 목록
        found = run.results[_S.RETRIEVAL]
        if omitted := found.get("omitted"):
            names = ", ".join(found.get("omitted_documents", []))
            missing.append(
                f"첨부 문서가 길어 {omitted}개 구절은 초안에 반영하지 못했습니다"
                f"{f'({names})' if names else ''}. 직접 확인하세요."
            )
        chunks = await self._chunks(run)
        previous = run.row.final_draft_json if run.revising else None
        out = await self._ask(
            run,
            DRAFT_CALL,
            prompts.draft_prompt(
                run.row.doc_type,
                facts.facts,
                checklist.issues,
                missing,
                _aliased(chunks, run),
                previous=DraftContent.model_validate(previous) if previous else None,
                feedback=run.row.reviewer_feedback_masked,
                instruction=run.instruction,
            ),
        )
        verifier = CitationVerifier(
            {c.chunk_id: c.units for c in chunks},
            {
                uuid.UUID(key): {alias: token for token, alias in tokens.items()}
                for key, tokens in run.binding.items()
                if key != FACTS
            },
        )
        content, rejected = link_citations(
            out,
            verifier,
            run.binding,
            _known(run.binding),
            missing,
            prompts.DOC_NAMES[run.row.doc_type],
        )
        if not content.citations():
            raise DraftStepError(
                "CITATION_VERIFICATION_FAILED", "근거가 확인된 문단이 하나도 없습니다"
            )
        return _Outcome(
            content.model_dump(mode="json"),
            citation_report={
                **report(content, len(rejected)),
                "reject_reasons": [r.value for r in rejected],
            },
            content=content,
        )

    async def _verify(self, run: _Run) -> _Outcome:
        """1차 글자 대조를 다시 한 뒤, 작성 과정을 모르는 LLM 이 주장-구절 쌍만 보고 판정한다."""
        allowed = or_(
            Document.is_public_corpus,
            Document.id.in_([uuid.UUID(d) for d in run.row.attached_doc_ids]),
        )
        content = DraftContent.model_validate(run.row.final_draft_json)
        cited = {uuid.UUID(c.document_id) for _, c in content.citations()}
        async with self._engine.connect() as conn:
            rows = await conn.execute(
                select(
                    Document.id,
                    Document.masked_text,
                    Document.title,
                    Document.version,
                    Document.doc_type,
                    Document.is_public_corpus,
                ).where(Document.id.in_(cited), allowed)
            )
            documents = {str(r.id): r for r in rows}
        texts = {key: r.masked_text for key, r in documents.items()}
        labels = _labels(run) | {
            # 판례의 version 은 선고일이다.
            k: f"{r.title}({r.version})" if r.doc_type == "precedent" else r.title
            for k, r in documents.items()
            if r.is_public_corpus
        }
        content, removed = recheck_sources(content, texts, run.binding)
        if not content.sections:
            raise DraftStepError("CITATION_VERIFICATION_FAILED", "본문에 남은 문단이 없습니다")
        pairs = [
            (p.text, _source_label(labels[c.document_id], c.canonical_citation_id), c.quote)
            for p, c in content.citations()
        ]
        truncated = max(0, len(pairs) - MAX_PAIRS)
        pairs = pairs[:MAX_PAIRS]
        verdicts = PairVerdicts(results=[])
        if pairs:
            verdicts = await self._ask(
                run,
                VERIFY_CALL,
                prompts.verify_prompt(pairs),
            )
        content = apply_verdicts(content, verdicts.results)
        return _Outcome(
            verdicts.model_dump(mode="json"),
            citation_report={**report(content, removed), "truncated_pairs": truncated},
            content=content,
        )

    async def _chunks(self, run: _Run) -> list[RetrievedChunk]:
        ids = [uuid.UUID(c) for c in run.results[_S.RETRIEVAL]["chunk_ids"]]
        async with self._engine.connect() as conn:
            chunks = await self._retriever.load(conn, ids)
        if len(chunks) != len(ids):
            raise DraftStepError("SOURCES_CHANGED", "찾아 둔 자료가 바뀌었습니다")
        return chunks

    async def _ask[T: BaseModel](
        self,
        run: _Run,
        call: LlmCall[T],
        prompt: str,
    ) -> T:
        """형식이 틀린 응답만 한 번 더 묻는다."""
        while True:
            retry = run.calls > 0
            # 다시 시도할 때 캐시에 남은 같은 실패 응답을 받지 않게 한다.
            version = prompts.PROMPT_VERSION + (f"#{run.attempt}" if run.attempt > 1 else "")
            run.calls += 1
            result = await self._gateway.complete(
                call.request(
                    prompt + (prompts.RETRY_NOTE if retry else ""),
                    run.config,
                    step=run.step,
                    billing=self._billing,
                    task_id=self._billing.task_id or str(run.row.id),
                    prompt_version=version,
                    user_id=run.user.id,
                )
            )
            if result.source == "mock":
                raise DraftMockModeError("모의(mock) 모드에서는 초안을 작성하지 않습니다")
            if not result.is_complete:
                raise DraftStepError("LLM_RESPONSE_INCOMPLETE", "AI 응답이 끝까지 오지 않았습니다")
            try:
                return call.schema.model_validate_json(result.text)
            except ValidationError:
                if retry or run.retries_left <= 0:
                    raise DraftStepError(
                        "LLM_RESPONSE_INVALID", "AI 응답 형식이 맞지 않습니다"
                    ) from None

    # ── 수정 ─────────────────────────────────────────────────────────────────

    async def check_editable(
        self, user: CurrentUser, draft_id: uuid.UUID, target: DraftStatus
    ) -> None:
        """글을 검사하기 전에 권한·상태 오류부터 알린다."""
        async with self._engine.connect() as conn:
            await _for_edit(conn, user, draft_id, target, lock=False)

    async def edit(
        self, user: CurrentUser, draft_id: uuid.UUID, edited: EditedDraft, expected_sha256: str
    ) -> None:
        """직접 수정한 초안은 반드시 독립 재검증부터 다시 거친다."""
        async with self._engine.begin() as conn:
            row = await _for_edit(conn, user, draft_id, _S.USER_EDITING)
            check_move(_S.USER_EDITING, _S.INDEPENDENT_VERIFICATION)
            if content_sha256(row.final_draft_json) != expected_sha256:
                raise VersionConflictError("그사이 초안이 바뀌었습니다. 다시 불러와 주세요")
            if unknown_tokens("\n".join(edited.texts()), _known(row.entity_binding_json)):
                raise BindingError("이 초안에 없는 가명 표기가 들어 있습니다")
            current = DraftContent.model_validate(row.final_draft_json)
            ids = {c.id for _, c in current.citations()}
            if any(set(p.citation_ids) - ids for s in edited.sections for p in s.paragraphs):
                raise BindingError("이 초안에 없는 인용이 들어 있습니다")
            content = apply_edit(current, edited).model_dump(mode="json")
            await _mark(conn, user, draft_id, EDIT, {"previous_sha256": expected_sha256})
            await update_draft(
                conn,
                draft_id,
                status=_S.INDEPENDENT_VERIFICATION,
                final_draft_json=content,
                verified_content_sha256=None,
                # 반려된 뒤 역할이 바뀐 사람에게 묶여 아무도 못 보는 초안이 되지 않게 한다.
                reviewer_id=await current_reviewer(conn, row.reviewer_id),
            )

    async def revise(
        self, user: CurrentUser, draft_id: uuid.UUID, instruction_masked: str | None
    ) -> None:
        """반려된 초안을 검토 의견대로 AI 가 다시 쓰게 한다. 앞 단계 결과는 그대로 쓴다."""
        async with self._engine.begin() as conn:
            row = await _for_edit(conn, user, draft_id, _S.DRAFT_GENERATION)
            await _mark(conn, user, draft_id, REVISE, {"instruction": instruction_masked})
            await update_draft(
                conn,
                draft_id,
                status=_S.DRAFT_GENERATION,
                verified_content_sha256=None,
                reviewer_id=await current_reviewer(conn, row.reviewer_id),
            )


def _check_runner(user: CurrentUser, row: Row[Any]) -> None:
    assigned = user.role == "reviewer" and row.reviewer_id == user.id
    if row.author_id != user.id and not assigned:
        raise ForbiddenError("이 초안을 진행할 권한이 없습니다")


async def _for_edit(
    conn: AsyncConnection,
    user: CurrentUser,
    draft_id: uuid.UUID,
    target: DraftStatus,
    *,
    lock: bool = True,
) -> Row[Any]:
    row = await load_draft(conn, draft_id, lock=lock)
    if row.author_id != user.id:
        raise ForbiddenError("작성자만 초안을 고칠 수 있습니다")
    if row.status in RUN_STEPS or row.status in STOPPED:
        raise InvalidDraftStateError("작성 중인 초안은 고칠 수 없습니다")
    check_move(row.status, target)
    return row


async def _history(conn: AsyncConnection, draft_id: uuid.UUID) -> Sequence[Row[Any]]:
    rows = await conn.execute(
        select(
            DraftStep.step_name,
            DraftStep.attempt_no,
            DraftStep.input_snapshot,
            DraftStep.output_snapshot,
        )
        .where(DraftStep.draft_run_id == draft_id)
        .order_by(DraftStep.created_at, DraftStep.attempt_no, DraftStep.id)
    )
    return rows.all()


async def _mark(
    conn: AsyncConnection, user: CurrentUser, draft_id: uuid.UUID, kind: str, data: dict[str, Any]
) -> None:
    past = await _history(conn, draft_id)
    await conn.execute(
        insert(DraftStep).values(
            draft_run_id=draft_id,
            step_name=kind,
            attempt_no=1 + sum(p.step_name == kind for p in past),
            input_snapshot=data,
            output_snapshot={"calls": 0},
        )
    )
    await write_draft_audit(conn, user, draft_id, "DRAFT_MODIFIED", kind=kind)


def _known(binding: dict[str, dict[str, str]]) -> set[str]:
    return {alias for tokens in binding.values() for alias in tokens.values()}


def _labels(run: _Run) -> dict[str, str]:
    return {key: f"문서{n}" for n, key in enumerate(run.row.attached_doc_ids, 1)}


def _named_articles(query: str, titles: Iterable[str]) -> set[tuple[str, str]]:
    """`민법 제654조 및 제615조` → {(민법, 제654조), (민법, 제615조)}. titles: 찾은 법령의 이름"""
    # 이름이 긴 법부터 견준다. `방법`·`불법` 같은 낱말을 법으로 읽지 않게 찾은 이름만 쓴다.
    laws = {"".join(t.split()): t for t in sorted(titles, key=len, reverse=True)}
    names = "|".join(r"\s*".join(map(re.escape, name)) for name in laws)
    named, law = set(), ""
    for name, article in re.findall(rf"({names})|(제\d+조(?:의\d+)?)", query):
        if name:
            law = laws["".join(name.split())]
        elif article:
            named.add((law, article))
    return named


def _is_named(chunk: RetrievedChunk, named: set[tuple[str, str]]) -> bool:
    """부칙의 같은 번호 조문은 `…:부칙9:제3조` 라 걸리지 않는다."""
    return any((chunk.title, u.canonical_id.split(":")[3]) in named for u in chunk.units)


def _is_signature(chunk: RetrievedChunk) -> bool:
    """이름·날짜를 적는 칸뿐이라 근거가 되지 못한다."""
    return {u.canonical_id.split(":")[3] for u in chunk.units} == {SIGNATURE}


def _pick_precedents(ranked: Iterable[RetrievedChunk]) -> list[uuid.UUID]:
    """판결은 앞에서부터 `MAX_PRECEDENTS`건, 길이는 모두 `MAX_PRECEDENT_BYTES`까지"""
    picked: list[uuid.UUID] = []
    cases: set[uuid.UUID] = set()
    left = MAX_PRECEDENT_BYTES
    for chunk in ranked:
        size = len(render_sources([chunk]).encode())
        if size <= left and (chunk.document_id in cases or len(cases) < MAX_PRECEDENTS):
            cases.add(chunk.document_id)
            picked.append(chunk.chunk_id)
            left -= size
    return picked


def _source_label(title: str, canonical_id: str) -> str:
    """`contract:{문서}:v1:제5조:제1항` → `문서1 제5조 제1항`"""
    return " ".join([title, *canonical_id.split(":")[3:]])


def _aliased(chunks: Sequence[RetrievedChunk], run: _Run) -> list[RetrievedChunk]:
    """비공개 문서의 가명을 별칭으로 바꾼다. 제목의 가명은 본문과 따로 매긴 것이라 쓰지 않는다."""
    labels = _labels(run)
    return [
        c
        if c.is_public
        else replace(
            c,
            title=labels[str(c.document_id)],
            content=to_aliases(c.content, run.binding[str(c.document_id)]),
        )
        for c in chunks
    ]


# LLM 이 쓴 글이 아닌 값. 식별자·해시의 숫자가 전화번호 등으로 잘못 잡힌다.
_NOT_WRITTEN = frozenset(
    {"chunk_ids", "document_id", "canonical_citation_id", "span_sha256", "quoted_text", "quote"}
)


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for k, v in value.items() if k not in _NOT_WRITTEN for s in _strings(v)]
    return [s for v in value for s in _strings(v)] if isinstance(value, list) else []
