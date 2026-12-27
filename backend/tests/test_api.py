"""HTTP → 최소 권한 DB 계정 → 검색 → 게이트웨이(가짜 공급자) → 인용 검증 전 경로."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, ClassVar

import httpx
import numpy as np
import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.admin.console import AdminConsole
from app.agents.drafts import DraftService
from app.agents.workflow import DraftWorkflowEngine
from app.api.deps import SESSION_COOKIE, Services
from app.core.auth import create_user
from app.core.config import REPO_ROOT, Settings
from app.eval.configs import ConfigConsole
from app.eval.console import EvalConsole
from app.eval.drafts import DraftEvalRunner
from app.eval.launcher import EvalLauncher, Runners
from app.eval.runner import EvalRunner
from app.ingestion.documents import DocumentService
from app.llm.types import LLMRequest, ProviderResponse
from app.main import create_app
from app.pii.engine import PiiEngineUnavailableError
from app.pii.review_store import EphemeralReviewStore
from app.pii.rules import PiiEngines, PiiRuleConsole
from app.qa.service import QaService
from app.retrieval.config import RetrievalConfig
from app.retrieval.corpus import ingest_corpus
from app.retrieval.embedding import Segment
from app.retrieval.indexer import Indexer
from app.retrieval.keywords import KeywordTokenizer
from app.retrieval.search import HybridRetriever
from app.roi.console import RoiConsole
from app.roi.work import WorkTimes
from tests.helpers import CLAUDE, breaker, events, gateway, rows, set_policies, set_search
from tests.test_pii import FakeNer

PASSWORD = "correct-horse-battery"
TOKENIZER = KeywordTokenizer()

ACT = """제4조(임대차기간 등) ① 2년 미만으로 정한 임대차는 그 기간을 2년으로 본다.
② 임대차기간이 끝난 경우에도 임차인이 보증금을 반환받을 때까지는 임대차관계가 존속되는 것으로 본다.
제7조(차임 등의 증감청구권) ① 당사자는 약정한 차임이나 보증금의 증감을 청구할 수 있다.
「민법」 제628조 및 「민법」 제750조를 참고한다.
② 증액청구는 약정한 차임이나 보증금의 20분의 1의 금액을 초과하지 못한다.
"""
CIVIL = (
    "제628조(차임증감청구권) 임대물에 대한 공과부담의 증감이 있으면 차임의 증감을 청구할 수 있다.\n"
)

CONTRACT = """부동산 임대차 계약서
제1조(목적) 임대인 홍길동과 임차인 김철수는 아래 주택에 관하여 계약을 맺는다.
제2조(보증금) 보증금은 금 일억원으로 하고 계약과 동시에 지급한다.
특약사항
1. 반려동물은 사육하지 않기로 한다. 문의: 010-1234-5678
"""


class FakeEmbedder:
    """글자 두 개 묶음의 해시 벡터. 실제 모델 없이 순위 결합·저장 경로를 확인한다."""

    name = "fake"

    def embed_query(self, text: str) -> list[float]:
        vector = np.zeros(384)
        for a, b in zip(text, text[1:], strict=False):
            vector[int(hashlib.md5((a + b).encode()).hexdigest(), 16) % 384] += 1
        vector[0] += 1e-6
        return [float(x) for x in vector / np.linalg.norm(vector)]

    def embed_passage(self, text: str) -> list[Segment]:
        return [Segment(f"passage: {text}", 10, self.embed_query(text))]


class AnswerProvider:
    """프롬프트를 보고 답을 만드는 가짜 공급자."""

    is_live: ClassVar[bool] = False

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.respond: Callable[[str], Any] = lambda prompt: quote(prompt, "20분의 1의 금액을 초과")
        self.stop_reason = "end_turn"

    async def generate(self, req: LLMRequest, spec: Any, timeout_seconds: float) -> Any:
        prompt = req.messages[0].content
        self.prompts.append(prompt)
        body = self.respond(prompt)
        return ProviderResponse(
            text=body if isinstance(body, str) else json.dumps(body, ensure_ascii=False),
            stop_reason=self.stop_reason,
            input_tokens=10,
            output_tokens=10,
        )


def quote(prompt: str, span: str, claim: str = "주장") -> dict[str, Any]:
    """span 이 든 자료와 그 구절을 담은 가장 좁은 단위를 찾아 인용한다."""
    for source in re.findall(r"<source .*?</source>", prompt, re.DOTALL):
        body = re.search(r"<text>\n(.*?)\n</text>", source, re.DOTALL)
        if body and span in body[1]:
            units = re.search(r"<units>\n(.*?)\n</units>", source, re.DOTALL)
            assert units
            position = body[1].index(span)
            marks = [m for m in re.finditer(r"[①②③]", body[1]) if m.start() < position]
            wanted = f":제{len(marks)}항" if marks else ""
            unit = next(u for u in units[1].split("\n") if u.endswith(wanted))
            chunk = re.search(r'chunk_id="([^"]+)"', source)
            assert chunk
            return answer(claim, chunk[1], unit, span)
    raise AssertionError(f"프롬프트에 없는 구절: {span}")


def answer(claim: str, chunk_id: str, unit: str, span: str) -> dict[str, Any]:
    citation = {"chunk_id": chunk_id, "canonical_citation_id": unit, "quoted_span": span}
    return {
        "abstained": False,
        "abstain_reason": None,
        "conclusion_polarity": "affirmative",
        "answer_segments": [{"claim": claim, "citations": [citation]}],
    }


def write_corpus(directory: Path, act: str = ACT, effective: str = "2026-01-02") -> Path:
    documents = []
    for key, title, body, day in (
        ("act", "주택임대차보호법", act, effective),
        ("civil", "민법", CIVIL, "2026-03-17"),
    ):
        (directory / f"{key}.txt").write_text(body, encoding="utf-8")
        documents.append(
            {
                "doc_key": key,
                "doc_type": "statute",
                "title": title,
                "source": "시험",
                "effective_date": day,
                "version": "법률 제1호",
                "phase": 1,
                "path": f"{key}.txt",
                "sha256": hashlib.sha256(body.encode()).hexdigest(),
            }
        )
    (directory / "manifest.json").write_text(json.dumps({"documents": documents}), "utf-8")
    return directory


class Api:
    def __init__(self, app: Any, svc: Services, provider: AnswerProvider) -> None:
        self.app, self.svc, self.provider = app, svc, provider
        self.store: EphemeralReviewStore = svc.documents._store
        self.clients: list[httpx.AsyncClient] = []

    async def client(self, email: str | None = None) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app), base_url="http://127.0.0.1"
        )
        self.clients.append(client)
        if email:
            res = await client.post(
                "/api/auth/login", json={"email": f"{email}@example.com", "password": PASSWORD}
            )
            assert res.status_code == 200, res.text
        return client


@pytest.fixture
async def api(
    owner: AsyncEngine, runtime: AsyncEngine, console: AsyncEngine, tmp_path: Path
) -> AsyncIterator[Api]:
    await set_policies(owner)
    for name, role in (
        ("kim", "practitioner"),
        ("lee", "practitioner"),
        ("rev", "reviewer"),
        ("root", "admin"),
    ):
        await create_user(
            owner, email=f"{name}@example.com", name=name, role=role, password=PASSWORD
        )
    embedder = FakeEmbedder()
    indexer = Indexer(embedder, TOKENIZER)
    await ingest_corpus(owner, write_corpus(tmp_path), indexer)
    await set_search(owner, min_cosine=0.99)
    config = RetrievalConfig.load(REPO_ROOT / "config")
    provider = AnswerProvider()
    store = EphemeralReviewStore()
    retriever = HybridRetriever(config, embedder, TOKENIZER)
    llm = gateway(runtime, provider)
    eval_llm = gateway(console, provider)
    runners: Runners = {
        "answers": EvalRunner(console, QaService(console, retriever, eval_llm), CLAUDE, "live"),
        "drafts": DraftEvalRunner(
            console,
            retriever,
            indexer,
            eval_llm,
            {"main": CLAUDE, "light": CLAUDE},
            "live",
        ),
    }
    app = create_app()
    pii = PiiEngines(runtime, lambda: FakeNer("홍길동", "김철수"))
    svc = Services(
        settings=Settings(),
        engine=runtime,
        breaker=breaker(runtime),
        documents=DocumentService(runtime, store, indexer),
        drafts=DraftService(runtime, store),
        qa=QaService(runtime, retriever, llm),
        workflow=DraftWorkflowEngine(runtime, retriever, llm),
        evals=EvalConsole(console, runtime, REPO_ROOT / "evals"),
        configs=ConfigConsole(console, runners, REPO_ROOT / "evals", config.top_k),
        launcher=EvalLauncher(
            console,
            runners,
            breaker(console),
            REPO_ROOT / "evals",
            live=True,
        ),
        pii=pii,
        admin=AdminConsole(console, Settings().tz),
        admin_breaker=breaker(console),
        pii_rules=PiiRuleConsole(console, pii.model, REPO_ROOT / "evals"),
        work=WorkTimes(runtime),
        roi=RoiConsole(console, Settings().tz),
    )
    app.state.services = svc
    harness = Api(app, svc, provider)
    yield harness
    await svc.launcher.close()
    for client in harness.clients:
        await client.aclose()


async def upload(client: httpx.AsyncClient, name: str = "홍길동_계약서.txt") -> dict[str, Any]:
    res = await client.post("/api/documents/upload", files={"file": (name, CONTRACT.encode())})
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


async def confirm(
    client: httpx.AsyncClient, review: dict[str, Any], **overrides: Any
) -> httpx.Response:
    body = {
        "doc_type": "contract",
        "text_spans": review["text_spans"],
        "title_spans": review["title_spans"],
        **overrides,
    }
    return await client.post(f"/api/documents/{review['review_session_id']}/confirm", json=body)


# ── 인증 ─────────────────────────────────────────────────────────────────────


async def test_login_cookie_logout(api: Api, owner: AsyncEngine) -> None:
    client = await api.client()
    assert (await client.get("/api/auth/me")).status_code == 401
    bad = await client.post(
        "/api/auth/login", json={"email": "kim@example.com", "password": "wrong-password"}
    )
    missing = await client.post(
        "/api/auth/login", json={"email": "none@example.com", "password": "wrong-password"}
    )
    assert bad.status_code == missing.status_code == 401
    assert bad.json() == missing.json()

    res = await client.post(
        "/api/auth/login", json={"email": "KIM@example.com", "password": PASSWORD}
    )
    cookie = res.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie
    assert (await client.get("/api/auth/me")).json()["role"] == "practitioner"
    token = client.cookies[SESSION_COOKIE]
    stored = await rows(owner, "SELECT token_sha256 FROM user_sessions")
    assert token not in str(stored)
    assert (await rows(owner, "SELECT password_hash FROM users WHERE is_active"))[0][
        "password_hash"
    ].startswith("$argon2id$")

    assert (await client.post("/api/auth/logout")).status_code == 204
    client.cookies.set(SESSION_COOKIE, token)
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_deactivated_or_expired_session_is_rejected(api: Api, owner: AsyncEngine) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    async with owner.begin() as conn:
        await conn.execute(text("UPDATE users SET is_active=false WHERE name='kim'"))
        await conn.execute(
            text(
                "UPDATE user_sessions SET expires_at=now() - interval '1 second' "
                "WHERE user_id=(SELECT id FROM users WHERE name='lee')"
            )
        )
    assert (await kim.get("/api/auth/me")).status_code == 401
    assert (await lee.get("/api/auth/me")).status_code == 401


async def test_every_route_but_login_requires_authentication(api: Api) -> None:
    client = await api.client()
    some = uuid.uuid4()
    for method, path in (
        ("GET", "/api/auth/me"),
        ("POST", "/api/documents/upload"),
        ("POST", f"/api/documents/{some}/confirm"),
        ("GET", "/api/documents"),
        ("GET", f"/api/documents/{some}"),
        ("POST", "/api/qa/check-pii"),
        ("POST", "/api/qa/ask"),
        ("GET", "/api/budget/status"),
    ):
        assert (await client.request(method, path)).status_code == 401, path


async def test_admin_cannot_upload_or_ask(api: Api) -> None:
    admin = await api.client("root")
    files = {"file": ("a.txt", b"x")}
    assert (await admin.post("/api/documents/upload", files=files)).status_code == 403
    assert (await admin.post("/api/qa/ask", json={"question": "질문입니다"})).status_code == 403
    assert (await admin.get("/api/budget/status")).status_code == 200


# ── 문서 ─────────────────────────────────────────────────────────────────────


async def test_upload_review_confirm_stores_only_masked(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    review = await upload(kim)
    assert review["title"] == "홍길동 계약서"
    assert await rows(owner, "SELECT 1 FROM documents WHERE NOT is_public_corpus") == []

    res = await confirm(kim, review)
    assert res.status_code == 201, res.text
    document_id = res.json()["document_id"]
    assert api.store._sessions == {}  # 원본 폐기
    assert (await confirm(kim, review)).status_code == 404

    # 어느 테이블에도 원본 개인정보가 남지 않는다.
    async with owner.connect() as conn:
        tables = (
            await conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname='public'"))
        ).scalars()
        for table in tables:
            dump = str((await conn.execute(text(f'SELECT t::text FROM "{table}" t'))).all())
            for secret in ("홍길동", "김철수", "010-1234-5678"):
                assert secret not in dump, table

    body = (await kim.get(f"/api/documents/{document_id}")).json()
    assert body["title"] == "[인물A] 계약서"
    for unit in body["citation_units"]:
        assert body["text"][unit["char_start"] : unit["char_end"]].strip()
    articles = {u["article_no"] for u in body["citation_units"]}
    assert articles >= {"제1조", "제2조", "특약1"}
    assert {
        "token": "[연락처1]",
        "hint": "1. 반려동물은 사육하지 않기로 한다. 문의: [연락처1]",
    } in (body["pseudonym_hints"])
    logged = await events(owner)
    assert logged[-2:] == ["DOCUMENT_UPLOADED", "PII_REVIEW_COMPLETED_ORIGINAL_PURGED"]


async def test_confirm_rejects_leftover_number_and_keeps_original(
    api: Api, owner: AsyncEngine
) -> None:
    kim = await api.client("kim")
    review = await upload(kim)
    names_only = [s for s in review["text_spans"] if s["kind"] == "인물"]
    res = await confirm(kim, review, text_spans=names_only)
    assert (res.status_code, res.json()["code"]) == (422, "UNMASKED_PII")
    assert "010" not in res.text
    assert await rows(owner, "SELECT 1 FROM documents WHERE NOT is_public_corpus") == []
    assert (await confirm(kim, review)).status_code == 201  # 고쳐서 다시 확정할 수 있다


async def test_review_belongs_to_uploader(api: Api) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    review = await upload(kim)
    assert (await confirm(lee, review)).status_code == 404
    assert (await confirm(kim, review)).status_code == 201


async def test_private_document_access(api: Api, owner: AsyncEngine) -> None:
    kim, lee = await api.client("kim"), await api.client("lee")
    rev, root = await api.client("rev"), await api.client("root")
    document_id = (await confirm(kim, await upload(kim))).json()["document_id"]
    path = f"/api/documents/{document_id}"
    assert (await kim.get(path)).status_code == 200
    assert (await lee.get(path)).status_code == (await rev.get(path)).status_code == 403
    assert "ADMIN_UPLOADED_DOC_VIEWED" not in await events(owner)
    assert (await root.get(path)).status_code == 200
    assert (await events(owner))[-1] == "ADMIN_UPLOADED_DOC_VIEWED"

    async def ids(client: httpx.AsyncClient) -> set[str]:
        return {d["id"] for d in (await client.get("/api/documents")).json()}

    assert document_id in await ids(kim) and document_id in await ids(root)
    assert document_id not in await ids(lee) and document_id not in await ids(rev)
    ask = {"question": "반려동물 사육 특약이 있나요", "document_ids": [document_id]}
    assert (await lee.post("/api/qa/ask", json=ask)).status_code == 403
    assert api.provider.prompts == []


async def test_upload_limits_and_formats(api: Api) -> None:
    kim = await api.client("kim")
    hwp = await kim.post("/api/documents/upload", files={"file": ("a.hwp", b"x")})
    assert hwp.status_code == 415
    big = await kim.post("/api/documents/upload", files={"file": ("a.txt", b"a" * 21_000_000)})
    assert big.status_code == 413
    assert (await kim.post("/api/documents/upload", data={"file": "x"})).status_code == 400


async def test_upload_blocked_without_pii_model(api: Api) -> None:
    def broken() -> Any:
        raise PiiEngineUnavailableError("모델 없음")

    object.__setattr__(api.svc, "pii", PiiEngines(api.svc.engine, broken))
    kim = await api.client("kim")
    res = await kim.post("/api/documents/upload", files={"file": ("a.txt", CONTRACT.encode())})
    assert (res.status_code, res.json()["code"]) == (503, "PII_ENGINE_UNAVAILABLE")
    assert (await kim.post("/api/qa/ask", json={"question": "보증금 증액 한도"})).status_code == 503


async def test_expired_review_is_purged_with_audit(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    review = await upload(kim)
    api.store._sessions[uuid.UUID(review["review_session_id"])].expires_at = 0
    assert (await confirm(kim, review)).status_code == 404
    assert await api.svc.documents.purge_expired() == 1
    assert api.store._sessions == {}
    assert (await events(owner))[-1] == "PII_TEMP_EXPIRED_PURGED"


# ── 질의응답 ─────────────────────────────────────────────────────────────────


async def test_ask_returns_verified_citation(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    res = await kim.post("/api/qa/ask", json={"question": "보증금 증액 한도는 얼마인가요?"})
    assert res.status_code == 200, res.text
    body = res.json()
    citation = body["answer"]["claims"][0]["citations"][0]
    assert citation["canonical_citation_id"] == "statute:act:2026-01-02:제7조:제2항"
    document = (await kim.get(f"/api/documents/{citation['document_id']}")).json()
    span = document["text"][citation["char_start"] : citation["char_end"]]
    assert span == citation["quoted_text"] == "20분의 1의 금액을 초과"
    assert [s["title"] for s in body["sources"]] == ["주택임대차보호법"]

    stored = (await rows(owner, "SELECT * FROM qa_messages"))[0]
    assert stored["answer_segments"][0]["status"] == "verified"
    assert (await events(owner))[-1] == "QA_GENERATED"
    ledger = await rows(owner, "SELECT purpose, user_id FROM token_usage_ledger")
    assert ledger[0]["purpose"] == "qa" and ledger[0]["user_id"] is not None

    again = await kim.post(
        "/api/qa/ask",
        json={"question": "보증금 증액 한도는 얼마인가요?", "session_id": body["session_id"]},
    )
    assert again.json()["answered_by"] == "cache"
    assert again.json()["session_id"] == body["session_id"]
    lee = await api.client("lee")
    other = {"question": "보증금 증액 한도", "session_id": body["session_id"]}
    assert (await lee.post("/api/qa/ask", json=other)).status_code == 404


async def test_fabricated_quote_is_not_exposed(api: Api, owner: AsyncEngine) -> None:
    def fabricate(prompt: str) -> dict[str, Any]:
        good = quote(prompt, "20분의 1의 금액을 초과", "맞는 주장")
        cite = good["answer_segments"][0]["citations"][0]
        fake = {**cite, "quoted_span": "10분의 1의 금액을 초과하지"}
        good["answer_segments"].append({"claim": "지어낸 주장", "citations": [fake]})
        return good

    api.provider.respond = fabricate
    kim = await api.client("kim")
    body = (await kim.post("/api/qa/ask", json={"question": "보증금 증액 한도"})).json()["answer"]
    assert [c["claim"] for c in body["claims"]] == ["맞는 주장"]
    assert body["unverified_claims"] == ["지어낸 주장"]
    assert body["rejected_citations"][0]["reason"] == "SPAN_MISMATCH"

    api.provider.respond = lambda p: answer("x", str(uuid.uuid4()), "statute:x:제1조", "없는 구절")
    body = (await kim.post("/api/qa/ask", json={"question": "차임 증액 한도"})).json()["answer"]
    assert (body["abstained"], body["abstain_reason"]) == (True, "CITATION_VERIFICATION_FAILED")
    assert (await events(owner))[-1] == "QA_ABSTAINED"


async def test_unrelated_question_abstains_without_llm(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    body = (await kim.post("/api/qa/ask", json={"question": "김치찌개 맛있게 끓이는 비법"})).json()
    assert body["answer"]["abstain_reason"] == "LOW_RETRIEVAL_CONFIDENCE"
    assert body["answered_by"] == "none"
    assert api.provider.prompts == []
    assert await rows(owner, "SELECT 1 FROM token_reservations") == []


@pytest.mark.parametrize(
    ("text_out", "stop", "reason"),
    [
        ("{", "end_turn", "LLM_RESPONSE_INVALID"),
        ("{}", "max_tokens", "LLM_RESPONSE_INCOMPLETE"),
        ("", "refusal", "LLM_RESPONSE_INCOMPLETE"),
    ],
)
async def test_broken_llm_response_abstains(
    api: Api, text_out: str, stop: str, reason: str
) -> None:
    api.provider.respond, api.provider.stop_reason = lambda _: text_out, stop
    kim = await api.client("kim")
    body = (await kim.post("/api/qa/ask", json={"question": "보증금 증액 한도"})).json()
    assert body["answer"]["abstain_reason"] == reason


async def test_question_with_pii_needs_confirmation(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    question = "홍길동이 보증금 증액을 요구합니다. 한도는?"
    blocked = await kim.post("/api/qa/ask", json={"question": question})
    assert (blocked.status_code, blocked.json()["code"]) == (409, "PII_CONFIRMATION_REQUIRED")
    assert "홍길동" not in blocked.text and api.provider.prompts == []

    spans = (await kim.post("/api/qa/check-pii", json={"question": question})).json()["spans"]
    res = await kim.post("/api/qa/ask", json={"question": question, "pii_spans": spans})
    assert res.json()["question_masked"].startswith("[질문:인물A]이 보증금")
    assert "홍길동" not in api.provider.prompts[0]
    assert "홍길동" not in str(await rows(owner, "SELECT * FROM qa_messages"))


@pytest.mark.parametrize("topic", ["보증금 증액 한도", "오늘 서울 날씨"])
async def test_unmasked_number_is_refused_before_any_storage(
    api: Api, owner: AsyncEngine, topic: str
) -> None:
    """LLM 을 부르지 않는 보류 경로는 게이트웨이 검사도 거치지 않는다."""
    kim = await api.client("kim")
    question = f"{topic} 900101-1234567 010-1234-5678 hong@example.com"
    res = await kim.post("/api/qa/ask", json={"question": question, "pii_spans": []})
    assert (res.status_code, res.json()["code"]) == (422, "UNMASKED_PII")
    assert "010" not in res.text
    assert await rows(owner, "SELECT 1 FROM qa_messages") == []
    assert api.provider.prompts == []


@pytest.mark.parametrize("separator", ["", "\u200b"])
async def test_decomposed_hangul_does_not_hide_names(
    api: Api, owner: AsyncEngine, separator: str
) -> None:
    def disguise(text_in: str) -> str:
        return separator.join(unicodedata.normalize("NFD", text_in))

    kim = await api.client("kim")
    review = await upload(kim, disguise("홍길동 계약서") + ".txt")
    assert review["title"] == "홍길동 계약서"
    assert [s["kind"] for s in review["title_spans"]] == ["인물"]

    raw = disguise("홍길동이 보증금 증액을 요구합니다")
    assert (await kim.post("/api/qa/ask", json={"question": raw})).status_code == 409
    checked = (await kim.post("/api/qa/check-pii", json={"question": raw})).json()
    span = checked["spans"][0]
    assert checked["question"][span["start"] : span["end"]] == "홍길동"
    res = await kim.post("/api/qa/ask", json={"question": raw, "pii_spans": checked["spans"]})
    assert res.json()["question_masked"] == "[질문:인물A]이 보증금 증액을 요구합니다"


async def test_meaningless_question_abstains_without_llm(api: Api, owner: AsyncEngine) -> None:
    await set_search(owner, min_cosine=0.0)
    kim = await api.client("kim")
    for question in ("???", "경우", "[인물A]"):
        body = (await kim.post("/api/qa/ask", json={"question": question})).json()
        assert body["answer"]["abstain_reason"] == "LOW_RETRIEVAL_CONFIDENCE"
    assert api.provider.prompts == []


async def test_private_document_only_searched_when_selected(api: Api) -> None:
    kim = await api.client("kim")
    document_id = (await confirm(kim, await upload(kim))).json()["document_id"]
    api.provider.respond = lambda _: {
        "abstained": True,
        "abstain_reason": "근거 없음",
        "conclusion_polarity": "not_applicable",
        "answer_segments": [],
    }
    ask = {"question": "반려동물 보증금 임대차 계약"}
    await kim.post("/api/qa/ask", json=ask)
    assert "반려동물은 사육하지" not in api.provider.prompts[0]
    await kim.post("/api/qa/ask", json={**ask, "document_ids": [document_id]})
    assert "반려동물은 사육하지" in api.provider.prompts[1]
    assert "홍길동" not in api.provider.prompts[1]


async def test_budget_stop_reports_details(api: Api, owner: AsyncEngine) -> None:
    await set_policies(owner, daily=100)
    kim = await api.client("kim")
    res = await kim.post("/api/qa/ask", json={"question": "보증금 증액 한도"})
    assert res.status_code >= 400
    assert res.json()["report"]["exceeded_scope"] == "daily"
    assert await rows(owner, "SELECT 1 FROM qa_messages") == []


async def test_validation_error_does_not_echo_input(api: Api) -> None:
    kim = await api.client("kim")
    res = await kim.post("/api/qa/ask", json={"question": "홍길동 " * 900})
    assert res.status_code == 422 and "홍길동" not in res.text


# ── 코퍼스 적재와 권한 ───────────────────────────────────────────────────────


async def test_reingest_and_new_version(api: Api, owner: AsyncEngine, tmp_path: Path) -> None:
    indexer = Indexer(FakeEmbedder(), TOKENIZER)
    before = await rows(owner, "SELECT id FROM document_chunks ORDER BY id")
    assert await ingest_corpus(owner, tmp_path, indexer) == []
    assert await ingest_corpus(owner, tmp_path, indexer, force=True) == ["act", "civil"]
    assert await rows(owner, "SELECT id FROM document_chunks ORDER BY id") == before

    write_corpus(tmp_path, ACT.replace("20분의 1", "10분의 1"), "2027-01-01")
    assert await ingest_corpus(owner, tmp_path, indexer) == ["act"]
    kim = await api.client("kim")
    listed = (await kim.get("/api/documents")).json()
    assert [d["effective_date"] for d in listed if d["doc_key"] == "act"] == ["2027-01-01"]
    api.provider.respond = lambda p: quote(p, "10분의 1의 금액을 초과")
    await kim.post("/api/qa/ask", json={"question": "보증금 증액 한도"})
    assert "20분의 1" not in api.provider.prompts[0]


async def test_reingest_keeps_ids_that_past_answers_point_to(
    api: Api, owner: AsyncEngine, tmp_path: Path
) -> None:
    before = await rows(owner, "SELECT id FROM documents ORDER BY id")
    await ingest_corpus(owner, tmp_path, Indexer(FakeEmbedder(), TOKENIZER), force=True)
    assert await rows(owner, "SELECT id FROM documents ORDER BY id") == before


async def test_changed_corpus_file_is_refused(owner: AsyncEngine, tmp_path: Path) -> None:
    write_corpus(tmp_path)
    (tmp_path / "act.txt").write_text(ACT + "제99조(조작) 바뀐 내용입니다.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="해시"):
        await ingest_corpus(owner, tmp_path, Indexer(FakeEmbedder(), TOKENIZER))


async def test_excerpted_law_reference_is_marked(api: Api, owner: AsyncEngine) -> None:
    refs = await rows(owner, "SELECT jsonb_array_elements(cross_references) r FROM document_chunks")
    known = {r["r"]["ref"]: r["r"]["in_corpus"] for r in refs}
    assert known["「민법」 제628조"] is True
    assert known["「민법」 제750조"] is False  # 민법은 일부만 실려 있다


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO documents (id, doc_key, doc_type, title, source, version, masked_text, "
        "file_sha256, is_public_corpus) VALUES (gen_random_uuid(), 'x', 'statute', 't', 's', '1', "
        "'x', repeat('0', 64), true)",
        "UPDATE documents SET masked_text='x'",
        "DELETE FROM documents",
        "UPDATE citation_units SET content='x'",
        "DELETE FROM qa_messages",
        "UPDATE users SET role='admin'",
    ],
)
async def test_runtime_account_cannot_tamper(api: Api, statement: str) -> None:
    with pytest.raises(ProgrammingError, match="permission denied"):
        async with api.svc.engine.begin() as conn:
            await conn.execute(text(statement))


async def test_runtime_account_cannot_add_to_public_corpus(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    mine = (await confirm(kim, await upload(kim))).json()["document_id"]
    copies = {
        "document_chunks": "id",
        "citation_units": "id",
        "embedding_segments": "id",
        "chunk_citation_units": "",
    }
    for table, key in copies.items():
        columns = [
            r["column_name"]
            for r in await rows(
                owner,
                "SELECT column_name FROM information_schema.columns "
                f"WHERE table_schema='public' AND table_name='{table}' ORDER BY ordinal_position",
            )
        ]
        chosen = ", ".join("gen_random_uuid()" if c == key else c for c in columns)
        public = {
            "document_chunks": "document_id <> :mine",
            "citation_units": "document_id <> :mine",
        }.get(table, "chunk_id IN (SELECT id FROM document_chunks WHERE document_id <> :mine)")
        with pytest.raises(ProgrammingError, match="row-level security"):
            async with api.svc.engine.begin() as conn:
                await conn.execute(
                    text(
                        f"INSERT INTO {table} ({', '.join(columns)}) "
                        f"SELECT {chosen} FROM {table} WHERE {public} LIMIT 1"
                    ),
                    {"mine": mine},
                )


async def test_concurrent_confirm_stores_once(api: Api, owner: AsyncEngine) -> None:
    kim = await api.client("kim")
    review = await upload(kim)
    results = await asyncio.gather(confirm(kim, review), confirm(kim, review))
    assert sorted(r.status_code for r in results)[0] == 201
    assert len(await rows(owner, "SELECT 1 FROM documents WHERE NOT is_public_corpus")) == 1


async def test_precedent_date_can_be_corrected(
    api: Api, owner: AsyncEngine, tmp_path: Path
) -> None:
    """판례 id 에는 선고일이 없다. 선고일 오기를 고쳐 다시 넣어도 같은 문서로 바뀐다."""
    body = "사건 [판결]\n【판시사항】\n쟁점\n【판결요지】\n임대인이 증명하여야 한다.\n"
    (tmp_path / "p.txt").write_text(body, "utf-8")
    for day in ("2023-01-02", "2023-01-03"):
        entry = {
            "doc_key": "대법원:2022다1",
            "doc_type": "precedent",
            "title": "대법원 2022다1 판결",
            "source": "시험",
            "effective_date": day,
            "version": day,
            "phase": 2,
            "path": "p.txt",
            "sha256": hashlib.sha256(body.encode()).hexdigest(),
        }
        (tmp_path / "manifest.json").write_text(json.dumps({"documents": [entry]}), "utf-8")
        await ingest_corpus(owner, tmp_path, Indexer(FakeEmbedder(), TOKENIZER))
    stored = await rows(
        owner, "SELECT version, superseded_at FROM documents WHERE doc_type = 'precedent'"
    )
    assert stored == [{"version": "2023-01-03", "superseded_at": None}]
