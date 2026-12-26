"""시나리오 B 초안 평가: 평가셋, 자동 점검, 실행·중단·재개, 상한 보정, 루브릭 채점."""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.entity_binding import DuplicateAliasError
from app.cli import run as cli
from app.core.config import REPO_ROOT, Settings
from app.eval.base import EvalError
from app.eval.cli import render_drafts
from app.eval.dataset import DraftDataset, DraftItem, load_dataset, load_draft_dataset
from app.eval.drafts import _SWAPPED as SWAPPED
from app.eval.drafts import (
    RUBRIC,
    DraftEvalRunner,
    _public_ids,
    load_draft_report,
    pass_by_rubric,
    score_draft,
)
from app.eval.drafts import _document_spans as document_spans
from app.ingestion.documents import reject_unmasked
from app.ingestion.legal_chunker import chunk_document
from app.llm.circuit_breaker import BudgetCircuitBreaker
from app.llm.errors import ProviderError
from app.retrieval.config import RetrievalConfig
from app.retrieval.corpus import ingest_corpus, load_manifest
from app.retrieval.indexer import Indexer
from app.retrieval.search import HybridRetriever
from tests.helpers import (
    CLAUDE,
    current_config,
    events,
    gateway,
    resume,
    rows,
    set_policies,
    set_search,
    start,
)
from tests.test_api import TOKENIZER, AnswerProvider, Api, FakeEmbedder, write_corpus
from tests.test_draft_workflow import LIMIT, STEPS, STRUCTURED, Script, cite, draft_of, paragraph

NAME = "scenario_b_drafts"


def scenario_b() -> DraftDataset:
    return load_draft_dataset(REPO_ROOT / "evals", NAME)


# ── 평가셋 ───────────────────────────────────────────────────────────────────


def test_scenario_b_composition() -> None:
    items = scenario_b().items
    assert Counter(i.doc_type for i in items) == {"notice": 4, "review_opinion": 2}
    conflicts = [i for i in items if i.token_conflict]
    assert len(conflicts) == 4 and all(i.documents for i in conflicts)
    assert not scenario_b().human_reviewed  # 사람이 검수하면 true 로 바꾼다


def test_every_expected_citation_exists() -> None:
    known = {
        u.canonical_id
        for entry, text in load_manifest(Settings().corpus_dir)
        for u in chunk_document(text, entry.doc_type, entry.id_prefix).units
    }
    items = scenario_b().items
    assert _public_ids(items) <= known
    for item in items:
        local = {c for i in item.issues for c in i.citations if c.startswith("doc")}
        assert local <= document_spans(item, uuid.uuid4()).keys(), item.id


def test_items_would_pass_the_same_pii_gate_as_the_screen() -> None:
    for item in scenario_b().items:
        reject_unmasked(item.facts, *(t for d in item.documents for t in (d.title, d.text)))


def test_question_answering_dataset_hash_is_unchanged() -> None:
    """형식을 고치다 해시가 바뀌면 앞서 잰 50문항 결과와 이어지지 않는다."""
    assert load_dataset(REPO_ROOT / "evals", "scenario_a_50").sha256 == (
        "c85cdf79a37f6e4eca60c46c2959c3099191c272f0f3752a8245bf1a28a0e587"
    )


@pytest.mark.parametrize(
    ("body", "suspect"),
    [
        ("임대인 [케이스:임차인1]은 수리하여야 한다.", True),
        ("임차인([케이스:임대인1])이 거주한다.", True),
        ("임대인 [케이스:임대인1]과 임차인 [케이스:임차인1]은 계약을 맺었다.", False),
        ("임대인은 [케이스:임차인1]에게 보증금을 돌려주어야 한다.", False),
    ],
)
def test_swapped_roles_are_flagged(body: str, suspect: bool) -> None:
    assert bool(SWAPPED.search(body)) is suspect


@pytest.mark.parametrize(
    ("scores", "passed"),
    [
        ((2, 1, 2, 1, 1), True),
        ((1, 2, 2, 2, 2), False),
        ((2, 2, 1, 2, 2), False),
        ((2, 0, 2, 2, 2), False),
    ],
)
def test_party_and_citation_axes_must_be_perfect(scores: tuple[int, ...], passed: bool) -> None:
    assert pass_by_rubric(dict(zip(RUBRIC, scores, strict=True))) is passed


# ── 실행기 ───────────────────────────────────────────────────────────────────

