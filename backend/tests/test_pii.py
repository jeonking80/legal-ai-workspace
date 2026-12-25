from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pytest

from app.pii import benchmark
from app.pii.engine import (
    InvalidPiiSpanError,
    PiiEngine,
    PiiEngineUnavailableError,
    PiiKind,
    PiiRules,
    PiiSpan,
    mask,
)
from app.pii.review_store import (
    EphemeralReviewStore,
    ReviewInProgressError,
    ReviewSession,
    ReviewSessionNotFoundError,
    ReviewStoreFullError,
)

ROOT = Path(__file__).parents[2]
RULES = ROOT / "config/pii_rules.yaml"


class FakeNer:
    def __init__(self, *names: str) -> None:
        self.names = names

    def find(self, text: str) -> list[PiiSpan]:
        return [
            PiiSpan(text.index(n), text.index(n) + len(n), PiiKind.PERSON)
            for n in self.names
            if n in text
        ]


def engine(*names: str) -> PiiEngine:
    return PiiEngine(FakeNer(*names), PiiRules.load(RULES))


def masked(text: str, *names: str) -> str:
    return mask(text, engine(*names).detect(text)).text


def test_fail_closed_without_ner() -> None:
    with pytest.raises(PiiEngineUnavailableError):
        PiiEngine.from_config(RULES)

    class Broken:
        def find(self, text: str) -> list[PiiSpan]:
            raise RuntimeError("홍길동")

    with pytest.raises(PiiEngineUnavailableError) as e:
        PiiEngine(Broken(), PiiRules.load(RULES)).detect("글")
    assert "홍길동" not in str(e.value)


def test_same_person_gets_same_token() -> None:
    text = "홍길동(1985.03.12)은 김서연에게, 홍길동은 010-0000-1234로. 연락처 010 0000 1234"
    assert masked(text, "김서연") == (
        "[인물A]([식별번호1])은 [인물B]에게, [인물A]은 [연락처1]로. 연락처 [연락처1]"
    )


@pytest.mark.parametrize(
    "text",
    [
        "제6조의3 제1항, 2020다12345 판결, 2024. 3. 2. 전입신고",
        "계약일(2023.05.01) 기준, 전입신고(2024.01.02)",
        "보증금 300,000,000원과 차임 1,200,000원",
        "앞으로 2년간 별도로 3회",
    ],
)
def test_legal_text_is_untouched(text: str) -> None:
    assert masked(text) == text


def test_ner_hit_on_legal_term_is_dropped_but_birth_date_is_not() -> None:
    assert masked("서울중앙지방법원 판결", "서울중앙지방법원") == "서울중앙지방법원 판결"
    assert masked("출생 1985년 3월 12일") == "출생 [식별번호1]"


def test_existing_tokens_do_not_collide() -> None:
    assert masked("[인물A]와 성명: 홍길동") == "[인물A]와 성명: [인물B]"


def test_person_token_after_z() -> None:
    text = " ".join(f"{chr(0xAC00 + i)}가" for i in range(28))
    spans = [PiiSpan(i * 3, i * 3 + 2, PiiKind.PERSON) for i in range(28)]
    assert mask(text, spans).text.split()[25:] == ["[인물Z]", "[인물AA]", "[인물AB]"]


@pytest.mark.parametrize("spans", [[(0, 9)], [(-1, 1)], [(1, 1)], [(0, 2), (1, 3)]])
def test_user_spans_are_validated(spans: list[tuple[int, int]]) -> None:
    with pytest.raises(InvalidPiiSpanError):
        mask("가나다라", [PiiSpan(*s, PiiKind.PERSON) for s in spans])


def test_benchmark_numeric_and_address_rules() -> None:
    """이름(인물)은 NER 모델 확정 뒤 전체 98%/90% 기준으로 함께 검사한다."""
    score = benchmark.run(engine(), ROOT / "evals/pii_benchmark.json")
    assert sum(score.expected.values()) >= 100
    assert [m for m in score.missed if " 인물:" not in m] == []
    assert score.false_positives == []


# ── 임시 보관소 ──────────────────────────────────────────────────────────────

OWNER = uuid.uuid4()


class Clock:
    now = 0.0

    def __call__(self) -> float:
        return self.now


def _create(store: EphemeralReviewStore) -> ReviewSession:
    return store.create(
        OWNER, text="홍길동 원문", title="홍길동.pdf", text_spans=[], title_spans=[]
    )


def test_store_access_expiry_and_repr() -> None:
    clock = Clock()
    store = EphemeralReviewStore(ttl_seconds=10, max_sessions=1, clock=clock)
    session = _create(store)
    assert "홍길동" not in repr(session)
    with pytest.raises(ReviewSessionNotFoundError):
        store.get(session.id, uuid.uuid4())
    with pytest.raises(ReviewStoreFullError):
        _create(store)
    clock.now = 10
    with pytest.raises(ReviewSessionNotFoundError):
        store.get(session.id, OWNER)
    assert store.purge() == [session.id] and store.purge() == []


async def test_original_survives_failed_commit_and_is_deleted_after_success() -> None:
    store = EphemeralReviewStore()
    session = _create(store)

    async def fail(_: ReviewSession) -> None:
        raise RuntimeError("db down")

    async def commit(s: ReviewSession) -> str:
        assert store.get(s.id, OWNER) is s  # 커밋이 끝나기 전에는 원본이 남아 있다
        return "ok"

    with pytest.raises(RuntimeError):
        await store.finalize(session.id, OWNER, fail)
    assert await store.finalize(session.id, OWNER, commit) == "ok"
    with pytest.raises(ReviewSessionNotFoundError):
        store.get(session.id, OWNER)


async def test_double_finalize_and_purge_during_commit() -> None:
    clock = Clock()
    store = EphemeralReviewStore(ttl_seconds=10, clock=clock)
    session = _create(store)
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(_: ReviewSession) -> None:
        started.set()
        await release.wait()

    task = asyncio.create_task(store.finalize(session.id, OWNER, slow))
    await started.wait()
    with pytest.raises(ReviewInProgressError):
        await store.finalize(session.id, OWNER, slow)
    clock.now = 11
    assert store.purge() == []
    release.set()
    await task
    assert store.purge() == []


async def test_failed_delete_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    store = EphemeralReviewStore()
    session = _create(store)

    async def commit(_: ReviewSession) -> None: ...

    def boom(_: uuid.UUID) -> None:
        raise OSError

    with monkeypatch.context() as m:
        m.setattr(store, "delete", boom)
        await store.finalize(session.id, OWNER, commit)
        assert store.purge() == []
    assert session.purge_pending
    with pytest.raises(ReviewSessionNotFoundError):
        store.get(session.id, OWNER)
    store.purge()
    assert store._sessions == {}
