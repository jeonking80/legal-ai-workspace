"""평가 화면 API: 조회·비교·판정·정답지 검수와 전용 계정의 권한."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import insert, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import REPO_ROOT
from app.db.models import EvalDataset, EvalRun, EvalRunItem
from app.eval.compare import config_changes
from app.eval.dataset import DatasetBase, DraftDataset, load_dataset
from app.eval.drafts import RUBRIC
from app.eval.drafts import refresh_metrics as drafts_metrics
from app.eval.runner import refresh_metrics as answers_metrics
from tests.helpers import rows
from tests.test_api import Api, api  # noqa: F401
from tests.test_eval import SMALL
from tests.test_eval_drafts import SMALL as SMALL_DRAFTS

ANSWER = {
    "abstained": False,
    "abstain_reason": None,
    "conclusion_polarity": "affirmative",
    "claims": [],
    "unverified_claims": [],
    "rejected_citations": [],
}
DRAFT = {
    "title": "내용증명",
    "sections": [
        {
            "heading": "요구 사항",
            "paragraphs": [
                {"text": "보증금을 돌려주어야 한다.", "citations": [], "status": "uncited"}
            ],
        }
    ],
    "excluded": [],
    "missing_facts": [],
}
CHECKS = {
    "issues": [{"title": "보증금 반환", "cited": False}],
    "unverified_exposed": 0,
    "party_suspects": [],
    "verdicts": {},
    "paragraphs": {"uncited": 1},
}
FULL = dict.fromkeys(RUBRIC, 2)


async def seed(
    owner: AsyncEngine,
    verdicts: dict[str, str],
    *,
    dataset: DatasetBase[Any] = SMALL,
    status: str = "completed",
    **config: Any,
) -> uuid.UUID:
    """평가를 돌리지 않고 결과만 넣는다."""
    drafts = isinstance(dataset, DraftDataset)
    async with owner.begin() as conn:
        found = await conn.scalar(
            text("SELECT id FROM eval_datasets WHERE items_sha256 = :sha"), {"sha": dataset.sha256}
        )
        dataset_id = found or uuid.uuid4()
        if not found:
            await conn.execute(
                insert(EvalDataset).values(
                    id=dataset_id,
                    name="시험" if drafts else "시험 질문",
                    scenario="B" if drafts else "A",
                    version=dataset.version,
                    items_sha256=dataset.sha256,
                    items_json=dataset.model_dump(mode="json"),
                )
            )
        run_id = uuid.uuid4()
        await conn.execute(
            insert(EvalRun).values(
                id=run_id,
                dataset_id=dataset_id,
                item_ids=list(verdicts),
                config_json=config,
                purpose="eval_run",
                llm_mode="live",
                provider="claude",
                model="claude-test",
                cache_read_bypassed=True,
                repeat_count=1,
                status=status,
            )
        )
        for item_id, verdict in verdicts.items():
            await conn.execute(
                insert(EvalRunItem).values(
                    id=uuid.uuid4(),
                    eval_run_id=run_id,
                    item_id=item_id,
                    repeat_idx=0,
                    answer_json={"draft": DRAFT, "steps": []}
                    if drafts
                    else {"answer": ANSWER, "answered_by": "live", "tokens": 100},
                    auto_verdict=verdict,
                    citation_report={"checks": CHECKS} if drafts else {"verified": 1, "total": 1},
                    error_tags=[],
                )
            )
        await (drafts_metrics if drafts else answers_metrics)(conn, run_id)
    return run_id


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT password_hash FROM users",
        "SELECT detail_json FROM audit_logs",
        "DELETE FROM audit_logs",
        "UPDATE users SET role='admin'",
        "UPDATE eval_run_items SET item_id='x'",
        "DELETE FROM eval_run_items",
        "UPDATE eval_runs SET config_id=NULL",
        "DELETE FROM eval_runs",
        "UPDATE prompt_search_configs SET prompts_json='{}'",
        "DELETE FROM prompt_search_configs",
        "UPDATE documents SET title='x'",
        "UPDATE draft_runs SET approved_at=now()",
        "UPDATE eval_datasets SET items_json='{}'",
        "UPDATE eval_dataset_reviews SET correct=true",
        "DELETE FROM eval_dataset_reviews",
        "UPDATE budget_policies SET max_tokens=1",
        "DELETE FROM token_usage_ledger",
    ],
)
async def test_console_account_can_only_judge(console: AsyncEngine, sql: str) -> None:
    async with console.connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied"):
            await conn.execute(text(sql))


@pytest.mark.parametrize("table", ["eval_runs", "eval_run_items", "eval_dataset_reviews"])
async def test_runtime_account_cannot_read_evaluations(runtime: AsyncEngine, table: str) -> None:
    async with runtime.connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied"):
            await conn.execute(text(f"SELECT * FROM {table}"))


async def test_everyone_reads_but_only_the_reviewer_writes(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    run_id = await seed(owner, {"n1": "needs_human_review", "x1": "pass"})
    dataset = load_dataset(REPO_ROOT / "evals", "dev_tuning_10")
    item = dataset.items[0]
    judge = f"/api/evals/runs/{run_id}/items/n1/judgment"
    review = f"/api/evals/datasets/dev_tuning_10/items/{item.id}/review"
    paths = ("runs", f"runs/{run_id}", f"runs/{run_id}/items/n1", "datasets")
    for name in ("kim", "root", "rev"):
        client = await api.client(name)
        for path in (*paths, "datasets/dev_tuning_10"):
            assert (await client.get(f"/api/evals/{path}")).status_code == 200, path
        expected = 204 if name == "rev" else 403
        assert (await client.post(judge, json={"verdict": "pass"})).status_code == expected
        body = {"sha256": item.sha256, "correct": True}
        assert (await client.post(review, json=body)).status_code == expected
    anonymous = await api.client()
    assert (await anonymous.get("/api/evals/runs")).status_code == 401


async def test_judgment_updates_metrics_and_names_the_reviewer(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    run_id = await seed(owner, {"n1": "needs_human_review", "x1": "pass"})
    client = await api.client("rev")
    url = f"/api/evals/runs/{run_id}/items/n1"
    body = {"verdict": "fail", "tags": ["omission", "hallucination"], "note": "기간이 빠짐"}
    assert (await client.post(f"{url}/judgment", json=body)).status_code == 204

    run = (await client.get(f"/api/evals/runs/{run_id}")).json()
    assert run["pending"] == 0
    accuracy = next(m for m in run["headline"] if m["key"] == "normal_accuracy")
    assert (accuracy["passed"], accuracy["total"]) == (0, 1)
    detail = (await client.get(url)).json()
    assert detail["auto_verdict"] == "needs_human_review" and detail["human_verdict"] == "fail"
    assert detail["human_tags"] == ["hallucination", "omission"] and detail["auto_tags"] == []
    assert detail["expected"]["id"] == "n1" and detail["answer"] == ANSWER

    # 분류만 바꾸면 판정은 그대로다.
    assert (await client.post(f"{url}/judgment", json={"tags": []})).status_code == 204
    detail = (await client.get(url)).json()
    assert detail["human_verdict"] == "fail" and detail["human_tags"] == []

    logs = await rows(
        owner,
        "SELECT a.actor_role, u.email, a.detail_json FROM audit_logs a JOIN users u "
        "ON u.id = a.actor_id WHERE event_type = 'EVAL_HUMAN_VERDICT_RECORDED' ORDER BY a.id",
    )
    assert [(r["actor_role"], r["email"]) for r in logs] == [("reviewer", "rev@example.com")] * 2
    assert logs[0]["detail_json"]["reason"] == "기간이 빠짐"
    assert logs[1]["detail_json"]["before"] == {"human_tags": ["hallucination", "omission"]}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"tags": ["없는분류"]},
        {"scores": FULL},
        {"verdict": "pass", "note": "010-1234-5678 로 확인"},
        {"verdict": "pass", "note": "홍길동 확인"},
        {"verdict": "pass", "note": "010-1234-5678 로 확인", "pii_confirmed": True},
    ],
)
async def test_bad_judgment_leaves_nothing(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
    body: dict[str, Any],
) -> None:
    run_id = await seed(owner, {"n1": "needs_human_review"})
    client = await api.client("rev")
    res = await client.post(f"/api/evals/runs/{run_id}/items/n1/judgment", json=body)
    assert 400 <= res.status_code < 500, res.text
    saved = await rows(owner, "SELECT human_verdict, human_tags FROM eval_run_items")
    assert saved == [{"human_verdict": None, "human_tags": []}]


async def test_draft_is_scored_on_five_axes(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    run_id = await seed(owner, {"t1": "needs_human_review"}, dataset=SMALL_DRAFTS)
    client = await api.client("rev")
    url = f"/api/evals/runs/{run_id}/items/t1"
    assert (await client.post(f"{url}/judgment", json={"verdict": "pass"})).status_code == 400
    assert (await client.post(f"{url}/judgment", json={"scores": {"form": 2}})).status_code == 400
    scores = {**FULL, "reasoning": 1}
    assert (await client.post(f"{url}/judgment", json={"scores": scores})).status_code == 204
    detail = (await client.get(url)).json()
    assert detail["human_verdict"] == "pass" and detail["scores"] == scores
    run = (await client.get(f"/api/evals/runs/{run_id}")).json()
    score = next(m for m in run["headline"] if m["key"] == "score")
    assert (score["passed"], score["total"]) == (9, 10)


async def test_comparison_shows_what_changed(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    base = await seed(owner, {"n1": "fail", "x1": "pass"}, top_k=5, prompt={"qa": "v1"})
    target = await seed(owner, {"x1": "fail", "n1": "pass"}, top_k=8, prompt={"qa": "v1"})
    client = await api.client("kim")
    res = await client.get(f"/api/evals/runs/compare?base={base}&target={target}")
    body = res.json()
    assert {i["item_id"]: i["change"] for i in body["items"]} == {"n1": "improved", "x1": "worse"}
    assert body["config_changes"] == [{"key": "top_k", "base": 5, "target": 8}]
    assert body["items"][0]["base"] == {"passed": 0, "total": 1, "pending": 0, "score": None}


async def test_comparison_separates_unjudged_and_uses_scores(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    runs = [
        await seed(owner, dict.fromkeys(("t1", "t2"), "needs_human_review"), dataset=SMALL_DRAFTS)
        for _ in range(2)
    ]
    client = await api.client("rev")
    for run_id, form in zip(runs, (1, 2), strict=True):
        url = f"/api/evals/runs/{run_id}/items/t1/judgment"
        assert (await client.post(url, json={"scores": {**FULL, "form": form}})).status_code == 204
    res = await client.get(f"/api/evals/runs/compare?base={runs[0]}&target={runs[1]}")
    changes = {i["item_id"]: i["change"] for i in res.json()["items"]}
    assert changes == {"t1": "improved", "t2": "pending"}


async def test_unlike_runs_are_not_compared(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    base = await seed(owner, {"n1": "pass", "x1": "pass"})
    fewer = await seed(owner, {"n1": "pass"})
    paused = await seed(owner, {"n1": "pass", "x1": "pass"}, status="paused_budget")
    changed = SMALL.model_copy(update={"version": "다른 판"})
    other = await seed(owner, {"n1": "pass", "x1": "pass"}, dataset=changed)
    repeated = await seed(owner, {"n1": "pass", "x1": "pass"})
    async with owner.begin() as conn:
        await conn.execute(
            text("UPDATE eval_runs SET repeat_count = 2 WHERE id = :id"), {"id": repeated}
        )
    client = await api.client("kim")
    for target, reason in (
        (base, "서로 다른"),
        (fewer, "문항"),
        (paused, "끝나지 않은"),
        (other, "평가셋"),
        (repeated, "반복"),
    ):
        res = await client.get(f"/api/evals/runs/compare?base={base}&target={target}")
        assert res.status_code == 409 and reason in res.json()["message"]
    res = await client.get(f"/api/evals/runs/compare?base={base}&target={uuid.uuid4()}")
    assert res.status_code == 404


async def test_missing_item_and_plain_number_in_note(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    run_id = await seed(owner, {"n1": "needs_human_review"})
    client = await api.client("rev")
    url = f"/api/evals/runs/{run_id}/items"
    res = await client.post(f"{url}/zz/judgment", json={"verdict": "pass"})
    assert (res.status_code, res.json()["code"]) == (404, "EVAL_NOT_FOUND")
    # 이름과 번호가 함께 있으면 확인을 묻지 않고 번호부터 고치게 한다.
    note = "홍길동 010-1234-5678 확인"
    res = await client.post(f"{url}/n1/judgment", json={"verdict": "pass", "note": note})
    assert res.status_code == 422 and res.json()["code"] != "PII_CONFIRMATION_REQUIRED"


async def test_comparison_tells_when_the_cache_was_used(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    base, target = [await seed(owner, {"n1": "pass", "x1": "pass"}) for _ in range(2)]
    async with owner.begin() as conn:
        await conn.execute(
            text("UPDATE eval_runs SET cache_read_bypassed = false WHERE id = :id"), {"id": base}
        )
    res = await (await api.client("kim")).get(
        f"/api/evals/runs/compare?base={base}&target={target}"
    )
    assert res.json()["config_changes"] == [
        {"key": "cache_read_bypassed", "base": False, "target": True}
    ]


def test_config_changes_cover_added_and_removed_settings() -> None:
    changes = config_changes({"a": {"x": 1}, "b": 1}, {"a": {"x": 1, "y": 2}})
    assert changes == [
        {"key": "a.y", "base": None, "target": 2},
        {"key": "b", "base": 1, "target": None},
    ]


async def test_latest_review_wins_and_dataset_is_untouched(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    client = await api.client("rev")
    url = "/api/evals/datasets/dev_tuning_10"
    before = (await client.get(url)).json()
    item = before["items"][0]
    review = f"{url}/items/{item['expected']['id']}/review"

    async def send(**body: Any) -> int:
        return (await client.post(review, json={"sha256": item["sha256"], **body})).status_code

    assert await send(correct=False) == 400  # 무엇이 틀렸는지 적어야 한다
    assert await send(correct=False, note="기간이 다름") == 204
    assert await send(correct=True) == 204
    assert (
        await client.post(review, json={"sha256": "0" * 64, "correct": True})
    ).status_code == 409
    assert (
        await client.post(f"{url}/items/zz/review", json={"sha256": "0" * 64, "correct": True})
    ).status_code == 404

    after = (await client.get(url)).json()
    assert after["items"][0]["review"]["correct"] and after["items"][0]["review"]["reviewer"]
    assert [i["sha256"] for i in after["items"]] == [i["sha256"] for i in before["items"]]
    summary = next(
        d for d in (await client.get("/api/evals/datasets")).json() if d["name"] == "dev_tuning_10"
    )
    assert (summary["correct"], summary["wrong"], summary["total"]) == (1, 0, 10)
    assert len(await rows(owner, "SELECT id FROM eval_dataset_reviews")) == 2
    logs = await rows(owner, "SELECT id FROM audit_logs WHERE event_type='EVAL_DATASET_REVIEWED'")
    assert len(logs) == 2


async def test_unknown_names_are_not_found(api: Api) -> None:  # noqa: F811
    client = await api.client("kim")
    for path in ("datasets/..%2Fsecret", "datasets/nope", f"runs/{uuid.uuid4()}"):
        assert (await client.get(f"/api/evals/{path}")).status_code == 404
