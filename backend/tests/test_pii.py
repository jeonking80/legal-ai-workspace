from __future__ import annotations

import asyncio
import time
import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from app.pii import benchmark
from app.pii.engine import (
    InvalidPiiRuleError,
    InvalidPiiSpanError,
    NerConfig,
    PiiEngine,
    PiiEngineUnavailableError,
    PiiKind,
    PiiRules,
    PiiSpan,
    _covers,
    load_ner,
    mask,
)
from app.pii.patterns import scan_kinds
from app.pii.review_store import (
    EphemeralReviewStore,
    ReviewInProgressError,
    ReviewSession,
    ReviewSessionNotFoundError,
    ReviewStoreFullError,
)
from app.pii.rules import PiiRuleConsole, PiiRulesRejectedError
from tests.helpers import FIRST_PII

ROOT = Path(__file__).parents[2]
MODEL = ROOT / "config/pii_model.yaml"
RULES = PiiRules.build(**FIRST_PII)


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
    return PiiEngine(FakeNer(*names), RULES)


def masked(text: str, *names: str) -> str:
    return mask(text, engine(*names).detect(text)).text


def test_fail_closed_without_or_with_tampered_model(tmp_path: Path) -> None:
    with pytest.raises(PiiEngineUnavailableError):
        load_ner(MODEL, tmp_path)
    ner = NerConfig.load(MODEL)
    for name in ner.files:
        target = ner.directory(tmp_path) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"tampered")
    with pytest.raises(PiiEngineUnavailableError):
        load_ner(MODEL, tmp_path)

    class Broken:
        def find(self, text: str) -> list[PiiSpan]:
            raise RuntimeError("홍길동")

    with pytest.raises(PiiEngineUnavailableError) as e:
        PiiEngine(Broken(), RULES).detect("글")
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


@pytest.mark.parametrize("date", ["(1990.11.22)", " (1987.04.15)", "(1982-08-09)"])
def test_birth_date_after_ner_only_name(date: str) -> None:
    text = f"봉하진{date}은 계약했다"
    assert "19" not in masked(text, "봉하진")
    assert masked("계약일(2023.05.01) 기준", "계약일") == "계약일(2023.05.01) 기준"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("신한은행 110 000 654321", "신한은행 [계좌1]"),
        ("연락처 0505-000-1234", "연락처 [연락처1]"),
        ("0507 1342 8899로 전화", "[연락처1]로 전화"),
        ("은행 2024 05 01 이체", None),
        ("은행 잔액 1 300 000 000원", None),
    ],
)
def test_number_rules_match_final_guard(text: str, expected: str | None) -> None:
    """업로드 마스킹과 LLM 전송 직전 차단이 같은 것을 잡아야 한다."""
    assert masked(text) == (expected or text)
    assert bool(scan_kinds(text)) is (expected is not None)


def test_partial_and_sealed_names() -> None:
    assert masked("그날 명소희를 만났다", "희") == "그날 [인물A]를 만났다"
    assert masked("영수함 (탁은별 인) 탁은별", "탁은별 인") == "영수함 ([인물A] 인) [인물A]"


def test_real_name_ending_with_legal_term_is_kept() -> None:
    assert masked("성명: 김현재") == "성명: [인물A]"
    assert masked("차임을 지급한다", "차임") == "차임을 지급한다"


def test_benchmark_numeric_and_address_rules() -> None:
    """NER 없이도 번호·주소 규칙만으로 지켜야 하는 부분."""
    # 규칙에 없는 성씨 뒤의 생년월일은 이름을 모델이 찾아야 하므로 그 이름만 넣어 준다.
    names = engine("나윤서", "봉하진", "태민기")
    score = benchmark.run(names, ROOT / "evals/pii_benchmark.json")
    assert sum(score.expected.values()) >= 100
    assert [m for m in score.missed if " 인물:" not in m] == []
    assert score.false_positives == []


# ── 실제 NER 모델 ────────────────────────────────────────────────────────────

MODELS = ROOT / "models"


