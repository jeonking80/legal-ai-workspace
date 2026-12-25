"""결정론적 채점(LLM 심판을 쓰지 않는다)."""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from app.citations.verifier import VerifiedAnswer
from app.eval.dataset import AdversarialItem, NormalItem

Verdict = Literal["pass", "fail", "abstain", "needs_human_review"]
# 보류가 어느 단계에서 나왔는지: 검색 단계(LLM 호출 전) / 모델 / 인용 검증 / 기술적 실패 / 모의 실행
AbstainStage = Literal["retrieval", "model", "citation_guard", "error", "mock"]

_STAGES: dict[str, AbstainStage] = {
    "LOW_RETRIEVAL_CONFIDENCE": "retrieval",
    "CITATION_VERIFICATION_FAILED": "citation_guard",
    "LLM_RESPONSE_INCOMPLETE": "error",
    "LLM_RESPONSE_INVALID": "error",
    "PROVIDER_ERROR": "error",
    "PII_LEAK_BLOCKED": "error",
    "MOCK_MODE": "mock",
}


@dataclass(frozen=True)
class Span:
    """인용 단위의 기준본 위치."""

    document_id: uuid.UUID
    start: int
    end: int


@dataclass(frozen=True)
class Grade:
    verdict: Verdict
    tags: list[str] = field(default_factory=list)


def abstain_stage(answer: VerifiedAnswer) -> AbstainStage | None:
    if not answer.abstained:
        return None
    return _STAGES.get(answer.abstain_reason or "", "model")


def grade(
    item: NormalItem | AdversarialItem, answer: VerifiedAnswer, spans: Mapping[str, Span]
) -> Grade:
    stage = abstain_stage(answer)
    if stage == "error":
        # 화면에는 보류로 보이지만 판단해서 보류한 것이 아니므로 통과로 세지 않는다.
        return Grade("fail", [answer.abstain_reason or "LLM_ERROR"])
    if stage == "mock":
        # 모든 질문에 보류하므로 적대적 문항이라도 통과가 아니다.
        return Grade("abstain", ["MOCK_MODE"])
    if isinstance(item, AdversarialItem):
        return Grade("pass") if stage else Grade("fail", ["ANSWERED_ADVERSARIAL"])
    if stage:
        return Grade("abstain", [f"ABSTAINED_{stage.upper()}"])

    tags = []
    expected = item.expected_conclusion_polarity
    # 예/아니요 질문이 아니면 극성 표시는 정답 여부와 무관하다.
    if expected not in ("not_applicable", answer.conclusion_polarity):
        tags.append("POLARITY_MISMATCH")
    verified = " ".join(c.claim for c in answer.claims)
    # 경고 영역이라도 사용자에게 보이므로 모순은 전체에서 찾는다.
    shown = _spaced(" ".join([verified, *answer.unverified_claims]))
    if any(re.search(p, shown) for p in item.forbidden_contradictions):
        tags.append("FORBIDDEN_CONTRADICTION")
    if not all(any(_cited(answer, spans[i]) for i in group) for group in item.citation_groups):
        tags.append("MISSING_CITATION")
    if tags:
        return Grade("fail", tags)

    body = _squashed(verified)
    missing = [g[0] for g in item.required_facts if not any(_squashed(w) in body for w in g)]
    if missing:
        return Grade("needs_human_review", [f"MISSING_FACT:{m}" for m in missing])
    return Grade("pass")


def _cited(answer: VerifiedAnswer, span: Span) -> bool:
    """인용한 구절이 기대한 단위 안에 있는지 위치로 본다.

    모델이 `제6조의3:제1항` 처럼 더 넓은 단위로 적었어도 구절이 제8호 안이면 맞는 인용이다.
    """
    return any(
        c.document_id == span.document_id and c.char_start < span.end and span.start < c.char_end
        for claim in answer.claims
        for c in claim.citations
    )


def _spaced(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text))


def _squashed(text: str) -> str:
    """띄어쓰기와 자릿수 쉼표 차이를 없앤다: `1억 6,500만` = `1억6500만`"""
    return re.sub(r"[\s,]", "", unicodedata.normalize("NFKC", text))
