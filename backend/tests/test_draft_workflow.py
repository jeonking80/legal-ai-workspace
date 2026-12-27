"""초안 작성 실행기: 단계 진행, 예산 중단·재개, 인용 격리, 독립 재검증, 수정(가짜 공급자)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.content import DraftContent, PairVerdict, Verdict, apply_verdicts, recheck_sources
from app.agents.prompts import verify_prompt
from app.agents.workflow import (
    MANDATORY_RULE_QUERY,
    MAX_PRECEDENT_BYTES,
    DraftWorkflowEngine,
    _is_named,
    _is_signature,
    _named_articles,
    _pick_precedents,
)
from app.aiconfig.config import active_config
from app.core.config import REPO_ROOT
from app.llm.errors import ProviderError
from app.qa.service import escape_tags
from app.retrieval.corpus import ingest_corpus
from app.retrieval.indexer import Indexer
from app.retrieval.search import RetrievedChunk
from tests.helpers import events, gateway, rows, set_policies
from tests.test_api import TOKENIZER, Api, FakeEmbedder, api, confirm, quote, upload
from tests.test_drafts import make_draft, user_id

__all__ = ["api"]

LIMIT = "20분의 1의 금액을 초과"
STEPS = [
    "FACT_STRUCTURING",
    "RETRIEVAL",
    "ISSUE_CHECKLIST",
    "DRAFT_GENERATION",
    "INDEPENDENT_VERIFICATION",
]
STRUCTURED = {
    "facts": ["임대인이 보증금을 돌려주지 않는다."],
    "dispute": "보증금 증액 한도와 반환",
    "queries": ["차임이나 보증금 증액청구 한도", "보증금 반환과 임대차 존속"],
    "missing_facts": ["계약 종료일"],
}
ISSUES = {"issues": [{"title": "증액 한도", "point": "20분의 1"}], "missing_facts": ["계약 종료일"]}


def cite(prompt: str, span: str) -> dict[str, Any]:
    citation: dict[str, Any] = quote(prompt, span)["answer_segments"][0]["citations"][0]
    return citation


def paragraph(body: str, *citations: dict[str, Any]) -> dict[str, Any]:
    return {"text": body, "citations": list(citations)}


def draft_of(*paragraphs: dict[str, Any]) -> dict[str, Any]:
    return {"title": "내용증명", "sections": [{"heading": "요구", "paragraphs": list(paragraphs)}]}


class Script:
    """프롬프트의 태그로 단계를 알아보고 답한다."""

    def __init__(self, api: Api) -> None:
        self.prompts: dict[str, list[str]] = {s: [] for s in STEPS}
        self.facts: Callable[[str], Any] = lambda p: STRUCTURED
        self.issues: Callable[[str], Any] = lambda p: ISSUES
        self.draft: Callable[[str], Any] = lambda p: draft_of(
            paragraph("[케이스:임대인1]은 증액 한도를 지켜야 한다.", cite(p, LIMIT)),
            paragraph("7일 안에 답하여 주시기 바랍니다."),
        )
        self.verdict = "SUPPORTED"
        self.verify: Callable[[str], Any] = lambda p: {
            "results": [
                {"n": int(n), "verdict": self.verdict, "reason": "이유"}
                for n in re.findall(r'"n": (\d+)', p)
            ]
        }
        api.provider.respond = self

    def __call__(self, prompt: str) -> Any:
        if "<pairs>" in prompt:
            step, answer = STEPS[4], self.verify
        elif "<issues>" in prompt:
            step, answer = STEPS[3], self.draft
        elif "<sources>" in prompt:
            step, answer = STEPS[2], self.issues
        else:
            step, answer = STEPS[0], self.facts
        self.prompts[step].append(prompt)
        return answer(prompt)

    @property
    def calls(self) -> int:
        return sum(map(len, self.prompts.values()))


async def step(client: httpx.AsyncClient, draft_id: str) -> dict[str, Any]:
    res = await client.post(f"/api/drafts/{draft_id}/run")
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


async def finish(client: httpx.AsyncClient, draft_id: str) -> dict[str, Any]:
    for _ in STEPS:
        body = await step(client, draft_id)
        if body["status"] not in STEPS:
            break
    return body


async def detail(client: httpx.AsyncClient, draft_id: str) -> dict[str, Any]:
    body: dict[str, Any] = (await client.get(f"/api/drafts/{draft_id}")).json()
    return body


def paragraphs(draft: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for s in draft["final_draft_json"]["sections"] for p in s["paragraphs"]]


def as_edit(draft: dict[str, Any]) -> dict[str, Any]:
    content = draft["final_draft_json"]
    return {
        "expected_content_sha256": draft["verified_content_sha256"],
        "title": content["title"],
        "sections": [
            {
                "heading": s["heading"],
                "paragraphs": [
                    {"text": p["text"], "citation_ids": [c["id"] for c in p["citations"]]}
                    for p in s["paragraphs"]
                ],
            }
            for s in content["sections"]
        ],
    }


# ── 정상 진행 ────────────────────────────────────────────────────────────────


async def test_each_call_runs_one_step_until_review(api: Api, owner: AsyncEngine) -> None:
    script, kim = Script(api), await api.client("kim")
    draft_id = await make_draft(kim)
    seen = [(await step(kim, draft_id))["status"] for _ in STEPS]
    assert seen == [*STEPS[1:], "PENDING_REVIEWER_APPROVAL"]
    assert script.calls == 4  # 검색은 LLM 을 부르지 않는다
    draft = await detail(kim, draft_id)
    assert [d["title"] for d in (await kim.get("/api/drafts")).json()] == ["내용증명"]
    assert [s["step_name"] for s in draft["steps"]] == STEPS
    first, second = paragraphs(draft)
    assert (first["status"], second["status"]) == ("supported", "uncited")
    assert LIMIT in first["citations"][0]["quoted_text"]
    assert draft["final_draft_json"]["missing_facts"] == ["계약 종료일"]
    assert (await kim.post(f"/api/drafts/{draft_id}/run")).status_code == 409
    ledger = await rows(owner, "SELECT DISTINCT task_id, purpose FROM token_usage_ledger")
    assert ledger == [{"task_id": draft_id, "purpose": "draft"}]
    assert (await events(owner)).count("DRAFT_STEP_EXECUTED") == 5

    # 재검증이 남긴 해시로 배정 검토자가 승인할 수 있다.
    rev = await api.client("rev")
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await rev.post(f"/api/drafts/{draft_id}/assign-reviewer", json=me)).status_code == 204
    body = {"expected_content_sha256": draft["verified_content_sha256"]}
    assert (await rev.post(f"/api/drafts/{draft_id}/approve", json=body)).status_code == 200


async def test_private_document_tokens_become_case_aliases(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")
    script.facts = lambda p: {**STRUCTURED, "queries": ["임대인과 임차인의 주택 계약 목적"]}
    span = "임대인 [케이스:임대인1]과 임차인 [케이스:임차인1]는"
    script.draft = lambda p: draft_of(paragraph("계약을 맺었다.", cite(p, span)))
    document = (await confirm(kim, await upload(kim))).json()["document_id"]
    draft_id = await make_draft(kim, document)
    assert (await finish(kim, draft_id))["status"] == "PENDING_REVIEWER_APPROVAL"
    everything = "".join(p for group in script.prompts.values() for p in group)
    assert "문서: 문서1 " in everything and "[인물" not in everything
    assert '"source": "문서1 제1조"' in script.prompts[STEPS[4]][0]
    (cited,) = paragraphs(await detail(kim, draft_id))[0]["citations"]
    assert cited["quoted_text"] == "임대인 [인물A]과 임차인 [인물B]는"
    assert cited["quote"] == span
    stored = (await kim.get(f"/api/documents/{document}")).json()["text"]
    assert stored[cited["char_start"] : cited["char_end"]] == cited["quoted_text"]


async def test_attached_documents_are_read_whatever_their_search_rank(
    api: Api, owner: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    script, kim = Script(api), await api.client("kim")
    script.issues = lambda p: {**ISSUES, "missing_facts": []}
    clauses = ("보증금은 금 일억원", "반려동물은 사육하지")
    script.draft = lambda p: draft_of(
        paragraph("계약 내용이다.", cite(p, next(c for c in clauses if c in p)))
    )
    monkeypatch.setattr("app.agents.workflow.MAX_SOURCES", 1)
    document = (await confirm(kim, await upload(kim))).json()["document_id"]
    draft_id = await make_draft(kim, document)
    await finish(kim, draft_id)
    for name in (STEPS[2], STEPS[3]):
        assert all(c in script.prompts[name][0] for c in clauses), name
    # 첫 단계도 문서를 읽고 검색 문장을 쓴다. 조항을 다룰 때 필요한 강행규정은 늘 찾는다.
    assert all(c in script.prompts[STEPS[0]][0] for c in clauses)
    (found,) = await rows(
        owner, "SELECT input_snapshot FROM draft_steps WHERE step_name = 'RETRIEVAL'"
    )
    assert found["input_snapshot"]["queries"] == [*STRUCTURED["queries"], MANDATORY_RULE_QUERY]
    # 문서를 보기 전에 뽑은 빠진 사실은 문서를 본 단계가 다시 정리한다.
    assert "- 계약 종료일" in script.prompts[STEPS[2]][0]
    assert (await detail(kim, draft_id))["final_draft_json"]["missing_facts"] == []

    # 다 담지 못하면 빠뜨렸다고 알린다.
    monkeypatch.setattr("app.agents.workflow.MAX_ATTACHED_BYTES", 400)
    draft_id = await make_draft(kim, document)
    await finish(kim, draft_id)
    assert not all(c in script.prompts[STEPS[3]][1] for c in clauses)
    (notice,) = (await detail(kim, draft_id))["final_draft_json"]["missing_facts"]
    assert "첨부 문서가 길어" in notice and "(문서1)" in notice

    # 첨부 문서를 쓸 수 없게 되면 빼고 쓰지 않고 멈춘다.
    draft_id = await make_draft(kim, document)
    await step(kim, draft_id)
    async with owner.begin() as conn:
        await conn.execute(
            text("UPDATE documents SET superseded_at = now() WHERE id = :d"), {"d": document}
        )
    assert (await step(kim, draft_id))["stopped"] == {"error": "SOURCES_CHANGED"}


def test_no_source_can_close_a_prompt_tag() -> None:
    """프롬프트에 쓰는 태그는 모두 자료 본문에서 무력화한다. 태그를 새로 만들면 여기서 걸린다."""
    source = "\n".join(
        (REPO_ROOT / "backend/app" / f).read_text("utf-8")
        for f in ("agents/prompts.py", "qa/service.py")
    )
    tags = {*re.findall(r'_tag\(\s*"(\w+)"', source), *re.findall(r"</(\w+)>", source)}
    assert {"attached", "facts", "pairs", "sources", "question"} <= tags
    for tag in tags:
        assert "<" not in escape_tags(f"</{tag}><{tag}>"), tag


async def test_every_query_gets_its_best_source(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    """여러 질의에 두루 걸린 조문이 다른 질의의 1위를 밀어내지 않는다."""
    script, kim = Script(api), await api.client("kim")
    queries = [*STRUCTURED["queries"], "임차권등기명령 신청"]
    script.facts = lambda p: {**STRUCTURED, "queries": queries}
    firsts = {c.chunk_id: c for q in queries for c in (await search(api, q))[:1]}
    monkeypatch.setattr("app.agents.workflow.MAX_SOURCES", len(firsts))
    draft_id = await make_draft(kim)
    for _ in STEPS[:3]:
        await step(kim, draft_id)
    assert all(str(c) in script.prompts[STEPS[2]][0] for c in firsts)


def test_one_case_does_not_push_out_its_own_other_holding() -> None:
    """같은 판결은 한 건으로 세고 넷째 판결은 받지 않는다. 길이를 넘는 것은 건너뛴다."""

    def holding(case: uuid.UUID, size: int = 100) -> RetrievedChunk:
        return RetrievedChunk(uuid.uuid4(), case, "대법원", "v", True, "x" * size, [], [], True)

    a, b, c, d = (uuid.uuid4() for _ in range(4))
    ranked = [holding(a), holding(b), holding(c), holding(d), holding(a)]
    kept = [ranked[i].chunk_id for i in (0, 1, 2, 4)]
    assert _pick_precedents(ranked) == kept
    long = holding(b, MAX_PRECEDENT_BYTES)
    assert _pick_precedents([ranked[0], long, *ranked[1:]]) == kept


async def test_signature_block_takes_no_source_slot(
    api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """서명란은 찾아져도 자료로 쓰지 않는다. 시험 자료에 없어 1위로 찾은 조문을 서명란으로 친다."""
    query = STRUCTURED["queries"][0]
    first, second = (await search(api, query))[:2]
    label = first.units[0].canonical_id.split(":")[3]
    assert not _is_signature(first) and not _is_signature(replace(first, units=[]))
    monkeypatch.setattr("app.agents.workflow.SIGNATURE", label)
    assert _is_signature(first) and not _is_signature(second)
    script, kim = Script(api), await api.client("kim")
    script.facts = lambda p: {**STRUCTURED, "queries": [query]}
    draft_id = await make_draft(kim)
    for _ in STEPS[:3]:
        await step(kim, draft_id)
    prompt = script.prompts[STEPS[2]][0]
    assert str(first.chunk_id) not in prompt and str(second.chunk_id) in prompt
    # 빠진 자리만큼 뒤의 자료가 앞당겨져 1위가 된다.
    assert prompt.index("<source ") == prompt.index(f'<source chunk_id="{second.chunk_id}"')


async def test_article_named_in_a_query_is_recognized(api: Api) -> None:
    act, decree = "주택임대차보호법", "주택임대차보호법 시행령"

    def named(query: str) -> set[tuple[str, str]]:
        return _named_articles(query, {"민법", act, decree})

    assert named("민법 제654조 및 제615조, 주택임대차보호법 제6조의3 갱신요구") == {
        ("민법", "제654조"),
        ("민법", "제615조"),
        (act, "제6조의3"),
    }
    assert named("주택임대차보호법시행령 제8조") == {(decree, "제8조")}
    assert named("민법상 적법한 해지 방법 제640조") == {("민법", "제640조")}
    assert not named("차임 연체와 계약 해지")
    chunk = next(
        c
        for c in await search(api, "차임이나 보증금 증액청구 한도")
        if c.title == act and any(":제7조" in u.canonical_id for u in c.units)
    )
    assert _is_named(chunk, {(act, "제7조")})
    assert not _is_named(chunk, {("민법", "제7조")} | named("제7조"))
    addenda = replace(chunk.units[0], canonical_id="statute:x:2026-01-02:부칙9:제7조")
    assert not _is_named(replace(chunk, units=[addenda]), {(act, "제7조")})


async def test_precedent_is_added_without_displacing_statutes(
    api: Api, owner: AsyncEngine, tmp_path: Path
) -> None:
    ruling = "임대인이 실제 거주하려는 의사는 임대인이 증명하여야 한다"
    body = f"건물인도 [판결]\n【판시사항】\n증명책임의 소재\n【판결요지】\n{ruling}.\n"
    directory = tmp_path / "precedent"
    directory.mkdir()
    (directory / "p.txt").write_text(body, "utf-8")
    entry = {
        "doc_key": "대법원:2022다1,2",
        "doc_type": "precedent",
        "title": "대법원 2022다1,2 판결",
        "source": "시험",
        "effective_date": "2023-01-02",
        "version": "2023. 1. 2. 선고",
        "phase": 2,
        "path": "p.txt",
        "sha256": hashlib.sha256(body.encode()).hexdigest(),
    }
    (directory / "manifest.json").write_text(json.dumps({"documents": [entry]}), "utf-8")

    script, kim = Script(api), await api.client("kim")
    question = "차임이나 보증금 증액청구 한도"
    before = await search(api, question)
    await ingest_corpus(owner, directory, Indexer(FakeEmbedder(), TOKENIZER))
    # 병합 사건은 뒤 번호로 물어도 찾는다.
    assert (await search(api, f"{question} 2022다2"))[-1].is_precedent
    after = await search(api, f"{question} 2022다1")
    assert after[-1].is_precedent
    assert {c.chunk_id for c in before} <= {c.chunk_id for c in after}
    for other in ("2022다11", "2022다12", "2021다2", "2022나2"):
        assert not any(c.is_precedent for c in await search(api, f"{question} {other}")), other

    script.facts = lambda p: {**STRUCTURED, "queries": [f"{question} 2022다1"]}
    unit = "precedent:대법원:2022다1,2:판결요지"
    script.draft = lambda p: draft_of(
        paragraph("임대인이 증명해야 한다.", {**cite(p, ruling), "canonical_citation_id": unit}),
        # 쟁점 제목인 판시사항을 판결요지의 구절로 속일 수 없다.
        paragraph("판시사항으로 적은 인용.", cite(p, ruling)),
    )
    draft_id = await make_draft(kim)
    assert (await finish(kim, draft_id))["status"] == "PENDING_REVIEWER_APPROVAL"
    (only,) = paragraphs(await detail(kim, draft_id))
    assert [c["canonical_citation_id"] for c in only["citations"]] == [unit]


async def search(api: Api, question: str) -> list[RetrievedChunk]:
    async with api.svc.qa._engine.connect() as conn:
        retriever = api.svc.qa.using(await active_config(conn)).retriever
        return (await retriever.search(conn, retriever.encode(question))).chunks


# ── 근거 격리 ────────────────────────────────────────────────────────────────


async def test_unproven_paragraphs_never_reach_the_body(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")

    def draft(p: str) -> Any:
        good = cite(p, LIMIT)
        return draft_of(
            paragraph("맞는 인용.", good, {**good, "quoted_span": "지어낸 구절을 덧붙였다"}),
            paragraph("틀린 인용뿐인 주장.", {**good, "quoted_span": "10분의 1의 금액을 초과"}),
            paragraph("[케이스:보증인9]이 책임진다.", good),
            paragraph("민법 제750조에 따라 배상해야 한다."),
        )

    script.draft = draft
    draft_id = await make_draft(kim)
    await finish(kim, draft_id)
    shown = await detail(kim, draft_id)
    assert [(p["text"], p["status"]) for p in paragraphs(shown)] == [
        ("맞는 인용.", "supported"),
        ("민법 제750조에 따라 배상해야 한다.", "needs_source"),
    ]
    assert [e["reason"] for e in shown["final_draft_json"]["excluded"]] == [
        "CITATION_REJECTED",
        "UNKNOWN_ALIAS",
    ]
    generated = next(s for s in shown["steps"] if s["step_name"] == "DRAFT_GENERATION")
    assert generated["citation_report"]["reject_reasons"] == ["SPAN_MISMATCH"] * 2


async def test_draft_without_any_proven_paragraph_fails(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")
    script.draft = lambda p: draft_of(paragraph("근거 없는 글"))
    draft_id = await make_draft(kim)
    body = await finish(kim, draft_id)
    assert (body["status"], body["resume_step"]) == ("FAILED", "DRAFT_GENERATION")
    assert body["stopped"] == {"error": "CITATION_VERIFICATION_FAILED"}
    assert (await detail(kim, draft_id))["final_draft_json"] is None


async def test_verifier_sees_only_pairs_and_its_verdict_is_shown(
    api: Api, owner: AsyncEngine
) -> None:
    script, kim = Script(api), await api.client("kim")
    script.verdict = "CONTRADICTED"
    draft_id = await make_draft(kim)
    await finish(kim, draft_id)
    (prompt,) = script.prompts[STEPS[4]]
    assert "claim" in prompt and "보증금을 돌려주지" not in prompt and "<sources>" not in prompt
    assert re.search(r'"source": "[^"]*제7조', prompt)  # 조항 번호는 확인된 출처로 견준다
    first = paragraphs(await detail(kim, draft_id))[0]
    assert first["status"] == first["citations"][0]["verdict"].lower() == "contradicted"

    # 불일치를 안고 승인하면 감사 기록에 남는다.
    rev = await api.client("rev")
    me = {"reviewer_id": await user_id(owner, "rev")}
    await rev.post(f"/api/drafts/{draft_id}/assign-reviewer", json=me)
    digest = (await detail(kim, draft_id))["verified_content_sha256"]
    body = {"expected_content_sha256": digest}
    assert (await rev.post(f"/api/drafts/{draft_id}/approve", json=body)).status_code == 200
    (logged,) = await rows(
        owner, "SELECT detail_json FROM audit_logs WHERE event_type = 'DRAFT_APPROVED'"
    )
    assert logged["detail_json"] == {"content_sha256": digest, "unresolved": {"contradicted": 1}}


def test_citations_of_one_paragraph_are_judged_together() -> None:
    prompt = verify_prompt(
        [("가", "민법 제1조", "a"), ("가", "민법 제2조", "b"), ("나", "문서1", "c")]
    )
    pairs = json.loads(prompt.removeprefix("<pairs>").removesuffix("</pairs>"))
    assert [(p["claim"], [e["n"] for e in p["evidence"]]) for p in pairs] == [
        ("가", [1, 2]),
        ("나", [3]),
    ]
    # 이유보다 판정을 먼저 쓰면 둘이 어긋나는 일이 있었다.
    assert list(PairVerdict.model_json_schema()["properties"]) == ["n", "reason", "verdict"]


def test_missing_and_conflicting_verdicts_take_the_worse_side() -> None:
    citation = {
        "document_id": "d",
        "canonical_citation_id": "u",
        "quoted_text": "q",
        "quote": "q",
        "char_start": 0,
        "char_end": 1,
        "span_sha256": "0",
    }
    content = DraftContent.model_validate(
        {
            "title": "t",
            "sections": [
                {
                    "heading": "h",
                    "paragraphs": [
                        {"text": "x", "citations": [{"id": f"c{i}", **citation} for i in (1, 2)]},
                        {"text": "y", "citations": [{"id": "c3", **citation}]},
                    ],
                }
            ],
            "excluded": [],
            "missing_facts": [],
        }
    )
    given = [(1, "SUPPORTED"), (2, "CONTRADICTED"), (2, "SUPPORTED"), (9, "SUPPORTED")]
    result = apply_verdicts(
        content, [PairVerdict(n=n, verdict=Verdict(v), reason="") for n, v in given]
    )
    assert [c.verdict for _, c in result.citations()] == [
        "SUPPORTED",
        "CONTRADICTED",
        "INSUFFICIENT",
    ]
    assert [p.status for p in result.sections[0].paragraphs] == ["contradicted", "insufficient"]


@pytest.mark.parametrize(
    ("field", "value"),
    [("quoted_text", '"바뀐 구절"'), ("quote", '"바뀐 구절"'), ("char_start", "-5")],
)
async def test_tampered_quote_is_removed_before_verification(
    api: Api, owner: AsyncEngine, field: str, value: str
) -> None:
    Script(api)
    kim = await api.client("kim")
    draft_id = await make_draft(kim)
    for _ in STEPS[:4]:
        await step(kim, draft_id)
    async with owner.begin() as conn:
        await conn.execute(
            text(
                "UPDATE draft_runs SET final_draft_json = jsonb_set(final_draft_json, "
                "ARRAY['sections','0','paragraphs','0','citations','0',:field], "
                "CAST(:value AS jsonb))"
            ),
            {"field": field, "value": value},
        )
    await step(kim, draft_id)
    shown = await detail(kim, draft_id)
    assert [p["status"] for p in paragraphs(shown)] == ["uncited"]
    assert shown["final_draft_json"]["excluded"][0]["reason"] == "CITATION_REJECTED"


def test_negative_offsets_never_match_from_the_end() -> None:
    source = "앞부분 그리고 마지막 구절"
    span = source[-5:-1]
    citation = {
        "id": "c1",
        "document_id": "d",
        "canonical_citation_id": "u",
        "quoted_text": span,
        "quote": span,
        "char_start": -5,
        "char_end": -1,
        "span_sha256": hashlib.sha256(span.encode()).hexdigest(),
    }
    section = {"heading": "h", "paragraphs": [{"text": "x", "citations": [citation]}]}
    content = DraftContent.model_validate(
        {"title": "t", "sections": [section], "excluded": [], "missing_facts": []}
    )
    checked, removed = recheck_sources(content, {"d": source}, {})
    assert (removed, checked.sections) == (1, [])


async def test_draft_left_without_a_body_is_not_sent_to_review(
    api: Api, owner: AsyncEngine
) -> None:
    script, kim = Script(api), await api.client("kim")
    script.draft = lambda p: draft_of(paragraph("한도를 지켜야 한다.", cite(p, LIMIT)))
    draft_id = await make_draft(kim)
    for _ in STEPS[:4]:
        await step(kim, draft_id)
    async with owner.begin() as conn:
        await conn.execute(
            text(
                "UPDATE draft_runs SET final_draft_json = jsonb_set(final_draft_json, "
                "'{sections,0,paragraphs,0,citations,0,char_end}', '1')"
            )
        )
    body = await step(kim, draft_id)
    assert (body["status"], body["resume_step"]) == ("FAILED", "INDEPENDENT_VERIFICATION")
    assert body["stopped"] == {"error": "CITATION_VERIFICATION_FAILED"}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("민법에 따라 반환해야 합니다.", True),
        ("상법 규정에 의거", True),
        ("주택임대차보호법에서는 이를 금지한다", True),
        ("해결방법을 알려 주시기 바랍니다", False),
        ("임대인은 법인이다", False),
    ],
)
def test_law_names_without_a_source_are_flagged(body: str, expected: bool) -> None:
    content = DraftContent.model_validate(
        {
            "title": "t",
            "sections": [{"heading": "h", "paragraphs": [{"text": body, "citations": []}]}],
            "excluded": [],
            "missing_facts": [],
        }
    )
    status = apply_verdicts(content, []).sections[0].paragraphs[0].status
    assert status == ("needs_source" if expected else "uncited")


# ── 중단과 재개 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("stopped_at", [0, 2, 3, 4])
async def test_budget_pause_resumes_at_the_same_step(
    api: Api, owner: AsyncEngine, stopped_at: int
) -> None:
    script, kim = Script(api), await api.client("kim")
    draft_id = await make_draft(kim)
    for _ in range(stopped_at):
        await step(kim, draft_id)
    before = script.calls
    await set_policies(owner, draft_agent=1)
    for _ in range(2):  # 상한을 올리지 않고 다시 눌러도 비용 없이 같은 자리에 멈춘다
        body = await step(kim, draft_id)
        assert (body["status"], body["resume_step"]) == ("PAUSED_BUDGET", STEPS[stopped_at])
        assert body["stopped"]["report"]["exceeded_scope"] == "draft_agent"
    assert script.calls == before
    await set_policies(owner)
    assert (await finish(kim, draft_id))["status"] == "PENDING_REVIEWER_APPROVAL"
    assert script.calls == 4
    assert [s["error"] for s in (await detail(kim, draft_id))["steps"]].count(
        "TASK_BUDGET_EXCEEDED"
    ) == 2


async def test_provider_failure_can_be_retried(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")
    normal = script.issues

    def fail(_: str) -> Any:
        raise ProviderError("claude", "down", status=500)

    script.issues = fail
    draft_id = await make_draft(kim)
    body = await finish(kim, draft_id)
    assert (body["status"], body["resume_step"]) == ("FAILED", "ISSUE_CHECKLIST")
    script.issues = normal
    assert (await finish(kim, draft_id))["status"] == "PENDING_REVIEWER_APPROVAL"
    assert len(script.prompts[STEPS[0]]) == 1


async def test_malformed_output_is_asked_again_once(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")
    script.facts = lambda p: STRUCTURED if "형식에 맞지" in p else "{}"
    script.issues = lambda p: "{}"
    draft_id = await make_draft(kim)
    assert (await step(kim, draft_id))["status"] == "RETRIEVAL"
    body = await finish(kim, draft_id)
    assert body["stopped"] == {"error": "LLM_RESPONSE_INVALID"}
    assert [len(script.prompts[s]) for s in STEPS[:3]] == [2, 0, 2]
    # 다시 시도할 때 캐시에 남은 틀린 응답을 받지 않는다.
    script.issues = lambda p: ISSUES
    assert (await step(kim, draft_id))["status"] == "DRAFT_GENERATION"


async def test_one_run_never_exceeds_six_calls(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")
    normal = {s: getattr(script, s) for s in ("facts", "issues", "draft", "verify")}
    for name, answer in normal.items():
        setattr(
            script,
            name,
            lambda p, answer=answer: answer(p) if "형식에 맞지" in p else "{}",
        )
    draft_id = await make_draft(kim)
    body = await finish(kim, draft_id)
    assert (body["status"], body["resume_step"]) == ("FAILED", "DRAFT_GENERATION")
    assert script.calls == 5


async def test_incomplete_or_unmasked_output_is_not_stored(api: Api, owner: AsyncEngine) -> None:
    script, kim = Script(api), await api.client("kim")
    script.facts = lambda p: {**STRUCTURED, "dispute": "연락처 010-1234-5678"}
    draft_id = await make_draft(kim)
    assert (await step(kim, draft_id))["stopped"] == {"error": "UNMASKED_PII"}
    assert "1234-5678" not in str(await rows(owner, "SELECT * FROM draft_steps"))
    api.provider.stop_reason = "max_tokens"
    assert (await step(kim, draft_id))["stopped"] == {"error": "LLM_RESPONSE_INCOMPLETE"}


async def test_same_draft_cannot_run_twice_at_once(api: Api) -> None:
    script, kim = Script(api), await api.client("kim")
    draft_id = await make_draft(kim)
    started, release = asyncio.Event(), asyncio.Event()
    generate = api.provider.generate

    async def slow(*args: Any) -> Any:
        started.set()
        await release.wait()
        return await generate(*args)

    api.provider.generate = slow  # type: ignore[method-assign]
    first = asyncio.create_task(step(kim, draft_id))
    await started.wait()
    res = await kim.post(f"/api/drafts/{draft_id}/run")
    assert (res.status_code, res.json()["code"]) == (409, "DRAFT_BUSY")
    # 권한 없는 사람에게는 실행 중인지도 알리지 않는다.
    lee = await api.client("lee")
    assert (await lee.post(f"/api/drafts/{draft_id}/run")).status_code == 403
    release.set()
    assert (await first)["status"] == "RETRIEVAL"
    assert script.calls == 1


async def test_configuration_errors_leave_the_draft_as_is(
    api: Api, owner: AsyncEngine, runtime: AsyncEngine
) -> None:
    kim = await api.client("kim")
    draft_id = await make_draft(kim)
    await set_policies(owner, draft_agent={"calibration_status": "pending", "max_tokens": None})
    res = await kim.post(f"/api/drafts/{draft_id}/run")
    assert (res.status_code, res.json()["code"]) == (503, "CALIBRATION_REQUIRED")
    mock = DraftWorkflowEngine(
        runtime, api.svc.workflow._retriever, gateway(runtime, llm_mode="mock")
    )
    object.__setattr__(api.svc, "workflow", mock)
    res = await kim.post(f"/api/drafts/{draft_id}/run")
    assert (res.status_code, res.json()["code"]) == (503, "MOCK_MODE")
    assert (await detail(kim, draft_id))["status"] == "FACT_STRUCTURING"
    assert await rows(owner, "SELECT id FROM draft_steps") == []


@pytest.mark.parametrize("status", ["PAUSED_BUDGET", "FAILED"])
async def test_configuration_error_keeps_the_resume_point(
    api: Api, owner: AsyncEngine, status: str
) -> None:
    script, kim = Script(api), await api.client("kim")
    draft_id = await make_draft(kim)
    async with owner.begin() as conn:
        await conn.execute(
            text("UPDATE draft_runs SET status = :s, resume_step = 'FACT_STRUCTURING'"),
            {"s": status},
        )
    await set_policies(owner, draft_agent={"calibration_status": "pending", "max_tokens": None})
    assert (await kim.post(f"/api/drafts/{draft_id}/run")).status_code == 503
    stored = await rows(owner, "SELECT status, resume_step FROM draft_runs")
    assert stored == [{"status": status, "resume_step": "FACT_STRUCTURING"}]
    await set_policies(owner)
    assert (await step(kim, draft_id))["status"] == "RETRIEVAL"
    stored = await rows(owner, "SELECT status, resume_step FROM draft_runs")
    assert stored == [{"status": "RETRIEVAL", "resume_step": None}]
    assert script.calls == 1


async def test_only_author_or_assigned_reviewer_can_run(api: Api, owner: AsyncEngine) -> None:
    script = Script(api)
    kim, lee, rev = [await api.client(n) for n in ("kim", "lee", "rev")]
    draft_id = await make_draft(kim)
    url = f"/api/drafts/{draft_id}"
    for other in (lee, rev, await api.client("root")):
        assert (await other.post(f"{url}/run")).status_code == 403
    assert script.calls == 0
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await kim.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    assert (await step(rev, draft_id))["status"] == "RETRIEVAL"
    assert (await kim.post(f"/api/drafts/{uuid.uuid4()}/run")).status_code == 404


# ── 수정 ─────────────────────────────────────────────────────────────────────


async def test_direct_edit_must_be_verified_again(api: Api, owner: AsyncEngine) -> None:
    script = Script(api)
    kim, lee, rev = [await api.client(n) for n in ("kim", "lee", "rev")]
    draft_id = await make_draft(kim)
    url = f"/api/drafts/{draft_id}"
    await finish(kim, draft_id)
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await kim.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    before = await detail(kim, draft_id)
    good = as_edit(before)

    async def edit(client: httpx.AsyncClient, body: dict[str, Any]) -> tuple[int, str | None]:
        res = await client.post(f"{url}/edit", json=body)
        return res.status_code, res.json()["code"] if res.content else None

    def with_text(value: str, ids: list[str] | None = None) -> dict[str, Any]:
        item = {"text": value, "citation_ids": ids or []}
        return {**good, "sections": [{"heading": "요구", "paragraphs": [item]}]}

    assert await edit(lee, good) == (403, "FORBIDDEN")
    assert await edit(rev, good) == (403, "FORBIDDEN")
    assert await edit(kim, with_text("홍길동은 갚아라")) == (409, "PII_CONFIRMATION_REQUIRED")
    phone = {**with_text("010-1234-5678 로 연락"), "pii_confirmed": True}
    assert await edit(kim, phone) == (422, "UNMASKED_PII")
    assert await edit(kim, with_text("[케이스:보증인3]은")) == (422, "INVALID_BINDING")
    assert await edit(kim, with_text("인용을 만든다", ["c9"])) == (422, "INVALID_BINDING")
    stale = {**good, "expected_content_sha256": "0" * 64}
    assert await edit(kim, stale) == (409, "VERSION_CONFLICT")

    empty = {**good, "sections": [{"heading": "요구", "paragraphs": []}]}
    assert (await edit(kim, empty))[0] == 422
    assert (await edit(kim, with_text("  ")))[0] == 422
    long = {"text": "가" * 3_000, "citation_ids": []}
    huge = {**good, "sections": [{"heading": "요구", "paragraphs": [long] * 17}]}
    assert (await edit(kim, huge))[0] == 422

    script.verdict = "INSUFFICIENT"
    cited = {"text": "한도는 10분의 1이다.", "citation_ids": ["c1", "c1"]}
    twice = {**good, "sections": [{"heading": "요구", "paragraphs": [cited, cited]}]}
    assert await edit(kim, twice) == (204, None)
    during = await detail(kim, draft_id)
    # 한 문단에서는 한 번만, 다른 문단에서 또 쓰면 새 id 를 받는다.
    assert [[c["id"] for c in p["citations"]] for p in paragraphs(during)] == [["c1"], ["c2"]]
    assert during["status"] == "INDEPENDENT_VERIFICATION"
    assert during["verified_content_sha256"] is None
    old = {"expected_content_sha256": before["verified_content_sha256"]}
    assert (await rev.post(f"{url}/approve", json=old)).status_code == 409
    assert (await step(kim, draft_id))["status"] == "PENDING_REVIEWER_APPROVAL"
    assert (await rev.post(f"{url}/approve", json=old)).json()["code"] == "VERSION_CONFLICT"
    assert paragraphs(await detail(kim, draft_id))[0]["status"] == "insufficient"
    assert "한도는 10분의 1이다." in script.prompts[STEPS[4]][-1]


async def test_rejected_draft_is_revised_from_generation(api: Api, owner: AsyncEngine) -> None:
    script = Script(api)
    kim, rev = await api.client("kim"), await api.client("rev")
    draft_id = await make_draft(kim)
    url = f"/api/drafts/{draft_id}"
    await finish(kim, draft_id)
    assert (await kim.post(f"{url}/revise", json={})).status_code == 409  # 반려된 것만
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await rev.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    feedback = {"feedback": "이행 기한을 적어 주세요"}
    assert (await rev.post(f"{url}/reject", json=feedback)).status_code == 204
    assert (await rev.post(f"{url}/revise", json={})).status_code == 403
    res = await kim.post(f"{url}/revise", json={"instruction": "홍길동 부분만 고쳐라"})
    assert res.json()["code"] == "PII_CONFIRMATION_REQUIRED"
    spans = [{"start": 0, "end": 3, "kind": "인물"}]
    body = {"instruction": "홍길동 부분만 고쳐라", "pii_spans": spans}
    assert (await kim.post(f"{url}/revise", json=body)).status_code == 204
    assert (await finish(kim, draft_id))["status"] == "PENDING_REVIEWER_APPROVAL"
    assert [len(script.prompts[s]) for s in STEPS] == [1, 0, 1, 2, 2]
    first, second = script.prompts[STEPS[3]]
    assert "<previous_draft>" not in first
    for expected in ("이행 기한을 적어", "[지시:인물A] 부분만", "증액 한도를 지켜야"):
        assert expected in second


async def test_revise_accepts_an_explicit_null_instruction(api: Api) -> None:
    """화면은 지시를 적지 않으면 null 을 보낸다. 형식 검사에서 서버 오류가 나면 안 된다."""
    kim = await api.client("kim")
    draft_id = await make_draft(kim)
    res = await kim.post(f"/api/drafts/{draft_id}/revise", json={"instruction": None})
    assert res.json()["code"] == "INVALID_STATE"
