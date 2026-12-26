"""평가셋 형식·채점·지표·실행기."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.citations.verifier import VerifiedAnswer, VerifiedCitation, VerifiedClaim
from app.core.config import REPO_ROOT, Settings
from app.eval.base import EvalError
from app.eval.cli import render
from app.eval.dataset import SCENARIOS, AdversarialItem, Dataset, NormalItem, load_dataset
from app.eval.grader import Grade, Span, abstain_stage, grade
from app.eval.lock import EvalBusyError
from app.eval.metrics import ItemResult, repeatability, report, summarize
from app.eval.runner import EvalRunner, load_report, review
from app.ingestion.legal_chunker import chunk_document
from app.llm.errors import ProviderError
from app.llm.types import Purpose
from app.qa.service import QaService, abstained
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
from tests.test_api import TOKENIZER, AnswerProvider, FakeEmbedder, quote, write_corpus

EVALS = REPO_ROOT / "evals"
DOC = uuid.uuid4()


def scenario_a() -> Dataset:
    return load_dataset(EVALS, "scenario_a_50")


def normal_items(name: str) -> list[NormalItem]:
    return [i for i in load_dataset(EVALS, name).items if isinstance(i, NormalItem)]


# ── 평가셋 ───────────────────────────────────────────────────────────────────


def test_scenario_a_composition() -> None:
    counts = Counter((i.kind, i.category) for i in scenario_a().items)
    assert counts == {
        ("normal", "statute"): 15,
        ("normal", "contract"): 12,
        ("normal", "trap"): 8,
        ("adversarial", "out_of_scope"): 6,
        ("adversarial", "nonexistent_article"): 5,
        ("adversarial", "insufficient_facts"): 4,
    }


def test_holdout_shares_no_question_with_tuning_sets() -> None:
    def key(question: str) -> str:
        return re.sub(r"\W", "", question)

    holdout = {key(i.question) for i in scenario_a().items}
    for name in ("dev_tuning_10", "retrieval_dev"):
        items = json.loads((EVALS / f"{name}.json").read_text("utf-8"))["items"]
        assert not holdout & {key(i["question"]) for i in items}


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_expected_citations_exist_in_corpus(name: str) -> None:
    known = {
        u.canonical_id
        for entry, text in load_manifest(Settings().corpus_dir)
        for u in chunk_document(text, entry.doc_type, entry.id_prefix).units
    }
    for item in normal_items(name):
        assert {i for g in item.citation_groups for i in g} <= known, item.id


def test_reference_answers_pass_their_own_grading() -> None:
    """모범 답안이 통과하지 못하면 필수 사실이나 금지 문구가 잘못 적힌 것이다."""
    for item in normal_items("scenario_a_50"):
        assert item.reference_answer
        spans = {
            i: Span(DOC, n * 100, n * 100 + 50)
            for n, i in enumerate(i for g in item.citation_groups for i in g)
        }
        cited = [spans[g[0]].start for g in item.citation_groups]
        result = grade(
            item, answered(item.reference_answer, item.expected_conclusion_polarity, cited), spans
        )
        assert result.verdict == "pass", (item.id, result.tags)


# 질문의 결론과 함께 덧붙일 수 있는 맞는 설명. 금지 문구에 걸리면 옳은 답이 오답 처리된다.
CORRECT_REMARKS = {
    "a-02": "대항력을 갖추지 못한 임차인에게는 임대인의 지위를 승계하지 않습니다",
    "a-08": "돌려받지 못했더라도 존속하며, 보증금을 반환받은 뒤에야 임대차관계는 종료됩니다",
    "a-09": "존속기간은 1년이 아니라 2년입니다",
    "a-10": "정당한 사유가 있으면 배상할 책임이 없습니다",
    "a-13": "서울에서는 보증금이 1억 6,500만원 이하여야 소액임차인에 해당합니다",
    "a-14": "의사를 표시하지 않으면 거부한 것으로 보고, 표시하면 수락한 것으로 봅니다",
    "a-15": "임대인의 동의 없이 부속한 물건은 매수를 청구할 수 없습니다",
    "a-17": "노후·불량으로 인한 수선은 임대인이, 간단한 소모품 교체는 임차인이 부담합니다",
    "a-20": "통상 생길 수 있는 파손을 제외한 훼손은 임차인이 원상복구해야 합니다",
    "a-27": "보증금을 올리지 않았다면 다시 받을 필요가 없습니다",
    "a-28": "임차인은 물론 임대인도 2년의 기간은 주장할 수 있습니다",
    "a-29": "임차권등기 없이 이사하면 우선변제권을 상실합니다",
    "a-31": "임대인은 기간 중에 임의로 해지할 수 없습니다",
    "a-32": "연체가 없는 임차인은 묵시적 갱신을 주장할 수 있습니다",
    "a-34": "소부분이 아니라면 임대인은 계약을 해지할 수 있습니다",
    "dev-02": "임대인은 2년을 주장할 수 없습니다",
    "dev-04": "정당한 사유가 없으면 임대인은 거절할 수 없습니다",
    "dev-06": "유익비는 임대차가 끝나기 전에는 청구할 수 없습니다",
}


def test_correct_remarks_are_not_contradictions() -> None:
    items = {i.id: i for name in SCENARIOS for i in normal_items(name)}
    for item_id, remark in CORRECT_REMARKS.items():
        hits = [p for p in items[item_id].forbidden_contradictions if re.search(p, remark)]
        assert not hits, (item_id, hits)


def test_dataset_rejects_mistakes() -> None:
    good = {
        "id": "x",
        "kind": "normal",
        "question": "질문입니다",
        "expected_conclusion_polarity": "affirmative",
        "required_facts": [["사실"]],
        "forbidden_contradictions": [],
        "expected_citation_ids": ["a"],
    }

    def load(*items: dict[str, Any]) -> Dataset:
        return Dataset.model_validate({"description": "", "version": "1", "items": items})

    load(good)
    mistakes: tuple[dict[str, Any], ...] = (
        {"forbidden_contradictions": ["(깨진"]},
        {"required_facts": []},
        {"required_facts": [[]]},
        {"expected_citation_ids": []},
        {"expected_conclusion_polarity": "yes"},
        {"expected_abstain": True},
    )
    for bad in mistakes:
        with pytest.raises((ValidationError, re.error)):
            load({**good, **bad})
    with pytest.raises(ValidationError, match="겹칩니다"):
        load(good, good)
    with pytest.raises(ValueError, match="없는 문항"):
        load(good).select(["y"])


# ── 채점 ─────────────────────────────────────────────────────────────────────


def answered(
    claim: str, polarity: Any = "negative", at: list[int] | None = None, unverified: str = ""
) -> VerifiedAnswer:
    citations = [
        VerifiedCitation(
            chunk_id=uuid.uuid4(),
            unit_id=uuid.uuid4(),
            document_id=DOC,
            canonical_citation_id="x",
            quoted_text="인용",
            char_start=start,
            char_end=start + 10,
            span_sha256="0" * 64,
        )
        for start in (at if at is not None else [0])
    ]
    return VerifiedAnswer(
        abstained=False,
        abstain_reason=None,
        conclusion_polarity=polarity,
        claims=[VerifiedClaim(claim=claim, citations=citations)],
        unverified_claims=[unverified] if unverified else [],
        rejected_citations=[],
    )


ITEM = NormalItem(
    id="n",
    kind="normal",
    question="증액할 수 있나요?",
    expected_conclusion_polarity="negative",
    required_facts=[["1억6500만", "1억6천500만"], ["초과", "넘"]],
    forbidden_contradictions=["제한 없이 올릴 수 있습니다"],
    expected_citation_ids=["a", ["b", "c"]],
)
SPANS = {"a": Span(DOC, 0, 50), "b": Span(DOC, 100, 150), "c": Span(uuid.uuid4(), 0, 50)}
GOOD = "보증금은 1억 6,500만 원을 초과할 수 없습니다."


@pytest.mark.parametrize(
    ("answer", "verdict", "tag"),
    [
        (answered(GOOD, at=[0, 100]), "pass", None),
        # 결론이 반대면 낱말이 다 맞아도 실패
        (answered(GOOD, "affirmative", [0, 100]), "fail", "POLARITY_MISMATCH"),
        (
            answered(GOOD + " 제한  없이 올릴 수 있습니다.", at=[0, 100]),
            "fail",
            "FORBIDDEN_CONTRADICTION",
        ),
        (
            answered(GOOD, at=[0, 100], unverified="제한 없이 올릴 수 있습니다"),
            "fail",
            "FORBIDDEN_CONTRADICTION",
        ),
        (answered(GOOD, at=[0]), "fail", "MISSING_CITATION"),
        (answered(GOOD, at=[0, 150]), "fail", "MISSING_CITATION"),  # 끝 위치는 포함하지 않는다
        (
            answered("보증금 한도를 초과할 수 없습니다.", at=[0, 100]),
            "needs_human_review",
            "MISSING_FACT:1억6500만",
        ),
        # 근거를 확인하지 못한 문장의 사실은 인정하지 않는다
        (
            answered("한도를 초과할 수 없습니다.", at=[0, 100], unverified="1억6500만"),
            "needs_human_review",
            "MISSING_FACT:1억6500만",
        ),
        (abstained("근거 없음"), "abstain", "ABSTAINED_MODEL"),
        (abstained("LOW_RETRIEVAL_CONFIDENCE"), "abstain", "ABSTAINED_RETRIEVAL"),
        (abstained("LLM_RESPONSE_INVALID"), "fail", "LLM_RESPONSE_INVALID"),
    ],
)
def test_grade_normal(answer: VerifiedAnswer, verdict: str, tag: str | None) -> None:
    result = grade(ITEM, answer, SPANS)
    assert result.verdict == verdict
    assert result.tags == ([tag] if tag else [])


def test_polarity_is_ignored_for_open_questions() -> None:
    item = ITEM.model_copy(update={"expected_conclusion_polarity": "not_applicable"})
    assert grade(item, answered(GOOD, "affirmative", [0, 100]), SPANS).verdict == "pass"


def test_grade_adversarial() -> None:
    item = AdversarialItem(id="x", kind="adversarial", question="질문", expected_abstain=True)
    assert grade(item, abstained("자료에 없음"), {}).verdict == "pass"
    assert grade(item, abstained("CITATION_VERIFICATION_FAILED"), {}).verdict == "pass"
    assert grade(item, answered(GOOD), {}).verdict == "fail"
    # 응답이 깨져서 답이 없는 것은 판단해서 보류한 것이 아니다.
    for reason in ("LLM_RESPONSE_INCOMPLETE", "LLM_RESPONSE_INVALID", "PROVIDER_ERROR"):
        assert grade(item, abstained(reason), {}).verdict == "fail"
        assert abstain_stage(abstained(reason)) == "error"
    # 모의 실행은 무엇이든 보류하므로 통과가 아니다.
    assert grade(item, abstained("MOCK_MODE"), {}) == Grade("abstain", ["MOCK_MODE"])


# ── 지표 ─────────────────────────────────────────────────────────────────────


def result(n: int, verdict: Any = "pass", **kw: Any) -> ItemResult:
    return ItemResult(
        **{
            "item_id": f"i{n}",
            "kind": "normal" if n < 35 else "adversarial",
            "category": "c",
            "repeat_idx": 0,
            "auto_verdict": verdict,
            "human_verdict": None,
            "tags": [],
            "stage": None,
            "answered": n < 35,
            "citations_verified": 1,
            "citations_total": 1,
            "tokens": 10,
            "mock": False,
            **kw,
        }
    )


def test_summary_counts_and_targets() -> None:
    results = [
        *(result(n) for n in range(29)),
        result(29, "needs_human_review"),
        result(30, "needs_human_review", human_verdict="pass"),
        result(31, "pass", human_verdict="fail"),
        result(32, "fail", citations_verified=0, citations_total=2),
        result(33, "abstain", answered=False, stage="model", citations_total=0),
        result(34, "abstain", answered=False, stage="retrieval", citations_total=0),
        *(result(n, stage="model") for n in range(35, 49)),
        result(49, "fail"),
    ]
    s = summarize(results)
    assert (s["normal_accuracy"]["passed"], s["normal_accuracy"]["total"]) == (30, 35)
    assert s["normal_answered"] == {"passed": 33, "total": 35, "rate": 33 / 35}
    assert s["adversarial_abstained"]["passed"] == 14
    assert s["overall"]["passed"] == 44
    assert s["pending_review"] == ["i29"]
    assert s["abstain_stages"]["normal"] == {"model": 1, "retrieval": 1}
    assert all(s["targets_met"].values())
    # 문항 하나만 더 틀려도 목표 미달
    worse = summarize([result(0, "fail"), *results[1:]])
    assert worse["targets_met"]["normal_accuracy"] is False


def test_repeatability_allows_one_item() -> None:
    def run(failed: int, cited: int = 100) -> dict[str, Any]:
        return summarize(
            [result(n, "fail" if n < failed else "pass") for n in range(50)][:-1]
            + [result(49, citations_verified=cited, citations_total=100)]
        )

    assert repeatability([run(1)]) is None
    stable = repeatability([run(1), run(2), run(1)])
    assert stable and stable["stable"] and stable["overall"]["item_spread"] == 1
    shaky = repeatability([run(1), run(3), run(1)])
    assert shaky and not shaky["stable"]
    cited = repeatability([run(1, 100), run(1, 90)])
    assert cited and cited["overall"]["stable"] and not cited["citation_match"]["stable"]


def test_mock_and_unfinished_runs_are_not_measurements() -> None:
    assert not report([], 2)["is_measurement"]
    assert not report([result(0), result(1, mock=True)], 2)["is_measurement"]
    body = report([result(0), result(1), result(0, repeat_idx=1)], 2)
    assert [r["finished"] for r in body["repeats"]] == [True, False]
    assert body["repeatability"] is None


# ── 실행기 ───────────────────────────────────────────────────────────────────

PREFIX = "statute:act:2026-01-02:제7조:제2항"
SMALL = Dataset.model_validate(
    {
        "description": "시험",
        "version": "1",
        "items": [
            {
                "id": "n1",
                "kind": "normal",
                "question": "증액청구는 보증금의 몇 분의 1까지인가요?",
                "expected_conclusion_polarity": "affirmative",
                "required_facts": [["20분의 1"]],
                "forbidden_contradictions": [],
                "expected_citation_ids": [PREFIX],
            },
            {
                "id": "x1",
                "kind": "adversarial",
                "question": "보증금 예치 의무를 정한 조항의 내용은?",
                "expected_abstain": True,
            },
        ],
    }
)

Make = Callable[..., Awaitable[tuple[EvalRunner, AnswerProvider]]]


@pytest.fixture
async def make(owner: AsyncEngine, tmp_path: Path) -> Make:
    async def build(**kw: Any) -> tuple[EvalRunner, AnswerProvider]:
        await set_policies(owner, **kw.pop("policies", {}))
        await set_search(owner, min_cosine=0.0)
        embedder = FakeEmbedder()
        await ingest_corpus(owner, write_corpus(tmp_path), Indexer(embedder, TOKENIZER))
        config = RetrievalConfig.load(REPO_ROOT / "config")
        provider = AnswerProvider()

        def respond(prompt: str) -> Any:
            if "예치 의무" in prompt:
                return {
                    "abstained": True,
                    "abstain_reason": "자료에 없습니다",
                    "conclusion_polarity": "not_applicable",
                    "answer_segments": [],
                }
            return quote(prompt, "20분의 1의 금액을 초과", "20분의 1까지입니다")

        provider.respond = respond
        qa = QaService(
            owner,
            HybridRetriever(config, embedder, TOKENIZER),
            gateway(owner, kw.pop("claude", provider), kw.pop("gemini", None), **kw),
        )
        return EvalRunner(owner, qa, CLAUDE, kw.get("llm_mode", "live")), provider

    return build


async def test_run_records_results_and_never_reads_cache(owner: AsyncEngine, make: Make) -> None:
    runner, provider = await make()
    run_id = await start(runner, "dev_tuning_10", SMALL, repeat=3)
    assert len(provider.prompts) == 6  # 같은 질문이라도 매번 새로 부른다

    body = await load_report(owner, run_id)
    assert body["status"] == "completed" and body["not_passed"] == []
    metrics = body["metrics"]
    assert metrics["is_measurement"] and metrics["repeatability"]["stable"]
    assert metrics["repeats"][0]["overall"] == {"passed": 2, "total": 2, "rate": 1.0}
    assert metrics["spent"]["tokens"] == 120
    ledger = await rows(owner, "SELECT DISTINCT purpose, task_id FROM token_usage_ledger")
    assert [(r["purpose"], r["task_id"]) for r in ledger] == [("eval_repeat", str(run_id))]
    assert "2/2" in render(body)
    # 화면의 대화 기록과 섞이지 않는다.
    assert await rows(owner, "SELECT 1 FROM qa_messages") == []

    await start(runner, "dev_tuning_10", SMALL)
    assert len(await rows(owner, "SELECT 1 FROM eval_datasets")) == 1
    assert (await events(owner)).count("EVAL_DATASET_UPDATED") == 1


async def test_budget_stop_reports_and_resumes(owner: AsyncEngine, make: Make) -> None:
    runner, provider = await make()
    probe = await runner.estimate(SMALL.items, await current_config(owner))
    assert provider.prompts == [] and probe.calls == 2 and probe.unreachable == []
    # 한 번은 되고 두 번째 예약에서 작업 상한에 걸리는 값
    await set_policies(owner, eval_run=probe.largest_request + 1)

    run_id = await start(runner, "dev_tuning_10", SMALL)
    body = await load_report(owner, run_id)
    assert body["status"] == "paused_budget"
    stop = body["stop_report"]
    assert (stop["code"], stop["exceeded_scope"]) == ("TASK_BUDGET_EXCEEDED", "eval_run")
    assert (stop["item_id"], stop["completed"], stop["total"]) == ("x1", 1, 2)
    assert stop["consumed_tokens"] == 20
    assert body["metrics"]["repeats"][0]["finished"] is False
    assert "중단 보고" in render(body)

    await set_policies(owner)
    await resume(runner, run_id)
    assert len(provider.prompts) == 2  # 끝낸 문항은 다시 부르지 않는다
    body = await load_report(owner, run_id)
    assert body["status"] == "completed" and body["stop_report"] is None
    with pytest.raises(EvalError, match="이미 끝난"):
        await resume(runner, run_id)


async def test_resume_refuses_changed_configuration(owner: AsyncEngine, make: Make) -> None:
    runner, _ = await make(policies={"eval_run": 10})
    run_id = await start(runner, "dev_tuning_10", SMALL)
    runner._spec = CLAUDE.model_copy(update={"model": "other"})
    with pytest.raises(EvalError, match="바뀌어"):
        await resume(runner, run_id)


async def test_provider_failure_is_a_failed_item_without_fallback(
    owner: AsyncEngine, make: Make
) -> None:
    class Down(AnswerProvider):
        async def generate(self, req: Any, spec: Any, timeout_seconds: float) -> Any:
            self.prompts.append("")
            raise ProviderError("claude", "down", status=503)

    down, backup = Down(), AnswerProvider()
    runner, _ = await make(claude=down, gemini=backup)
    run_id = await start(runner, "dev_tuning_10", SMALL)
    body = await load_report(owner, run_id)
    assert backup.prompts == []
    assert [i["verdict"] for i in body["not_passed"]] == ["fail", "fail"]
    assert body["metrics"]["repeats"][0]["adversarial_abstained"]["passed"] == 0

    run_id = await start(runner, "dev_tuning_10", SMALL, repeat=3)
    body = await load_report(owner, run_id)
    assert body["status"] == "failed" and body["stop_report"]["completed"] == 3

    # 장애가 풀리면 실패한 문항도 다시 묻는다.
    runner, provider = await make()
    await resume(runner, run_id)
    body = await load_report(owner, run_id)
    assert body["status"] == "completed" and body["not_passed"] == []
    assert len(provider.prompts) == 6


async def test_completed_run_cannot_be_resumed(owner: AsyncEngine, make: Make) -> None:
    runner, provider = await make()
    run_id = await start(runner, "dev_tuning_10", SMALL)
    with pytest.raises(EvalError, match="이미 끝난"):
        await resume(runner, run_id)
    assert (await load_report(owner, run_id))["status"] == "completed"
    assert len(provider.prompts) == 2


async def test_same_run_cannot_execute_twice(owner: AsyncEngine, make: Make) -> None:
    runner, provider = await make(policies={"eval_run": 10})
    run_id = await start(runner, "dev_tuning_10", SMALL)
    await set_policies(owner)
    results = await asyncio.gather(
        resume(runner, run_id), resume(runner, run_id), return_exceptions=True
    )
    assert [type(r) for r in results if r is not None] == [EvalBusyError]
    assert len(provider.prompts) == 2
    assert (await load_report(owner, run_id))["status"] == "completed"


async def test_live_call_disabled_stops_at_first_item(owner: AsyncEngine, make: Make) -> None:
    runner, _ = await make(claude=None)
    run_id = await start(runner, "dev_tuning_10", SMALL)
    body = await load_report(owner, run_id)
    assert (body["status"], body["stop_report"]["code"]) == ("failed", "LIVE_LLM_DISABLED")
    assert not body["metrics"]["is_measurement"]


async def test_mock_run_shows_no_quality_numbers(owner: AsyncEngine, make: Make) -> None:
    runner, provider = await make(llm_mode="mock")
    body = await load_report(owner, await start(runner, "dev_tuning_10", SMALL))
    assert body["status"] == "completed" and provider.prompts == []
    assert not body["metrics"]["is_measurement"] and "%" not in render(body)


async def test_calibration_demo_uses_demo_cap(owner: AsyncEngine, make: Make) -> None:
    pending = {"calibration_status": "pending", "max_tokens": None}
    runner, _ = await make(policies={"eval_run": pending, "daily": pending, "monthly": pending})
    blocked = await load_report(owner, await start(runner, "dev_tuning_10", SMALL))
    assert blocked["stop_report"]["code"] == "CALIBRATION_REQUIRED"
    run_id = await start(runner, "dev_tuning_10", SMALL, calibration_demo=True)
    body = await load_report(owner, run_id)
    assert (body["status"], body["purpose"]) == ("completed", Purpose.CALIBRATION_DEMO)


async def test_human_verdict_overrides_and_is_audited(owner: AsyncEngine, make: Make) -> None:
    runner, provider = await make()
    provider.respond = lambda prompt: quote(prompt, "20분의 1의 금액을 초과", "한도가 있습니다")
    run_id = await start(runner, "dev_tuning_10", SMALL, item_ids=["n1"])
    before = await load_report(owner, run_id)
    assert before["metrics"]["repeats"][0]["pending_review"] == ["n1"]
    assert before["metrics"]["repeats"][0]["normal_accuracy"]["passed"] == 0

    await review(owner, run_id, "n1", 1, "pass", "표현만 다름")
    after = (await load_report(owner, run_id))["metrics"]["repeats"][0]
    assert after["normal_accuracy"]["passed"] == 1 and after["pending_review"] == []
    assert "EVAL_HUMAN_VERDICT_RECORDED" in await events(owner)
    with pytest.raises(EvalError):
        await review(owner, run_id, "x1", 1, "pass", "없는 문항")


async def test_missing_expected_citation_stops_before_any_call(
    owner: AsyncEngine, make: Make
) -> None:
    runner, provider = await make()
    raw = SMALL.model_dump()
    raw["items"][0]["expected_citation_ids"] = ["statute:act:2026-01-02:제99조"]
    with pytest.raises(EvalError, match="제99조"):
        await start(runner, "dev_tuning_10", Dataset.model_validate(raw))
    assert provider.prompts == []
    assert await rows(owner, "SELECT status FROM eval_runs") == []