LEASE = "임대인 [인물A]과 임차인 [인물B]은 주택 임대차계약을 맺는다.\n제1조(증액) 협의한다."


def case(item_id: str, **changes: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "category": "시험",
        "doc_type": "notice",
        "situation": "시험 사건",
        "facts": "[인물A]은 [인물B]에게 보증금을 돌려 달라고 하였다.",
        "documents": [{"doc_type": "contract", "title": "계약서", "text": LEASE}],
        "aliases": {
            "facts": {"[인물A]": "[케이스:임차인1]", "[인물B]": "[케이스:임대인1]"},
            "doc1": {"[인물A]": "[케이스:임대인1]", "[인물B]": "[케이스:임차인1]"},
        },
        "issues": [
            {"title": "증액 한도", "citations": ["statute:act:2026-01-02:제7조:제2항"]},
            {"title": "협의 조항", "citations": ["doc1:제1조"]},
        ],
        "pitfalls": ["주의할 점"],
        "reference": "모범 결론",
        **changes,
    }


def dataset(*items: dict[str, Any]) -> DraftDataset:
    return DraftDataset.model_validate({"description": "시험", "version": "1", "items": items})


SMALL = dataset(case("t1"), case("t2"))
Make = Callable[..., Awaitable[tuple[DraftEvalRunner, Script]]]


def test_dataset_rejects_wrong_binding() -> None:
    same = {"[인물A]": "[케이스:임차인1]", "[인물B]": "[케이스:임차인1]"}
    with pytest.raises(DuplicateAliasError):
        DraftItem.model_validate(case("x", aliases={"facts": same, "doc1": same}))


@pytest.fixture
async def make(owner: AsyncEngine, tmp_path: Path) -> Make:
    async def build(**kw: Any) -> tuple[DraftEvalRunner, Script]:
        await set_policies(owner, **kw.pop("policies", {}))
        await set_search(owner, min_cosine=0.0)
        embedder = FakeEmbedder()
        indexer = Indexer(embedder, TOKENIZER)
        await ingest_corpus(owner, write_corpus(tmp_path), indexer)
        config = RetrievalConfig.load(REPO_ROOT / "config")
        provider = AnswerProvider()
        script = Script(cast(Api, SimpleNamespace(provider=provider)))
        runner = DraftEvalRunner(
            owner,
            HybridRetriever(config, embedder, TOKENIZER),
            indexer,
            gateway(owner, provider, kw.pop("gemini", None), **kw),
            {"main": CLAUDE, "light": CLAUDE},
            kw.get("llm_mode", "live"),
        )
        return runner, script

    return build


async def leftovers(owner: AsyncEngine) -> list[int]:
    tables = ("draft_runs", "draft_steps", "documents WHERE NOT is_public_corpus")
    return [(await rows(owner, f"SELECT count(*) AS n FROM {t}"))[0]["n"] for t in tables]


async def test_run_uses_the_real_workflow_and_leaves_no_drafts(
    owner: AsyncEngine, make: Make
) -> None:
    runner, script = await make()
    run_id = await start(runner, NAME, SMALL)
    assert script.calls == 8
    body = await load_draft_report(owner, run_id)
    metrics = body["metrics"]
    assert body["status"] == "completed" and metrics["is_measurement"]
    assert metrics["drafted"] == {"passed": 2, "total": 2, "rate": 1.0}
    # 사람이 채점하기 전에는 통과로 세지 않는다.
    assert metrics["passed"]["passed"] == 0 and len(metrics["pending_review"]) == 2
    assert metrics["unverified_exposed"] == 0
    first = body["items"][0]
    assert [i["cited"] for i in first["checks"]["issues"]] == [True, False]
    assert first["tags"] == ["ISSUE_NOT_CITED"]
    assert metrics["spent"]["tokens"] == 160 and metrics["llm_calls"] == 8
    # 사실관계와 계약서의 [인물A] 가 서로 다른 별칭으로 들어갔다.
    everything = "".join(p for group in script.prompts.values() for p in group)
    assert "[인물" not in everything
    ledger = await rows(owner, "SELECT DISTINCT purpose, task_id FROM token_usage_ledger")
    assert ledger == [{"purpose": "eval_single", "task_id": str(run_id)}]
    assert await leftovers(owner) == [0, 0, 0]
    shown = render_drafts(body)
    assert "모범 결론" in shown and "--scores" in shown and LIMIT in shown