@pytest.fixture(scope="module")
def real_engine() -> PiiEngine:
    if not NerConfig.load(MODEL).directory(MODELS).exists():
        pytest.skip("NER 모델 없음: `uv run python -m app.core.model_files` 를 먼저 실행하세요")
    return PiiEngine(load_ner(MODEL, MODELS), RULES)


def test_benchmark_meets_prd_targets(real_engine: PiiEngine) -> None:
    score = benchmark.run(real_engine, ROOT / "evals/pii_benchmark.json")
    assert score.recall >= 0.98, score.missed
    assert score.kind_recall >= 0.98
    assert score.precision >= 0.90, score.false_positives


@pytest.mark.parametrize("filler", ["-1" * 140, "계약 내용을 확인하였다 " * 100])
def test_names_at_the_end_of_long_text_are_found(real_engine: PiiEngine, filler: str) -> None:
    """토크나이저 배포 파일의 기본 절단(256토큰)과 창 분할이 뒷부분을 버리지 않아야 한다."""
    text = f"{filler} 임차인 봉하진은 승낙하였다."
    assert "봉하진" not in mask(text, real_engine.detect(text)).text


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


def test_single_syllable_model_hit_is_ignored() -> None:
    assert engine("차").detect("차임 2기를 연체한 경우") == []
    assert masked("임차인 김민의 보증금", "민") == "임차인 [인물A]의 보증금"


@pytest.mark.parametrize("pattern", [r"(a)\1", r"(?=가)", "(", "a{2000}"])
def test_rules_accept_only_linear_time_syntax(pattern: str) -> None:
    with pytest.raises(InvalidPiiRuleError, match="쓸 수 없는 식"):
        PiiRules.build([pattern], [])


def test_slow_rule_gives_up_and_masks_more(monkeypatch: pytest.MonkeyPatch) -> None:
    """찾을 때마다 글 끝까지 읽는 식도 정한 시간 안에 끝나고, 못 찾은 예외는 가린 채로 둔다."""
    monkeypatch.setattr("app.pii.engine.ALLOW_SECONDS", 0.05)
    rules = PiiRules.build([r"가([^x]*x)?"], [])
    text = "가" * 60_000
    started = time.monotonic()
    found = rules.allowed(text)
    assert time.monotonic() - started < 2 and 0 < len(found) < len(text)


def test_empty_matches_are_refused_or_ignored() -> None:
    """빈 구간은 아무것도 빼지 못하면서 글자 수만큼 쌓인다."""
    for pattern in (r"\d*원?", "z?0?"):
        with pytest.raises(InvalidPiiRuleError, match="빈 글"):
            PiiRules.build([pattern], [])
    # 빈 글에는 안 걸려도 글 안에서 빈 구간만 찾는 식
    assert PiiRules.build([r"\b"], []).allowed("a b " * 100) == []


def test_time_limit_holds_between_patterns(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.pii.engine.ALLOW_SECONDS", -1.0)
    assert PiiRules.build(["없음", "가"], []).allowed("가") == []


def test_exception_must_cover_the_whole_candidate() -> None:
    """맞닿은 두 예외에 걸친 후보는 빼지 않는다."""
    covers = _covers([(4, 6), (0, 10), (12, 15), (15, 20)])
    assert [covers(*s) for s in ((5, 9), (0, 10), (12, 15), (13, 18), (9, 11), (25, 26))] == [
        True, True, True, False, False, False,
    ]  # fmt: skip
    assert not _covers([])(0, 1)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda p, w: (p, [*w, "서민"]), None),
        (lambda p, w: ([*p, r"[가-힣]{2,4}"], w), "기준에 못 미칩니다"),
    ],
)
def test_gate_with_the_real_model(real_engine: PiiEngine, change: Any, message: Any) -> None:
    console = PiiRuleConsole(cast(Any, None), lambda: real_engine._ner, ROOT / "evals")
    rules = PiiRules.build(*change(FIRST_PII["allow_patterns"], FIRST_PII["not_person"]))
    if message is None:
        assert console._check(RULES, rules)["recall"] >= 0.98
    else:
        with pytest.raises(PiiRulesRejectedError, match=message):
            console._check(RULES, rules)
