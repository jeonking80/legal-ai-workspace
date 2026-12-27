"""관리 화면: 권한, 감사 기록, 역할 변경, 예산, 개인정보 규칙."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.drafts import load_draft
from app.core.auth import CurrentUser, ForbiddenError, create_user
from tests.helpers import FIRST_PII, rows, set_policies
from tests.test_api import PASSWORD, Api, api, confirm, upload  # noqa: F401
from tests.test_drafts import DRAFT, make_draft, make_pending, user_id


async def someone(owner: AsyncEngine, name: str) -> CurrentUser:
    (row,) = await rows(owner, f"SELECT id, email, name, role FROM users WHERE name = '{name}'")
    return CurrentUser(**row)


async def events(owner: AsyncEngine, name: str) -> list[dict[str, Any]]:
    return await rows(owner, f"SELECT * FROM audit_logs WHERE event_type = '{name}' ORDER BY id")


async def role_of(owner: AsyncEngine, name: str) -> str:
    return (await someone(owner, name)).role


# ── 권한 ─────────────────────────────────────────────────────────────────────

NOBODY = "00000000-0000-0000-0000-000000000000"
ENDPOINTS: list[tuple[str, str, Any]] = [
    ("GET", "audit-logs", None),
    ("GET", "documents", None),
    ("GET", "users", None),
    ("GET", "pii-rules", None),
    ("PUT", f"users/{NOBODY}/role", {"role": "admin"}),
    ("PUT", "budget/policies", {}),
    ("POST", "budget/unlock", {}),
    ("POST", "pii-rules", {}),
    ("POST", f"pii-rules/{NOBODY}/activate", {}),
]


async def test_only_administrators_reach_the_console(api: Api) -> None:  # noqa: F811
    paths = {
        (method.upper(), path.removeprefix("/api/admin/").replace("{user_id}", NOBODY))
        for path, methods in api.app.openapi()["paths"].items()
        if path.startswith("/api/admin/")
        for method in methods
    }
    assert {(m, p.replace("{version_id}", NOBODY)) for m, p in paths} == {
        (m, p) for m, p, _ in ENDPOINTS
    }
    for name, status in (("kim", 403), ("rev", 403), (None, 401)):
        client = await api.client(name)
        for method, path, body in ENDPOINTS:
            res = await client.request(method, f"/api/admin/{path}", json=body)
            assert res.status_code == status, (name, path)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT password_hash FROM users",
        "UPDATE users SET password_hash = 'x'",
        "UPDATE users SET is_active = true",
        "INSERT INTO users (id) VALUES (gen_random_uuid())",
        "SELECT token_sha256 FROM user_sessions",
        "UPDATE audit_logs SET event_type = 'x'",
        "DELETE FROM audit_logs",
        "UPDATE pii_rule_versions SET allow_patterns = '[]'",
        "DELETE FROM pii_rule_versions",
        "UPDATE budget_policies SET window_started_at = now()",
        "UPDATE draft_runs SET reviewer_id = NULL",
    ],
)
async def test_console_account_stays_narrow(console: AsyncEngine, sql: str) -> None:
    async with console.connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied"):
            await conn.execute(text(sql))


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE users SET role = 'admin'",
        "UPDATE pii_rule_versions SET is_active = false",
        "SELECT release_reviews(gen_random_uuid())",
    ],
)
async def test_app_account_gains_nothing(runtime: AsyncEngine, sql: str) -> None:
    async with runtime.connect() as conn:
        with pytest.raises(DBAPIError, match="permission denied"):
            await conn.execute(text(sql))


# ── 감사 기록과 자료 ─────────────────────────────────────────────────────────


async def test_audit_logs_are_filtered_and_paged(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    root, kim = await api.client("root"), await someone(owner, "kim")
    async with owner.begin() as conn:
        await conn.execute(text("TRUNCATE audit_logs RESTART IDENTITY"))
        # 한국 시각으로 1월 1일 23:30 과 1월 2일 00:30
        await conn.execute(
            text(
                "INSERT INTO audit_logs (event_type, actor_role, actor_id, created_at) VALUES "
                "('A', 'practitioner', :kim, '2026-01-01T14:30:00Z'),"
                "('B', 'system', NULL, '2026-01-01T15:30:00Z')"
            ),
            {"kim": kim.id},
        )
        await conn.execute(
            text(
                "INSERT INTO audit_logs (event_type, actor_role, created_at) "
                "SELECT 'C', 'system', '2026-02-01T00:00:00Z' FROM generate_series(1, 60)"
            )
        )

    async def find(**params: Any) -> dict[str, Any]:
        res = await root.get("/api/admin/audit-logs", params=params)
        assert res.status_code == 200, res.text
        body: dict[str, Any] = res.json()
        return body

    first = await find()
    second = await find(before=first["next"])
    assert [len(first["items"]), len(second["items"]), second["next"]] == [50, 12, None]
    ids = [i["id"] for i in (*first["items"], *second["items"])]
    assert ids == list(range(62, 0, -1))
    for params, expected in (
        ({"start": "2026-01-01", "end": "2026-01-01"}, ["A"]),
        ({"start": "2026-01-02", "end": "2026-01-02"}, ["B"]),
        ({"event_type": "B"}, ["B"]),
        ({"actor_id": str(kim.id)}, ["A"]),
    ):
        assert [i["event_type"] for i in (await find(**params))["items"]] == expected
    # 날짜 칸이 낼 수 있는 양 끝도 오류가 되지 않는다.
    edge = await find(start="0001-01-01", end="9999-12-31")
    assert len(edge["items"]) == 50
    for bad in ({"before": 10**30}, {"event_type": "\x00"}):
        assert (await root.get("/api/admin/audit-logs", params=bad)).status_code == 422
    (entry,) = (await find(event_type="A"))["items"]
    assert (entry["actor"], entry["actor_role"]) == ("kim", "practitioner")


async def test_document_versions_leave_out_uploads(api: Api) -> None:  # noqa: F811
    kim, root = await api.client("kim"), await api.client("root")
    assert (await confirm(kim, await upload(kim))).status_code == 201
    listed = (await root.get("/api/admin/documents")).json()
    assert [d["doc_key"] for d in listed] == ["civil", "act"]
    assert all(d["superseded_at"] is None for d in listed)


# ── 역할 ─────────────────────────────────────────────────────────────────────


async def change(client: Any, target: Any, role: str) -> Any:
    return await client.put(f"/api/admin/users/{target}/role", json={"role": role})


async def test_role_change_ends_sessions_and_releases_open_reviews(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    root, kim, rev = [await api.client(n) for n in ("root", "kim", "rev")]
    reviewer = await user_id(owner, "rev")
    drafts = [await make_draft(kim) for _ in range(3)]
    for draft in drafts:
        await make_pending(owner, draft)
        res = await kim.post(f"/api/drafts/{draft}/assign-reviewer", json={"reviewer_id": reviewer})
        assert res.status_code == 204, res.text
    opened, approved, rejected = drafts
    async with owner.begin() as conn:
        for draft, status in ((approved, "APPROVED"), (rejected, "REJECTED")):
            await conn.execute(
                text(
                    "UPDATE draft_runs SET status = :status, approved_at = "
                    "CASE WHEN :status = 'APPROVED' THEN now() END WHERE id = :id"
                ),
                {"status": status, "id": draft},
            )

    assert (await change(root, reviewer, "practitioner")).status_code == 204
    assert (await rev.get("/api/auth/me")).status_code == 401  # 다시 로그인해야 한다
    assert (await kim.get("/api/auth/me")).status_code == 200
    kept = {
        str(r["id"]): r["reviewer_id"]
        for r in await rows(owner, "SELECT id, reviewer_id FROM draft_runs")
    }
    assert kept[opened] is None
    assert str(kept[approved]) == str(kept[rejected]) == reviewer
    (event,) = await events(owner, "RBAC_ROLE_UPDATED")
    assert event["actor_id"] == (await someone(owner, "root")).id
    assert event["detail_json"] == {
        "before": "reviewer",
        "after": "practitioner",
        "sessions_ended": 1,
        "released_drafts": [opened],
    }
    # 검토자가 아니게 되었으므로 배정할 수 없다.
    body = {"reviewer_id": reviewer}
    assert (await kim.post(f"/api/drafts/{opened}/assign-reviewer", json=body)).status_code == 422


async def test_role_change_refusals(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    root = await api.client("root")
    runner = (await rows(owner, "SELECT id FROM users WHERE email LIKE 'eval-runner%'"))[0]["id"]
    listed = (await root.get("/api/admin/users")).json()
    assert {u["name"] for u in listed} == {"kim", "lee", "rev", "root"}
    assert all("password_hash" not in u for u in listed)
    for target, role, status in (
        (await user_id(owner, "root"), "practitioner", 409),
        (await user_id(owner, "kim"), "practitioner", 409),
        (await user_id(owner, "kim"), "owner", 422),
        (runner, "admin", 404),
        (NOBODY, "admin", 404),
    ):
        assert (await change(root, target, role)).status_code == status
    assert await events(owner, "RBAC_ROLE_UPDATED") == []


async def test_two_administrators_cannot_remove_each_other(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    await create_user(owner, email="boss@example.com", name="boss", role="admin", password=PASSWORD)
    root, boss = await someone(owner, "root"), await someone(owner, "boss")
    results = await asyncio.gather(
        api.svc.admin.change_role(root, boss.id, "reviewer"),
        api.svc.admin.change_role(boss, root.id, "reviewer"),
        return_exceptions=True,
    )
    assert sorted(type(r) for r in results if r is not None) == [ForbiddenError]
    assert sorted([await role_of(owner, "root"), await role_of(owner, "boss")]) == [
        "admin",
        "reviewer",
    ]


async def test_assignment_waits_for_a_role_change(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    """역할을 바꾸는 중에 들어온 배정은 바뀐 역할을 보고 거절된다."""
    kim = await api.client("kim")
    draft, reviewer = await make_draft(kim), await user_id(owner, "rev")
    await make_pending(owner, draft)
    async with owner.begin() as conn:
        await conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"role:{reviewer}"},
        )
        waiting = asyncio.create_task(
            kim.post(f"/api/drafts/{draft}/assign-reviewer", json={"reviewer_id": reviewer})
        )
        await asyncio.sleep(0.3)
        assert not waiting.done()
        await conn.execute(text("UPDATE users SET role = 'practitioner' WHERE name = 'rev'"))
    assert (await waiting).status_code == 422


async def rejected_draft(kim: Any, owner: AsyncEngine, reviewer: str) -> tuple[str, dict[str, Any]]:
    """검토자가 배정된 채 반려된 초안과, 그대로 다시 내는 수정 요청"""
    draft = await make_draft(kim)
    digest = await make_pending(owner, draft)
    body = {"reviewer_id": reviewer}
    assert (await kim.post(f"/api/drafts/{draft}/assign-reviewer", json=body)).status_code == 204
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE draft_runs SET status = 'REJECTED'"))
    (section,) = DRAFT["sections"]
    paragraphs = [{"text": p["text"], "citation_ids": []} for p in section["paragraphs"]]
    return draft, {
        "title": DRAFT["title"],
        "sections": [{"heading": section["heading"], "paragraphs": paragraphs}],
        "expected_content_sha256": digest,
    }


async def reviewer_of(owner: AsyncEngine, draft: str) -> str | None:
    (row,) = await rows(owner, f"SELECT reviewer_id FROM draft_runs WHERE id = '{draft}'")
    return row["reviewer_id"] and str(row["reviewer_id"])


@pytest.mark.parametrize("action", ["edit", "revise"])
@pytest.mark.parametrize("demoted", [True, False])
async def test_resubmitted_draft_keeps_only_a_current_reviewer(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
    action: str,
    demoted: bool,
) -> None:
    kim, reviewer = await api.client("kim"), await user_id(owner, "rev")
    draft, body = await rejected_draft(kim, owner, reviewer)
    if demoted:
        assert (await change(await api.client("root"), reviewer, "practitioner")).status_code == 204
        assert await reviewer_of(owner, draft) == reviewer  # 반려한 기록은 남는다
    res = await kim.post(f"/api/drafts/{draft}/{action}", json=body if action == "edit" else {})
    assert res.status_code == 204, res.text
    assert await reviewer_of(owner, draft) == (None if demoted else reviewer)


async def test_role_change_waits_for_a_resubmission(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    """다시 내는 중인 초안은 아직 반려 상태로 보이므로, 끝나기를 기다렸다가 배정을 푼다."""
    kim, reviewer = await api.client("kim"), await user_id(owner, "rev")
    draft, _ = await rejected_draft(kim, owner, reviewer)
    root = await someone(owner, "root")
    async with owner.begin() as conn:
        # edit 이 역할을 확인하고 아직 커밋하지 않은 순간
        await conn.execute(text("UPDATE draft_runs SET status = 'INDEPENDENT_VERIFICATION'"))
        changing = asyncio.create_task(
            api.svc.admin.change_role(root, uuid.UUID(reviewer), "practitioner")
        )
        await asyncio.sleep(0.3)
        assert not changing.done()
    await changing
    assert await reviewer_of(owner, draft) is None


async def test_reassignment_and_role_change_do_not_deadlock(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kim, reviewer = await api.client("kim"), await user_id(owner, "rev")
    draft = await make_draft(kim)
    url, body = f"/api/drafts/{draft}/assign-reviewer", {"reviewer_id": reviewer}
    assert (await kim.post(url, json=body)).status_code == 204
    started = asyncio.Event()

    async def slow(*args: Any, **kwargs: Any) -> Any:
        row = await load_draft(*args, **kwargs)
        started.set()
        await asyncio.sleep(0.3)  # 초안을 잠근 채 역할 변경이 끼어들 틈을 준다
        return row

    monkeypatch.setattr("app.agents.drafts.load_draft", slow)
    assigning = asyncio.create_task(kim.post(url, json=body))
    await started.wait()
    root = await someone(owner, "root")
    await api.svc.admin.change_role(root, uuid.UUID(reviewer), "practitioner")
    assert (await assigning).status_code == 204
    assert await reviewer_of(owner, draft) is None


async def test_reviews_of_a_current_reviewer_cannot_be_released(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
    console: AsyncEngine,
) -> None:
    kim, reviewer = await api.client("kim"), await user_id(owner, "rev")
    draft = await make_draft(kim)
    body = {"reviewer_id": reviewer}
    assert (await kim.post(f"/api/drafts/{draft}/assign-reviewer", json=body)).status_code == 204
    async with console.begin() as conn:
        released = await conn.scalars(text(f"SELECT release_reviews('{reviewer}')"))
        assert released.all() == []
    assert (await rows(owner, "SELECT reviewer_id FROM draft_runs"))[0]["reviewer_id"] is not None


# ── 예산 ─────────────────────────────────────────────────────────────────────


async def test_budget_changes_carry_the_administrator(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    root, admin = await api.client("root"), await user_id(owner, "root")
    await set_policies(owner, daily={"max_tokens": 100, "hard_stop_locked": True})
    limit = {
        "scope": "monthly",
        "max_tokens": None,
        "max_cost_usd": "12.5",
        "calibrated": True,
        "note": "운영 한도 확정",
    }
    res = await root.put("/api/admin/budget/policies", json=limit)
    assert res.status_code == 204, res.text
    unlock = {"scope": "daily", "new_limit_tokens": 200, "note": "시연 계속"}
    res = await root.post("/api/admin/budget/unlock", json=unlock)
    assert res.status_code == 204, res.text
    state = {
        r["scope"]: r
        for r in await rows(
            owner,
            "SELECT scope, max_tokens, max_cost_usd, hard_stop_locked, updated_by "
            "FROM budget_policies",
        )
    }
    assert (state["monthly"]["max_tokens"], state["monthly"]["max_cost_usd"]) == (None, 12.5)
    assert (state["daily"]["max_tokens"], state["daily"]["hard_stop_locked"]) == (200, False)
    assert state["monthly"]["updated_by"] == state["daily"]["updated_by"] == admin
    for name, reason in (
        ("CONFIG_UPDATED", "운영 한도 확정"),
        ("TOKEN_HARD_STOP_RELEASED", "시연 계속"),
    ):
        (event,) = await events(owner, name)
        assert (str(event["actor_id"]), event["actor_role"]) == (admin, "admin")
        assert event["detail_json"]["reason"] == reason


@pytest.mark.parametrize(
    ("method", "path", "body", "message"),
    [
        ("PUT", "policies", {"max_tokens": None, "max_cost_usd": None}, "하나는 필요"),
        ("PUT", "policies", {"max_tokens": 0}, "형식"),
        ("PUT", "policies", {"note": " "}, "사유"),
        ("PUT", "policies", {"note": "문의 010-1234-5678"}, "개인정보"),
        ("POST", "unlock", {"new_limit_tokens": 10}, "잠겨 있지"),
        ("POST", "unlock", {}, "하나는 반드시"),
    ],
)
async def test_budget_refusals(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
    method: str,
    path: str,
    body: dict[str, Any],
    message: str,
) -> None:
    base = {"scope": "daily", "note": "조정"}
    if method == "PUT":
        base |= {"max_tokens": 5, "max_cost_usd": None, "calibrated": True}
    root = await api.client("root")
    res = await root.request(method, f"/api/admin/budget/{path}", json=base | body)
    assert res.status_code == 422 and message in res.json()["message"]
    assert await events(owner, "CONFIG_UPDATED") == []


# ── 개인정보 규칙 ────────────────────────────────────────────────────────────


@pytest.fixture
def small_benchmark(api: Api, tmp_path: Path) -> None:  # noqa: F811
    """시험용 모델은 홍길동과 김철수만 이름으로 안다."""

    def write(name: str, *cases: str) -> None:
        body = {"cases": [{"id": f"{name}-{i}", "text": t} for i, t in enumerate(cases)]}
        (tmp_path / f"pii_{name}.json").write_text(json.dumps(body | {"traps": []}), "utf-8")

    write("benchmark", "{{인물:홍길동}}이 계약했다.")
    write("holdout", "{{인물:김철수}}가 이사했다.")
    api.svc.pii_rules._evals_dir = tmp_path


async def current(client: Any) -> dict[str, Any]:
    versions = (await client.get("/api/admin/pii-rules")).json()["versions"]
    (active,) = [v for v in versions if v["is_active"]]
    return active  # type: ignore[no-any-return]


async def save(client: Any, base: dict[str, Any], **changes: Any) -> Any:
    fields = {k: base[k] for k in ("allow_patterns", "not_person")}
    body = {"base_id": base["id"], "note": "조정", **fields, **changes}
    return await client.post("/api/admin/pii-rules", json=body)


@pytest.mark.usefixtures("small_benchmark")
async def test_saved_rules_apply_at_once_and_can_be_reverted(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
) -> None:
    root, kim = await api.client("root"), await api.client("kim")

    async def spans(question: str) -> int:
        res = await kim.post("/api/qa/check-pii", json={"question": question})
        return len(res.json()["spans"])

    first = await current(root)
    assert (first["version_tag"], first["allow_patterns"]) == ("v1", FIRST_PII["allow_patterns"])
    assert await spans("임대인: 서민정") == 1
    res = await save(root, first, not_person=[*first["not_person"], " 서민정 ", "서민정", ""])
    assert res.status_code == 201, res.text
    assert await spans("임대인: 서민정") == 0
    second = await current(root)
    assert (second["version_tag"], second["author"]) == ("v2", "root")
    assert second["not_person"] == [*first["not_person"], "서민정"]
    # 먼저 열어 둔 화면에서 저장하면 앞사람의 변경을 덮지 않는다.
    assert (await save(root, first, allow_patterns=[])).status_code == 409
    assert (await root.post(f"/api/admin/pii-rules/{first['id']}/activate")).status_code == 200
    assert await spans("임대인: 서민정") == 1
    assert (await root.post(f"/api/admin/pii-rules/{first['id']}/activate")).status_code == 422
    assert (await root.post(f"/api/admin/pii-rules/{NOBODY}/activate")).status_code == 404
    saved = await events(owner, "PII_RULE_UPDATED")
    assert [e["detail_json"]["tag"] for e in saved] == ["v2", "v1"]
    assert saved[0]["detail_json"]["words"] == {"added": 1, "removed": 0}
    assert "서민정" not in json.dumps(saved[0]["detail_json"], ensure_ascii=False)


@pytest.mark.usefixtures("small_benchmark")
async def test_rules_that_miss_people_are_refused(api: Api, owner: AsyncEngine) -> None:  # noqa: F811
    root = await api.client("root")
    first = await current(root)
    words = first["not_person"]
    for changes, status, message in (
        ({"not_person": [*words, "홍길동"]}, 409, "재현율 0.0%"),
        ({"not_person": [*words, "김철수"]}, 409, "확인용 문항"),
        ({}, 422, "바뀐 내용이 없습니다"),
        ({"allow_patterns": ["(?=가)"]}, 422, "쓸 수 없는 식"),
        ({"allow_patterns": ["가" * 201]}, 422, "200자까지"),
        ({"allow_patterns": [f"가{i}" for i in range(51)]}, 422, "50개까지"),
        ({"not_person": ["010-1234-5678"]}, 422, "개인정보"),
    ):
        res = await save(root, first, **changes)
        assert (res.status_code, message in res.json()["message"]) == (status, True), res.text
        # 확인용 문항은 통과 여부만 알린다.
        assert "holdout" not in res.text and "김철수" not in res.text
    assert (await current(root))["id"] == first["id"]
    assert await events(owner, "PII_RULE_UPDATED") == []


@pytest.mark.usefixtures("small_benchmark")
async def test_concurrent_saves_keep_one_active_version(api: Api) -> None:  # noqa: F811
    root = await api.client("root")
    first = await current(root)
    results = await asyncio.gather(
        *(save(root, first, not_person=[*first["not_person"], word]) for word in ("가나", "다라"))
    )
    assert sorted(r.status_code for r in results) == [201, 409]
    assert (await current(root))["version_tag"] == "v2"


@pytest.mark.usefixtures("small_benchmark")
async def test_rules_are_checked_after_hidden_characters_are_removed(api: Api) -> None:  # noqa: F811
    root = await api.client("root")
    first = await current(root)
    res = await save(root, first, not_person=["010\u200b-1234-5678"])
    assert (res.status_code, "개인정보" in res.json()["message"]) == (422, True), res.text


@pytest.mark.usefixtures("small_benchmark")
@pytest.mark.parametrize("action", ["save", "activate"])
async def test_rules_need_an_administrator_until_the_end(
    api: Api,  # noqa: F811
    owner: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """채점하는 몇 초 사이에 관리자가 아니게 된 사람의 저장은 받지 않는다."""
    client, console = await api.client("root"), api.svc.pii_rules
    first = await current(client)
    if action == "activate":
        res = await save(client, first, not_person=[*first["not_person"], "가나"])
        assert res.status_code == 201, res.text
    root, before = await someone(owner, "root"), await current(client)
    check, loop = console._check, asyncio.get_running_loop()

    async def demote() -> None:
        async with owner.begin() as conn:
            await conn.execute(text("UPDATE users SET role = 'reviewer' WHERE name = 'root'"))

    def slow(*args: Any) -> Any:
        scores = check(*args)
        asyncio.run_coroutine_threadsafe(demote(), loop).result(10)
        return scores

    monkeypatch.setattr(console, "_check", slow)
    with pytest.raises(ForbiddenError):
        if action == "save":
            await console.save(root, uuid.UUID(before["id"]), [], ["다라"], "조정")
        else:
            await console.activate(root, uuid.UUID(first["id"]))
    active = await rows(owner, "SELECT id FROM pii_rule_versions WHERE is_active")
    assert [str(r["id"]) for r in active] == [before["id"]]
