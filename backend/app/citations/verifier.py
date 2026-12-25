"""결정론적 인용 검증(토큰 0). 검증을 통과하지 못한 인용은 결과의 정상 영역에 절대 담기지 않는다."""

from __future__ import annotations

import hashlib
import re
import unicodedata
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

MIN_QUOTE_CHARS = 8

Polarity = Literal["affirmative", "negative", "conditional", "not_applicable"]


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    chunk_id: str
    canonical_citation_id: str
    quoted_span: str


class AnswerSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim: str
    citations: list[Citation]


class LlmAnswer(BaseModel):
    """LLM 출력 계약."""

    model_config = ConfigDict(extra="forbid")
    abstained: bool
    abstain_reason: str | None
    conclusion_polarity: Polarity
    answer_segments: list[AnswerSegment]


class RejectReason(StrEnum):
    CHUNK_NOT_ALLOWED = "CHUNK_NOT_ALLOWED"
    UNIT_NOT_LINKED = "UNIT_NOT_LINKED"
    TOO_SHORT = "TOO_SHORT"
    SPAN_MISMATCH = "SPAN_MISMATCH"


@dataclass(frozen=True)
class UnitRef:
    """프롬프트에 넣은 청크에 연결된 인용 단위(DB 의 chunk_citation_units 조인 결과)."""

    unit_id: uuid.UUID
    document_id: uuid.UUID
    canonical_id: str
    content: str
    char_start: int


class VerifiedCitation(BaseModel):
    chunk_id: uuid.UUID
    unit_id: uuid.UUID
    document_id: uuid.UUID
    canonical_citation_id: str
    quoted_text: str  # LLM 문자열이 아니라 기준본에서 잘라낸 원문
    char_start: int
    char_end: int
    span_sha256: str


class VerifiedClaim(BaseModel):
    claim: str
    citations: list[VerifiedCitation] = Field(min_length=1)


class RejectedCitation(BaseModel):
    claim: str
    citation: Citation
    reason: RejectReason


class VerifiedAnswer(BaseModel):
    abstained: bool
    abstain_reason: str | None
    conclusion_polarity: Polarity
    claims: list[VerifiedClaim]
    # "근거 미확인" 경고 영역에만 표시한다. 정상 답변과 섞지 않는다.
    unverified_claims: list[str]
    rejected_citations: list[RejectedCitation]

    @model_validator(mode="after")
    def _abstained_has_no_claims(self) -> Self:
        if self.abstained and (self.claims or self.conclusion_polarity != "not_applicable"):
            raise ValueError("보류 답변에는 근거 문장과 결론을 담을 수 없습니다")
        return self


# 문서 가명 토큰과 케이스 별칭. `[임대차목적물]`, `[전문개정 …]` 같은 본문 대괄호는 해당하지 않는다.
_TOKEN = re.compile(
    r"\[(?:(?:인물|연락처|주소|계좌|식별번호)(?:[A-Z]+|\d+)"
    r"|(?:케이스|문서\d+|사실관계):[^\[\]\n]{1,30})\]"
)
_QUOTES = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})


def _squash(text: str) -> tuple[str, list[int]]:
    """공백을 뺀 문자열과 각 글자의 원래 위치. PDF 줄바꿈이 낱말을 끊어도 일치하게 한다."""
    kept = [(c, i) for i, c in enumerate(text.translate(_QUOTES)) if not c.isspace()]
    return "".join(c for c, _ in kept), [i for _, i in kept]


def _meaningful_length(text: str) -> int:
    """공백·문장부호·가명 토큰을 뺀 글자 수."""
    return sum(c.isalnum() for c in _TOKEN.sub("", text))


def _restore_tokens(quote: str, aliases: Mapping[str, str]) -> str:
    """별칭 → 문서 가명 토큰. 한 번에 치환해 치환 결과가 다시 치환되지 않게 한다."""
    return _TOKEN.sub(lambda m: aliases.get(m[0], m[0]), quote)