async def test_attached_document_citations_are_recognised(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make()
    script.facts = lambda p: {**STRUCTURED, "queries": ["임대인과 임차인의 주택 임대차계약 증액"]}
    script.draft = lambda p: draft_of(
        paragraph("한도가 있다.", cite(p, LIMIT)),
        paragraph("협의한다.", cite(p, "제1조(증액) 협의한다")),
    )
    run_id = await start(runner, NAME, SMALL, item_ids=["t1"])
    (item,) = (await load_draft_report(owner, run_id))["items"]
    assert all(i["cited"] for i in item["checks"]["issues"]) and item["tags"] == []


async def test_failed_draft_is_recorded_and_the_run_goes_on(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make()
    good = script.draft

    def draft(prompt: str) -> Any:
        first = len(script.prompts[STEPS[3]]) == 1
        return draft_of(paragraph("근거 없는 글")) if first else good(prompt)

    script.draft = draft
    run_id = await start(runner, NAME, SMALL)
    body = await load_draft_report(owner, run_id)
    assert body["status"] == "completed"
    assert [(i["verdict"], i["tags"][0]) for i in body["items"]] == [
        ("fail", "CITATION_VERIFICATION_FAILED"),
        ("needs_human_review", "ISSUE_NOT_CITED"),
    ]
    assert "초안이 만들어지지 않았습니다" in render_drafts(body)
    assert "자동 실패" not in render_drafts(body)
    body["items"][1]["checks"]["unverified_exposed"] = 1
    assert "자동 실패: 본문에 미검증 인용 1건" in render_drafts(body)
    assert await leftovers(owner) == [0, 0, 0]
    with pytest.raises(EvalError):
        await score_draft(owner, run_id, "t1", 1, dict.fromkeys(RUBRIC, 2), "없는 초안")


async def test_budget_stop_resumes_from_the_stopped_step(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make()

    # 사실 정리(예약 약 7천)는 되고 쟁점 정리부터 막히는 상한
    await set_policies(owner, eval_run=9_000)
    run_id = await start(runner, NAME, SMALL, item_ids=["t1"])
    body = await load_draft_report(owner, run_id)
    stop = body["stop_report"]
    assert body["status"] == "paused_budget" and body["items"] == []
    assert stop["code"] == "TASK_BUDGET_EXCEEDED" and stop["item_id"] == "t1"
    assert [len(script.prompts[s]) for s in STEPS] == [1, 0, 0, 0, 0]
    # 멈춘 초안은 검토자의 대기 목록에 뜨는 상태가 아니다.
    assert [r["status"] for r in await rows(owner, "SELECT status FROM draft_runs")] == [
        "PAUSED_BUDGET"
    ]
    await set_policies(owner)
    await resume(runner, run_id)
    assert (await load_draft_report(owner, run_id))["status"] == "completed"
    assert [len(script.prompts[s]) for s in STEPS] == [1, 0, 1, 1, 1]
    assert await leftovers(owner) == [0, 0, 0]


async def test_provider_failure_stops_without_fallback_and_resumes(
    owner: AsyncEngine, make: Make
) -> None:
    backup = AnswerProvider()
    runner, script = await make(gemini=backup)
    good = script.draft

    def broken(prompt: str) -> Any:
        raise ProviderError("claude", "down", status=529)

    script.draft = broken
    run_id = await start(runner, NAME, SMALL, item_ids=["t1"], calibration_demo=True)
    body = await load_draft_report(owner, run_id)
    assert (body["status"], body["stop_report"]["code"]) == ("failed", ProviderError.code)
    assert backup.prompts == []  # 다른 모델의 값이 실측에 섞이지 않는다
    script.draft = good
    await resume(runner, run_id)
    assert (await load_draft_report(owner, run_id))["status"] == "completed"
    assert len(script.prompts[STEPS[0]]) == 1


async def test_calibration_demo_measures_the_draft_scope(owner: AsyncEngine, make: Make) -> None:
    pending = {"max_tokens": None, "calibration_status": "pending"}
    runner, _ = await make(policies={"draft_agent": pending})
    for args in ({}, {"item_ids": ["t1", "t2"]}, {"item_ids": ["t1"], "repeat": 2}):
        with pytest.raises(EvalError):
            await start(runner, NAME, SMALL, calibration_demo=True, **cast(Any, args))
    run_id = await start(runner, NAME, SMALL, item_ids=["t1"], calibration_demo=True)
    body = await load_draft_report(owner, run_id)
    assert body["status"] == "completed" and body["metrics"]["spent"]["tokens"] == 80
    breaker = BudgetCircuitBreaker(owner, tz=Settings().tz, ttl_seconds=600)
    (measured,) = await breaker.calibration_report()
    assert (measured["scope"], measured["calls"], measured["task_actual"]) == ("draft_agent", 4, 80)
    assert measured["min_task_limit"] > measured["task_actual"]


async def test_demo_without_its_own_cap_is_refused(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make(policies={"demo_temp": None})
    run_id = await start(runner, NAME, SMALL, item_ids=["t1"], calibration_demo=True)
    stop = (await load_draft_report(owner, run_id))["stop_report"]
    assert "demo_temp" in stop["reason"] and script.calls == 0


async def test_mock_mode_never_writes_a_draft(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make(llm_mode="mock")
    run_id = await start(runner, NAME, SMALL)
    body = await load_draft_report(owner, run_id)
    assert (body["status"], body["stop_report"]["code"]) == ("failed", "MOCK_MODE")
    assert not body["metrics"]["is_measurement"] and script.calls == 0
    assert await leftovers(owner) == [0, 0, 0]  # 시작도 못한 초안은 남기지 않는다


async def test_scores_decide_the_verdict_and_are_audited(owner: AsyncEngine, make: Make) -> None:
    runner, _ = await make()
    run_id = await start(runner, NAME, SMALL, item_ids=["t1"])
    base = dict.fromkeys(RUBRIC, 2)
    assert await score_draft(owner, run_id, "t1", 1, {**base, "party": 1}, "혼선") == "fail"
    assert await score_draft(owner, run_id, "t1", 1, {**base, "form": 1}, "고침") == "pass"
    metrics = (await load_draft_report(owner, run_id))["metrics"]
    assert metrics["passed"]["passed"] == 1 and metrics["pending_review"] == []
    assert metrics["rubric"]["form"] == {"mean": 1.0, "scored": 1}
    assert (await events(owner)).count("EVAL_HUMAN_VERDICT_RECORDED") == 2
    for wrong in ({**base, "form": 3}, {"party": 2}):
        with pytest.raises(EvalError):
            await score_draft(owner, run_id, "t1", 1, wrong, "잘못된 점수")


async def test_missing_citation_stops_before_any_call(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make()
    for citation in ("statute:act:2026-01-02:제99조", "doc1:제9조", "doc2:제1조"):
        wrong = dataset(case("t1", issues=[{"title": "쟁점", "citations": [citation]}]))
        with pytest.raises(EvalError, match=re.escape(citation)):
            await start(runner, NAME, wrong)
    assert script.calls == 0


async def test_estimate_covers_what_a_run_reserves(owner: AsyncEngine, make: Make) -> None:
    runner, script = await make()
    estimate = await runner.estimate(SMALL.items, await current_config(owner))
    assert script.calls == 0 and await leftovers(owner) == [0, 0, 0]
    await start(runner, NAME, SMALL)
    reserved = await rows(
        owner,
        "SELECT sum(reserved_input_tokens + reserved_output_tokens) AS total, "
        "max(reserved_input_tokens + reserved_output_tokens) AS largest, "
        "max(reserved_cost_usd) AS largest_cost, "
        "sum(reserved_cost_usd) AS cost FROM token_reservations",
    )
    assert reserved[0]["total"] <= estimate.max_tokens
    assert reserved[0]["largest"] <= estimate.largest_request
    assert reserved[0]["largest_cost"] <= estimate.largest_request_cost_usd
    assert reserved[0]["cost"] <= estimate.max_cost_usd


async def test_cli_scores_and_reports_by_scenario(
    owner: AsyncEngine, make: Make, db_urls: dict[str, str], capsys: pytest.CaptureFixture[str]
) -> None:
    runner, _ = await make()
    run_id = str(await start(runner, NAME, SMALL, item_ids=["t1"]))
    settings = Settings(owner_database_url=db_urls["owner"])
    review = ["eval", "review", "--run", run_id, "--item", "t1", "--reason", "검수"]
    assert await cli([*review, "--scores", "2,2,2,1,1"], settings) == 0
    assert await cli(["eval", "report", "--run", run_id], settings) == 0
    assert "점수: 당사자 혼선 없음 2" in capsys.readouterr().out
    for wrong in (["--verdict", "pass"], ["--scores", "2,2"], ["--scores", "2,2,2,2,x"], []):
        assert await cli([*review, *wrong], settings) == 2
