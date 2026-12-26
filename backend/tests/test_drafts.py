"""서면 초안: 접수·당사자 매칭·상태 이동·검토자 배정·승인 잠금(실제 LLM 호출 없음)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.agents.drafts import content_sha256
from app.agents.entity_binding import (
    BindingError,
    BindingSource,
    DuplicateAliasError,
    PersonBindingRequiredError,
    ReservedTokenError,
    bind,
    to_aliases,
)
from app.agents.states import RUN_STEPS, DraftStatus, InvalidDraftStateError, check_move
from app.citations.verifier import (
    Citation,
    CitationVerifier,
    RejectReason,
    UnitRef,
    VerifiedCitation,
)
from tests.helpers import events, rows
from tests.test_api import Api, api, confirm, upload

__all__ = ["api"]

S = DraftStatus
FACTS = "임대인 홍길동은 보증금을 돌려주지 않는다. 임차인 김철수의 연락처는 010-9876-5432 이다."
DRAFT = {
    "title": "내용증명",
    "sections": [
        {
            "heading": "요구",
            "paragraphs": [{"text": "보증금을 반환하라", "citations": [], "status": "uncited"}],
        }
    ],
    "excluded": [],
    "missing_facts": [],
}

# ── 매칭 ─────────────────────────────────────────────────────────────────────

ONE = BindingSource("facts", "사실관계", "[인물A]은 [인물B]에게 [주소1]을 빌렸다")
TWO = BindingSource("d1", "문서1", "임대인 [인물A], 임차인 [인물B], 소재지 [주소1], [주소2]")
PEOPLE = {
    "facts": {"[인물A]": "[케이스:임차인1]", "[인물B]": "[케이스:임대인1]"},
    "d1": {"[인물A]": "[케이스:임대인1]", "[인물B]": "[케이스:임차인1]"},
}


def test_same_token_in_two_documents_is_told_apart() -> None:
    bound = bind([ONE, TWO], PEOPLE)
    # 두 글의 [인물A] 는 다른 사람이고, 합치지 않은 주소는 출처가 붙는다.
    assert to_aliases(ONE.text, bound["facts"]) == (
        "[케이스:임차인1]은 [케이스:임대인1]에게 [사실관계:주소1]을 빌렸다"
    )
    assert bound["d1"]["[주소1]"] == "[문서1:주소1]"
    merged = "[케이스:목적물주소1]"
    picks = {k: {**v, "[주소1]": merged} for k, v in PEOPLE.items()}
    bound = bind([ONE, TWO], picks)
    assert bound["facts"]["[주소1]"] == bound["d1"]["[주소1]"] == merged
    assert bound["d1"]["[주소2]"] == "[문서1:주소2]"


def test_bound_quote_resolves_to_the_document_offset() -> None:
    aliases = bind([ONE, TWO], PEOPLE)["d1"]
    document, chunk = uuid.uuid4(), uuid.uuid4()
    unit = UnitRef(uuid.uuid4(), document, "contract:d:v1:제1조", TWO.text, 0)
    verifier = CitationVerifier({chunk: [unit]}, {document: {a: t for t, a in aliases.items()}})

    def check(quote: str) -> VerifiedCitation | RejectReason:
        return verifier.check(
            Citation(
                chunk_id=str(chunk), canonical_citation_id=unit.canonical_id, quoted_span=quote
            )
        )

    found = check(to_aliases(TWO.text, aliases))
    assert isinstance(found, VerifiedCitation) and found.quoted_text == TWO.text
    swapped = "임대인 [케이스:임차인1], 임차인 [케이스:임대인1], 소재지"
    assert check(swapped) is RejectReason.SPAN_MISMATCH


@pytest.mark.parametrize(
    ("chosen", "error"),
    [
        ({}, PersonBindingRequiredError),
        ({"[인물A]": "[케이스:임대인1]"}, PersonBindingRequiredError),
        ({"[인물A]": "[케이스:임대인1]", "[인물B]": "[케이스:임대인1]"}, DuplicateAliasError),
        (
            {**PEOPLE["d1"], "[주소1]": "[케이스:주소1]", "[주소2]": "[케이스:주소1]"},
            DuplicateAliasError,
        ),
        ({**PEOPLE["d1"], "[인물A]": "[케이스:홍길동1]"}, BindingError),
        ({**PEOPLE["d1"], "[주소1]": "[케이스:임대인2]"}, BindingError),
        ({**PEOPLE["d1"], "[주소1]": "[문서1:주소2]"}, BindingError),
        ({**PEOPLE["d1"], "[인물C]": "[케이스:보증인1]"}, BindingError),
    ],
)
def test_ambiguous_binding_is_rejected(chosen: dict[str, str], error: type[Exception]) -> None:
    with pytest.raises(error):
        bind([TWO], {"d1": chosen})


def test_alias_shaped_text_and_unknown_source_are_rejected() -> None:
    with pytest.raises(ReservedTokenError):
        bind([BindingSource("facts", "사실관계", "[케이스:임대인1]이 말했다")], {})
    with pytest.raises(BindingError):
        bind([BindingSource("facts", "사실관계", "인물 없음")], {"d9": {}})


# ── 상태 ─────────────────────────────────────────────────────────────────────


def test_moves_follow_the_design() -> None:
    order = (*RUN_STEPS, S.PENDING_REVIEWER_APPROVAL)
    allowed = {
        *zip(order, order[1:], strict=False),
        *((s, stop) for s in RUN_STEPS for stop in (S.PAUSED_BUDGET, S.FAILED)),
        (S.PENDING_REVIEWER_APPROVAL, S.APPROVED),
        (S.PENDING_REVIEWER_APPROVAL, S.REJECTED),
        (S.PENDING_REVIEWER_APPROVAL, S.USER_EDITING),
        (S.REJECTED, S.USER_EDITING),
        (S.REJECTED, S.DRAFT_GENERATION),
        (S.USER_EDITING, S.INDEPENDENT_VERIFICATION),
    }

    def ok(current: S, target: S, resume: S | None = None) -> bool:
        try:
            check_move(current, target, resume)
        except InvalidDraftStateError:
            return False
        return True

    running = [s for s in S if s not in (S.PAUSED_BUDGET, S.FAILED)]
    assert {(a, b) for a in running for b in S if ok(a, b)} == allowed
    for stopped in (S.PAUSED_BUDGET, S.FAILED):
        for step in RUN_STEPS:
            assert [t for t in S if ok(stopped, t, step)] == [step]
        # 돌아갈 단계가 잘못 기록돼도 승인·검토 단계로는 건너뛸 수 없다.
        for wrong in set(S) - set(RUN_STEPS):
            assert not any(ok(stopped, t, wrong) for t in S)


def test_content_hash_ignores_key_order_only() -> None:
    assert content_sha256({"a": 1, "b": "가"}) == content_sha256({"b": "가", "a": 1})
    assert content_sha256({"a": 1}) != content_sha256({"a": 2})


# ── API ──────────────────────────────────────────────────────────────────────


async def start(client: httpx.AsyncClient, *documents: str) -> dict[str, Any]:
    res = await client.post(
        "/api/drafts",
        json={"doc_type": "notice", "facts": FACTS, "document_ids": list(documents)},
    )
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


ROLES = {"[인물A]": "[케이스:임대인1]", "[인물B]": "[케이스:임차인1]"}


async def finish(client: httpx.AsyncClient, draft: dict[str, Any], **extra: Any) -> httpx.Response:
    url = f"/api/drafts/{draft['draft_id']}"
    seen = await client.post(f"{url}/preview", json={"spans": draft["spans"]})
    assert seen.status_code == 200, seen.text
    preview = seen.json()
    body = {
        "spans": draft["spans"],
        "facts_sha256": preview["facts_sha256"],
        "aliases": {s["key"]: ROLES for s in preview["sources"]},
        **extra,
    }
    return await client.post(f"{url}/confirm-pii-and-binding", json=body)


async def make_draft(client: httpx.AsyncClient, *documents: str) -> str:
    draft = await start(client, *documents)
    res = await finish(client, draft)
    assert res.status_code == 201, res.text
    return str(draft["draft_id"])


async def make_pending(owner: AsyncEngine, draft_id: str) -> str:
    """AI 단계를 건너뛰고 재검증까지 마친 상태로 만든다."""
    digest = content_sha256(DRAFT)
    async with owner.begin() as conn:
        await conn.execute(
            text(
                "UPDATE draft_runs SET status='PENDING_REVIEWER_APPROVAL', "
                "final_draft_json=CAST(:j AS jsonb), verified_content_sha256=:h WHERE id=:i"
            ),
            {"j": json.dumps(DRAFT), "h": digest, "i": draft_id},
        )
    return digest


async def user_id(owner: AsyncEngine, name: str) -> str:
    return str((await rows(owner, f"SELECT id FROM users WHERE name='{name}'"))[0]["id"])


async def test_intake_stores_only_masked_facts(api: Api, owner: AsyncEngine) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    document = (await confirm(kim, await upload(kim))).json()["document_id"]
    draft = await start(kim, document)
    assert await rows(owner, "SELECT id FROM draft_runs") == []
    url = f"/api/drafts/{draft['draft_id']}"
    assert (await lee.post(f"{url}/preview", json={"spans": []})).status_code == 404
    # 초안의 사실관계를 문서 검수로 확정할 수 없다.
    wrong = {"doc_type": "case_doc", "text_spans": [], "title_spans": []}
    res = await kim.post(f"/api/documents/{draft['draft_id']}/confirm", json=wrong)
    assert res.status_code == 404

    # 가릴 구간을 바꾸면 [인물A] 가 다른 사람이 되므로 앞서 한 매칭으로는 확정되지 않는다.
    changed = await finish(kim, draft, spans=draft["spans"][1:])
    assert (changed.status_code, changed.json()["code"]) == (409, "VERSION_CONFLICT")
    unbound = await finish(kim, draft, aliases={})
    assert (unbound.status_code, unbound.json()["code"]) == (422, "PERSON_BINDING_REQUIRED")
    assert await rows(owner, "SELECT id FROM draft_runs") == []

    assert (await finish(kim, draft)).status_code == 201
    stored = str(await rows(owner, "SELECT * FROM draft_runs"))
    assert "FACT_STRUCTURING" in stored and "[사실관계:연락처1]" in stored
    logs = str(await rows(owner, "SELECT detail_json FROM audit_logs"))
    for secret in ("홍길동", "김철수", "9876"):
        assert secret not in stored + logs
    assert (await kim.post(f"{url}/preview", json={"spans": []})).status_code == 404
    assert (await events(owner))[-2:] == ["DRAFT_CREATED", "PII_REVIEW_COMPLETED_ORIGINAL_PURGED"]


async def test_other_peoples_documents_cannot_be_attached(api: Api) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    document = (await confirm(kim, await upload(kim))).json()["document_id"]
    body = {"doc_type": "notice", "facts": FACTS, "document_ids": [document]}
    assert (await lee.post("/api/drafts", json=body)).status_code == 403
    assert (await (await api.client("root")).post("/api/drafts", json=body)).status_code == 403


async def test_reviewer_access_follows_assignment(api: Api, owner: AsyncEngine) -> None:
    kim, lee, rev = [await api.client(n) for n in ("kim", "lee", "rev")]
    document = (await confirm(kim, await upload(kim))).json()["document_id"]
    draft_id = await make_draft(kim, document)
    url, doc_url = f"/api/drafts/{draft_id}", f"/api/documents/{document}"
    me = {"reviewer_id": await user_id(owner, "rev")}

    # 아직 검토를 기다리지 않는 초안은 검토자에게 보이지도, 스스로 맡을 수도 없다.
    assert (await rev.get(url)).status_code == 403
    assert (await rev.post(f"{url}/assign-reviewer", json=me)).status_code == 403
    await make_pending(owner, draft_id)
    assert [d["id"] for d in (await rev.get("/api/drafts")).json()] == [draft_id]
    assert (await rev.get(url)).status_code == 200
    assert (await rev.get(doc_url)).status_code == 403
    assert (await rev.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    assert (await rev.get(doc_url)).status_code == 200
    # 열람만 되고 질의에는 쓸 수 없다.
    ask = {"question": "보증금은 얼마인가요?", "document_ids": [document]}
    assert (await rev.post("/api/qa/ask", json=ask)).status_code == 403

    assert (await lee.get(url)).status_code == 403
    assert (await lee.get("/api/drafts")).json() == []
    assert (await lee.post(f"{url}/assign-reviewer", json=me)).status_code == 403
    assert (await (await api.client("root")).get(url)).status_code == 200
    assert (await events(owner))[-1] == "ADMIN_UPLOADED_DOC_VIEWED"
    bad = await kim.post(
        f"{url}/assign-reviewer", json={"reviewer_id": await user_id(owner, "lee")}
    )
    assert (bad.status_code, bad.json()["code"]) == (422, "INVALID_REVIEWER")


async def test_approval_locks(api: Api, owner: AsyncEngine, runtime: AsyncEngine) -> None:
    kim, rev = await api.client("kim"), await api.client("rev")
    draft_id = await make_draft(kim)
    url = f"/api/drafts/{draft_id}"

    async def approve(client: httpx.AsyncClient, digest: str) -> tuple[int, str | None]:
        res = await client.post(f"{url}/approve", json={"expected_content_sha256": digest})
        return res.status_code, res.json().get("code")

    digest = content_sha256(DRAFT)
    assert await approve(kim, digest) == (403, "FORBIDDEN")
    assert await approve(rev, digest) == (409, "REVIEWER_NOT_ASSIGNED")
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await kim.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    assert await approve(rev, digest) == (409, "INVALID_STATE")
    await make_pending(owner, draft_id)
    assert await approve(rev, "0" * 64) == (409, "VERSION_CONFLICT")

    # 검증한 뒤 저장된 내용만 몰래 바뀐 경우
    async with owner.begin() as conn:
        await conn.execute(text('UPDATE draft_runs SET final_draft_json=\'{"title": "변조"}\''))
    assert await approve(rev, digest) == (409, "VERSION_CONFLICT")
    await make_pending(owner, draft_id)
    assert await approve(rev, digest) == (200, None)
    assert await approve(rev, digest) == (409, "INVALID_STATE")
    assert (await kim.post(f"{url}/assign-reviewer", json=me)).status_code == 409
    assert (await events(owner))[-1] == "DRAFT_APPROVED"
    for sql, message in (
        ("UPDATE draft_runs SET status='USER_EDITING', approved_at=NULL", "immutable"),
        ("UPDATE draft_runs SET facts_masked='x'", "permission denied"),
        ("DELETE FROM draft_runs", "permission denied"),
        ("UPDATE draft_steps SET attempt_no=9", "permission denied"),
        (
            "INSERT INTO draft_runs (id, author_id, doc_type, attached_doc_ids, facts_masked, "
            "entity_binding_json, status, approved_at) SELECT gen_random_uuid(), author_id, "
            "doc_type, '[]', '', '{}', 'APPROVED', now() FROM draft_runs",
            "permission denied",
        ),
    ):
        async with runtime.connect() as conn:
            with pytest.raises(DBAPIError, match=message):
                await conn.execute(text(sql))


async def test_reviewer_cannot_approve_own_or_others_draft(api: Api, owner: AsyncEngine) -> None:
    rev = await api.client("rev")
    draft_id = await make_draft(rev)
    digest = await make_pending(owner, draft_id)
    url, body = f"/api/drafts/{draft_id}", {"expected_content_sha256": digest}
    for call in (
        rev.post(f"{url}/approve", json=body),
        rev.post(f"{url}/assign-reviewer", json={"reviewer_id": await user_id(owner, "rev")}),
        rev.post(f"{url}/reject", json={"feedback": "다시 써 주세요"}),
    ):
        res = await call
        assert (res.status_code, res.json()["code"]) == (403, "SELF_APPROVAL_FORBIDDEN")

    async with owner.begin() as conn:
        await conn.execute(text("UPDATE users SET role='reviewer' WHERE name IN ('kim','lee')"))
    kim, lee = await api.client("kim"), await api.client("lee")
    assign = {"reviewer_id": await user_id(owner, "kim")}
    assert (await rev.post(f"{url}/assign-reviewer", json=assign)).status_code == 204
    res = await lee.post(f"{url}/approve", json=body)
    assert (res.status_code, res.json()["code"]) == (403, "NOT_ASSIGNED_REVIEWER")
    # 배정된 뒤 역할을 잃으면 승인도 열람도 못 한다.
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE users SET role='practitioner' WHERE name='kim'"))
    assert (await kim.post(f"{url}/approve", json=body)).status_code == 403
    assert (await kim.get(url)).status_code == 403


async def test_database_only_accepts_run_steps_as_resume_point(
    api: Api, owner: AsyncEngine
) -> None:
    await make_draft(await api.client("kim"))
    sql = "UPDATE draft_runs SET status='PAUSED_BUDGET', resume_step=:s"
    for step in (*set(S) - set(RUN_STEPS), None):
        async with owner.connect() as conn:
            with pytest.raises(DBAPIError, match="ck_draft_resume"):
                await conn.execute(text(sql), {"s": step})
    async with owner.connect() as conn:
        for step in RUN_STEPS:
            await conn.execute(text(sql), {"s": step})


async def test_reject_checks_permission_before_reading_the_feedback(
    api: Api, owner: AsyncEngine
) -> None:
    kim, rev = await api.client("kim"), await api.client("rev")
    body = {"feedback": "홍길동 부분을 다시 써 주세요"}

    async def code(draft_id: object) -> str:
        res = await rev.post(f"/api/drafts/{draft_id}/reject", json=body)
        return str(res.json()["code"])

    assert await code(uuid.uuid4()) == "DRAFT_NOT_FOUND"
    assert await code(await make_draft(rev)) == "SELF_APPROVAL_FORBIDDEN"
    draft_id = await make_draft(kim)
    assert await code(draft_id) == "REVIEWER_NOT_ASSIGNED"
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await kim.post(f"/api/drafts/{draft_id}/assign-reviewer", json=me)).status_code == 204
    assert await code(draft_id) == "INVALID_STATE"
    await make_pending(owner, draft_id)
    assert await code(draft_id) == "PII_CONFIRMATION_REQUIRED"


async def test_long_feedback_can_be_checked_then_masked(api: Api, owner: AsyncEngine) -> None:
    kim, rev = await api.client("kim"), await api.client("rev")
    draft_id = await make_draft(kim)
    await make_pending(owner, draft_id)
    url = f"/api/drafts/{draft_id}"
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await rev.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    checked = await rev.post("/api/pii/check", json={"text": "가 " * 900 + "홍길동의 의무"})
    assert checked.status_code == 200, checked.text
    body = {"feedback": checked.json()["text"], "pii_spans": checked.json()["spans"]}
    assert (await rev.post(f"{url}/reject", json=body)).status_code == 204
    stored = (await rows(owner, "SELECT reviewer_feedback_masked FROM draft_runs"))[0]
    assert stored["reviewer_feedback_masked"].endswith("[의견:인물A]의 의무")
    assert (
        await (await api.client("root")).post("/api/pii/check", json={"text": "가"})
    ).status_code == 403


async def test_problems_are_reported_before_matching(api: Api) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    body = {"doc_type": "notice", "facts": "[케이스:임대인1]이 보증금을 돌려주지 않는다"}
    draft = (await kim.post("/api/drafts", json=body)).json()
    res = await kim.post(f"/api/drafts/{draft['draft_id']}/preview", json={"spans": []})
    assert (res.status_code, res.json()["code"]) == (422, "RESERVED_TOKEN_IN_TEXT")
    # 첨부 권한이 없으면 개인정보 탐지 모델을 돌리기 전에 막는다.
    document = (await confirm(kim, await upload(kim))).json()["document_id"]

    def unavailable() -> Any:
        raise AssertionError("탐지를 먼저 실행했다")

    object.__setattr__(api.svc, "pii", unavailable)
    res = await lee.post("/api/drafts", json={**body, "document_ids": [document]})
    assert res.status_code == 403


async def test_reject_feedback_is_masked(api: Api, owner: AsyncEngine) -> None:
    kim, rev = await api.client("kim"), await api.client("rev")
    draft_id = await make_draft(kim)
    await make_pending(owner, draft_id)
    url = f"/api/drafts/{draft_id}"
    me = {"reviewer_id": await user_id(owner, "rev")}
    assert (await rev.post(f"{url}/assign-reviewer", json=me)).status_code == 204
    feedback = "홍길동의 의무를 더 분명히 적어 주세요"
    asked = await rev.post(f"{url}/reject", json={"feedback": feedback})
    assert asked.json()["code"] == "PII_CONFIRMATION_REQUIRED"
    spans = [{"start": 0, "end": 3, "kind": "인물"}]
    res = await rev.post(f"{url}/reject", json={"feedback": feedback, "pii_spans": spans})
    assert res.status_code == 204, res.text
    shown = (await kim.get(url)).json()
    assert shown["status"] == "REJECTED"
    assert shown["reviewer_feedback_masked"].startswith("[의견:인물A]의 의무")
    assert "가명" in shown["pseudonym_notice"]