class CitationVerifier:
    def __init__(
        self,
        allowed: Mapping[uuid.UUID, Sequence[UnitRef]],
        alias_maps: Mapping[uuid.UUID, Mapping[str, str]] | None = None,
    ) -> None:
        """allowed: 실제 프롬프트에 주입한 청크 → 연결된 인용 단위.

        alias_maps: 문서별 {케이스 별칭: 문서 가명 토큰}. 1:1 이어야 한다.
        """
        self._allowed = allowed
        self._aliases = alias_maps or {}
        for document_id, mapping in self._aliases.items():
            if not all(_TOKEN.fullmatch(t) for t in (*mapping.keys(), *mapping.values())):
                raise ValueError(f"가명 토큰 형식이 아닙니다 (document={document_id})")
            if len(set(mapping.values())) != len(mapping):
                raise ValueError(f"별칭 역매핑이 1:1 이 아닙니다 (document={document_id})")

    def verify(self, answer: LlmAnswer) -> VerifiedAnswer:
        if answer.abstained:
            return self._abstain(answer.abstain_reason or "MODEL_ABSTAINED", [], [])
        claims: list[VerifiedClaim] = []
        unverified: list[str] = []
        rejected: list[RejectedCitation] = []
        for segment in answer.answer_segments:
            valid = []
            for citation in segment.citations:
                result = self._check(citation)
                if isinstance(result, RejectReason):
                    rejected.append(
                        RejectedCitation(claim=segment.claim, citation=citation, reason=result)
                    )
                else:
                    valid.append(result)
            if valid:
                claims.append(VerifiedClaim(claim=segment.claim, citations=valid))
            else:
                unverified.append(segment.claim)
        if not claims:
            return self._abstain("CITATION_VERIFICATION_FAILED", unverified, rejected)
        return VerifiedAnswer(
            abstained=False,
            abstain_reason=None,
            conclusion_polarity=answer.conclusion_polarity,
            claims=claims,
            unverified_claims=unverified,
            rejected_citations=rejected,
        )

    @staticmethod
    def _abstain(
        reason: str, unverified: list[str], rejected: list[RejectedCitation]
    ) -> VerifiedAnswer:
        return VerifiedAnswer(
            abstained=True,
            abstain_reason=reason,
            conclusion_polarity="not_applicable",
            claims=[],
            unverified_claims=unverified,
            rejected_citations=rejected,
        )

    def _check(self, citation: Citation) -> VerifiedCitation | RejectReason:
        # 1. 허용 청크
        try:
            chunk_id = uuid.UUID(citation.chunk_id)
        except ValueError:
            return RejectReason.CHUNK_NOT_ALLOWED
        units = self._allowed.get(chunk_id)
        if units is None:
            return RejectReason.CHUNK_NOT_ALLOWED
        # 2. 청크 ↔ 인용 단위 연결
        unit = next((u for u in units if u.canonical_id == citation.canonical_citation_id), None)
        if unit is None:
            return RejectReason.UNIT_NOT_LINKED
        # 3. 가명 역변환
        quote = unicodedata.normalize("NFC", citation.quoted_span)
        aliases = self._aliases.get(unit.document_id, {})
        # 별칭으로 바꿔 넣은 원래 토큰은 프롬프트에 없었으므로, 그대로 나오면 지어낸 인용이다.
        hidden = set(aliases.values()) - aliases.keys()
        if any(m[0] in hidden for m in _TOKEN.finditer(quote)):
            return RejectReason.SPAN_MISMATCH
        quote = _restore_tokens(quote, aliases)
        needle, _ = _squash(quote)
        haystack, _ = _squash(unit.content)
        # 4. 최소 길이. 단위 전문이 8자 미만이면 전문 완전 일치만 허용
        if _meaningful_length(quote) < MIN_QUOTE_CHARS and not (
            needle == haystack and 0 < _meaningful_length(unit.content) < MIN_QUOTE_CHARS
        ):
            return RejectReason.TOO_SHORT
        # 5. 연속 부분문자열. 긴 조항을 나누면 상위 단위에는 항 앞의 본문만 남는다.
        #    모델이 상위 ID 로 적은 구절은 같은 청크에 준 하위 단위에서 찾아,
        #    가장 좁은 단위의 인용으로 바로잡는다.
        if needle not in haystack:
            inner = [
                u
                for u in units
                if u.document_id == unit.document_id
                and u.canonical_id.startswith(unit.canonical_id + ":")
                and needle in _squash(u.content)[0]
            ]
            if not inner:
                return RejectReason.SPAN_MISMATCH
            unit = min(inner, key=lambda u: (len(u.content), u.char_start, u.canonical_id))
        haystack, positions = _squash(unit.content)
        found = haystack.index(needle)
        start, end = positions[found], positions[found + len(needle) - 1] + 1
        text = unit.content[start:end]
        return VerifiedCitation(
            chunk_id=chunk_id,
            unit_id=unit.unit_id,
            document_id=unit.document_id,
            canonical_citation_id=unit.canonical_id,
            quoted_text=text,
            char_start=unit.char_start + start,
            char_end=unit.char_start + end,
            span_sha256=hashlib.sha256(text.encode()).hexdigest(),
        )
