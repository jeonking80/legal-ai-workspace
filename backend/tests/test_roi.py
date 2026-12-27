"""작업 시간과 성과: 시작·완료, 시간 한도, 손으로 한 시간, 단축률."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.helpers import rows
from tests.test_api import Api, api  # noqa: F401
from tests.test_drafts import FACTS, finish, make_draft, make_pending, start, user_id

QUESTION = {"question": "보증금은 얼마까지 올릴 수 있나요?"}


async def begin(client: Any) -> str:
    res = await client.post("/api/roi/work")
    assert res.status_code == 201, res.text
    return str(res.json()["task_id"])


async def spend(client: Any, task: str, seconds: Any) -> int:
    res = await client.post(f"/api/roi/work/{task}/time", json={"seconds": seconds})
    return int(res.status_code)


async def end(client: Any, task: str, answered: bool = True) -> int:
    res = await client.post(f"/api/roi/work/{task}/finish", json={"answered": answered})
    return int(res.status_code)


async def age(owner: AsyncEngine, task: str, seconds: int) -> None:
    """과업이 seconds 초 전에 시작한 것으로 만든다."""
    async with owner.begin() as conn:
        await conn.execute(
            text(
                "UPDATE work_tasks SET started_at = now() - make_interval(secs => :s) WHERE id = :i"
            ),
            {"s": seconds, "i": task},
        )


async def add_task(
    owner: AsyncEngine,
    kind: str,
    elapsed: int | None,
    active: int = 0,
    passed: bool = True,
    started: datetime = datetime(2026, 5, 1, tzinfo=UTC),
) -> None:
    task, user = uuid.uuid4(), await user_id(owner, "kim")
    async with owner.begin() as conn:
        await conn.execute(
            text("INSERT INTO work_tasks VALUES (:i, :k, :u, :s, :e, :p)"),
            {
                "i": task,
                "k": kind,
                "u": user,
                "s": started,
                "e": started + timedelta(seconds=elapsed) if elapsed is not None else None,
                "p": passed if elapsed is not None else None,
            },
        )
        if active:
            await conn.execute(
                text("INSERT INTO work_time_logs VALUES (:i, :u, :a)"),
                {"i": task, "u": user, "a": active},
            )


async def summary(client: Any, **params: Any) -> dict[str, Any]:
    res = await client.get("/api/roi/summary", params=params)
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return {**body, "types": {t["task_type"]: t for t in body["types"]}}


# ── 권한 ─────────────────────────────────────────────────────────────────────


async def test_roles(api: Api) -> None:  # noqa: F811
    nobody = uuid.uuid4()
    workers = [
        ("POST", "work", None),
        ("POST", f"work/{nobody}/time", {"seconds": 1}),
        ("POST", f"work/{nobody}/finish", {"answered": True}),
    ]
    managers = [
        ("GET", "summary", None),
        ("GET", "baselines", None),
        ("POST", "baselines", {"task_type": "qa", "seconds": 60, "note": "손으로 함"}),
        ("POST", f"baselines/{nobody}/void", None),
    ]
    for name, blocked in (("kim", managers), ("root", workers), (None, workers + managers)):
        client = await api.client(name)
        for method, path, body in blocked:
            res = await client.request(method, f"/api/roi/{path}", json=body)
            assert res.status_code == (403 if name else 401), (name, path)
    for name in ("rev", "root"):
        client = await api.client(name)
        assert [
            (await client.request(m, f"/api/roi/{p}", json=b)).status_code for m, p, b in managers
        ] == [200, 200, 201, 404]


@pytest.mark.parametrize(
    ("account", "sql"),
    [
        ("runtime", "UPDATE work_tasks SET started_at = now()"),
        ("runtime", "DELETE FROM work_tasks"),
        ("runtime", "DELETE FROM work_time_logs"),
        ("runtime", "SELECT * FROM roi_baselines"),
        ("console", "INSERT INTO work_tasks (id) VALUES (gen_random_uuid())"),
        ("console", "UPDATE work_tasks SET quality_passed = true"),
        ("console", "UPDATE work_time_logs SET active_seconds = 0"),
        ("console", "UPDATE roi_baselines SET seconds = 1"),
        ("console", "DELETE FROM roi_baselines"),
    ],
)
async def test_accounts_cannot_rewrite_measurements(
    runtime: AsyncEngine, console: AsyncEngine, account: str, sql: str
) -> None:
    async with (runtime if account == "runtime" else console).connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied"):
            await conn.execute(text(sql))


# ── 질의응답 ─────────────────────────────────────────────────────────────────


async def test_question_task_runs_from_start_to_confirmation(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    task = await begin(kim)
    assert await end(kim, task) == 409  # 아직 묻지 않았다
    # 다른 사람의 질문은 내 과업을 끝낼 근거가 되지 않는다.
    assert (await lee.post("/api/qa/ask", json=QUESTION)).status_code == 200
    assert await end(kim, task) == 409
    assert (await kim.post("/api/qa/ask", json=QUESTION)).status_code == 200
    assert (await end(lee, task), await spend(lee, task, 1)) == (404, 404)
    assert await end(kim, task, answered=False) == 204
    assert (await end(kim, task), await spend(kim, task, 1)) == (409, 409)
    (row,) = await rows(owner, "SELECT * FROM work_tasks")
    assert (row["task_type"], row["quality_passed"]) == ("qa", False)
    assert row["completed_at"] > row["started_at"]


async def test_active_time_cannot_exceed_elapsed_time(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    kim = await api.client("kim")
    task = await begin(kim)
    assert await spend(kim, task, 30) == 422
    await age(owner, task, 100)
    for bad in (0, -5, 86_401, 1.5, None):
        assert await spend(kim, task, bad) == 422
    # 동시에 보내도 합이 흐른 시간을 넘지 않는다.
    results = await asyncio.gather(*(spend(kim, task, 40) for _ in range(4)))
    assert sorted(results) == [204, 204, 422, 422]
    assert [r["active_seconds"] for r in await rows(owner, "SELECT * FROM work_time_logs")] == [80]


# ── 초안 ─────────────────────────────────────────────────────────────────────


async def test_draft_task_runs_from_intake_to_approval(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    kim, lee, rev = [await api.client(n) for n in ("kim", "lee", "rev")]
    before = datetime.now(UTC)
    first = await start(kim)
    after = datetime.now(UTC)
    # 사실관계를 고쳐 다시 접수해도 처음 접수한 때부터 잰다. 남의 접수 번호는 쓰지 못한다.
    body = {"doc_type": "notice", "facts": FACTS, "previous_id": first["draft_id"]}
    again = (await kim.post("/api/drafts", json=body)).json()
    assert again["started_at"] == first["started_at"]
    assert (await finish(kim, again)).status_code == 201
    other = (await lee.post("/api/drafts", json=body)).json()
    assert other["started_at"] > first["started_at"]
    assert (await finish(lee, other)).status_code == 201
    draft = again["draft_id"]
    started = {str(r["id"]): r["started_at"] for r in await rows(owner, "SELECT * FROM work_tasks")}
    assert before <= started[draft] <= after < started[other["draft_id"]]

    await age(owner, draft, 100)
    assert await spend(kim, draft, 50) == 204
    assert (await spend(lee, draft, 5), await spend(rev, draft, 5)) == (404, 404)
    digest = await make_pending(owner, draft)
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await rev.post(f"/api/drafts/{draft}/assign-reviewer", json=me)).status_code == 204
    assert await spend(rev, draft, 20) == 204
    assert await end(kim, draft) == 404  # 초안은 승인으로만 끝난다
    res = await rev.post(f"/api/drafts/{draft}/approve", json={"expected_content_sha256": digest})
    assert res.status_code == 200, res.text
    assert await spend(kim, draft, 1) == 409
    (task,) = await rows(
        owner,
        "SELECT w.*, d.approved_at FROM work_tasks w JOIN draft_runs d ON d.id = w.id "
        "WHERE w.completed_at IS NOT NULL",
    )
    assert (task["task_type"], task["quality_passed"]) == ("draft_notice", True)
    assert task["completed_at"] == task["approved_at"]
    (seen,) = (await summary(rev))["recent"]
    assert (seen["active_seconds"], seen["elapsed_seconds"]) == (70, 100)


async def test_draft_without_a_task_is_still_approved(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    """시간을 재기 전에 만든 초안"""
    kim, rev = await api.client("kim"), await api.client("rev")
    draft = await make_draft(kim)
    digest = await make_pending(owner, draft)
    async with owner.begin() as conn:
        await conn.execute(text("DELETE FROM work_tasks"))
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await rev.post(f"/api/drafts/{draft}/assign-reviewer", json=me)).status_code == 204
    body = {"expected_content_sha256": digest}
    assert (await rev.post(f"/api/drafts/{draft}/approve", json=body)).status_code == 200


# ── 성과 ─────────────────────────────────────────────────────────────────────


async def test_savings_use_only_tasks_that_passed(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    rev = await api.client("rev")
    for elapsed, active, passed in ((100, 40, True), (300, 0, True), (1, 1, False)):
        await add_task(owner, "qa", elapsed, active, passed)
    await add_task(owner, "qa", None)
    await add_task(owner, "draft_notice", 500)
    for seconds in (300, 400, 900):
        body = {"task_type": "qa", "seconds": seconds, "note": "가상 과업"}
        assert (await rev.post("/api/roi/baselines", json=body)).status_code == 201
    seen = await summary(rev)
    assert seen["target"] == 0.35
    assert seen["types"]["qa"] == {
        "task_type": "qa",
        "passed": 2,
        "failed": 1,
        "unfinished": 1,
        "elapsed_median": 200,
        # 시간을 받지 못한 과업은 0초로 세지 않는다.
        "active_median": 40,
        "active_count": 1,
        "manual_count": 3,
        "manual_median": 400,
        "elapsed_saving": 0.5,
        "active_saving": 0.9,
    }
    notice, opinion = seen["types"]["draft_notice"], seen["types"]["draft_opinion"]
    assert (notice["passed"], notice["active_median"], notice["elapsed_saving"]) == (1, None, None)
    assert (opinion["passed"], opinion["elapsed_median"]) == (0, None)
    assert len(seen["recent"]) == 4
    assert "kim" not in str(seen) and "user" not in str(seen)


async def test_period_uses_korean_days(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    root = await api.client("root")
    # 한국 시각 5월 2일 00:30
    await add_task(owner, "qa", 60, started=datetime(2026, 5, 1, 15, 30, tzinfo=UTC))
    for start_day, end_day, expected in (
        ("2026-05-01", "2026-05-01", 0),
        ("2026-05-02", "2026-05-02", 1),
        ("0001-01-01", "9999-12-31", 1),
    ):
        seen = await summary(root, start=start_day, end=end_day)
        assert seen["types"]["qa"]["passed"] == expected


async def test_baselines_are_voided_not_erased(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    rev = await api.client("rev")
    body = {"task_type": "qa", "seconds": 600, "note": "가상 과업 1"}
    for change in ({"seconds": 0}, {"task_type": "x"}, {"note": "문의 010-1234-5678"}):
        assert (await rev.post("/api/roi/baselines", json=body | change)).status_code == 422
    added = (await rev.post("/api/roi/baselines", json=body)).json()["id"]
    url = f"/api/roi/baselines/{added}/void"
    assert [(await rev.post(url)).status_code for _ in range(2)] == [204, 404]
    assert (await summary(rev))["types"]["qa"]["manual_count"] == 0
    (kept,) = (await rev.get("/api/roi/baselines")).json()
    assert (kept["seconds"], kept["author"], bool(kept["voided_at"])) == (600, "rev", True)
    logged = await rows(
        owner, "SELECT event_type FROM audit_logs WHERE event_type LIKE 'ROI%' ORDER BY id"
    )
    assert [r["event_type"] for r in logged] == ["ROI_BASELINE_ADDED", "ROI_BASELINE_VOIDED"]
