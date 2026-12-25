from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from app.citations.verifier import (
    AnswerSegment,
    Citation,
    CitationVerifier,
    LlmAnswer,
    RejectReason,
    UnitRef,
    VerifiedAnswer,
    VerifiedCitation,
)
from app.core.config import Settings
from app.ingestion.legal_chunker import chunk_document
from app.retrieval.corpus import load_manifest

CHUNK, OTHER, DOC = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
TEXT = "임대인 [인물A]은 계약 종료일에\n보증금 전액을 반환한다. [주소1] 주택을 인도한다."
UNIT = UnitRef(uuid.uuid4(), DOC, "contract:d:v1:제1조", TEXT, 100)
SHORT = UnitRef(uuid.uuid4(), DOC, "contract:d:v1:특약1", "전대 금지", 0)


def check(
    quote: str,
    unit: str = UNIT.canonical_id,
    chunk: uuid.UUID | str = CHUNK,
    aliases: dict[str, str] | None = None,
) -> VerifiedAnswer:
    verifier = CitationVerifier({CHUNK: [UNIT, SHORT], OTHER: []}, {DOC: aliases or {}})
    citation = Citation(chunk_id=str(chunk), canonical_citation_id=unit, quoted_span=quote)
    return verifier.verify(
        LlmAnswer(
            abstained=False,
            abstain_reason=None,
            conclusion_polarity="affirmative",
            answer_segments=[AnswerSegment(claim="주장", citations=[citation])],
        )
    )


def reason(answer: VerifiedAnswer) -> RejectReason:
    assert answer.abstained and answer.abstain_reason == "CITATION_VERIFICATION_FAILED"
    assert answer.claims == [] and answer.conclusion_polarity == "not_applicable"
    assert answer.unverified_claims == ["주장"]
    return answer.rejected_citations[0].reason


def test_valid_quote_offsets_come_from_source() -> None:
    cited = check("계약 종료일에 보증금 전액을").claims[0].citations[0]
    assert cited.quoted_text == "계약 종료일에\n보증금 전액을"
    assert TEXT[cited.char_start - 100 : cited.char_end - 100] == cited.quoted_text


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({"chunk": uuid.uuid4()}, RejectReason.CHUNK_NOT_ALLOWED),
        ({"chunk": "not-a-uuid"}, RejectReason.CHUNK_NOT_ALLOWED),
        ({"chunk": OTHER}, RejectReason.UNIT_NOT_LINKED),
        ({"unit": "contract:d:v1:제9조"}, RejectReason.UNIT_NOT_LINKED),
    ],
)
def test_wrong_source(kwargs: dict[str, str], expected: RejectReason) -> None:
    assert reason(check("계약 종료일에 보증금 전액을", **kwargs)) is expected


@pytest.mark.parametrize("quote", ["", "보증금", "[인물A]", "[인물A] [주소1]", "임대인 [인물A]은"])
def test_meaningless_quotes(quote: str) -> None:
    assert reason(check(quote)) is RejectReason.TOO_SHORT


@pytest.mark.parametrize(
    "quote", ["계약 종료일에 보증금 일부를 반환", "계약 종료일에 … 전액을 반환한다"]
)
def test_altered_quote(quote: str) -> None:
    assert reason(check(quote)) is RejectReason.SPAN_MISMATCH


def test_short_unit_needs_full_match() -> None:
    assert check("전대 금지", SHORT.canonical_id).claims
    assert reason(check("전대", SHORT.canonical_id)) is RejectReason.TOO_SHORT


def test_alias_is_restored_and_must_be_injective() -> None:
    quote = "임대인 [케이스:임대인1]은 계약 종료일에"
    assert reason(check(quote)) is RejectReason.SPAN_MISMATCH
    assert check(quote, aliases={"[케이스:임대인1]": "[인물A]"}).claims
    swapped = {"[인물B]": "[인물A]", "[인물A]": "[인물B]"}  # 연쇄 치환이 일어나지 않아야 한다
    assert check("임대인 [인물B]은 계약 종료일에", aliases=swapped).claims
    with pytest.raises(ValueError, match="1:1"):
        check(quote, aliases={"[케이스:갑]": "[인물A]", "[케이스:을]": "[인물A]"})


def test_hidden_document_token_is_rejected() -> None:
    quote = "임대인 [인물A]은 계약 종료일에"
    assert check(quote).claims
    assert (
        reason(check(quote, aliases={"[케이스:임대인1]": "[인물A]"})) is RejectReason.SPAN_MISMATCH
    )


@pytest.mark.parametrize(
    ("content", "partial"),
    [
        ("1. 반려동물 불가.", "반려동물"),
        ("[인물A] 전대금지", "전대금지"),
        ("전대 금지(불가)", "전대 금지"),
        ("제1조 [임대차목적물] 반환한다.", "반환한다"),
    ],
)
def test_short_clause_with_punctuation(content: str, partial: str) -> None:
    unit = UnitRef(uuid.uuid4(), DOC, "u", content, 0)
    for quote, ok in ((content, True), (partial, False)):
        citation = Citation(chunk_id=str(CHUNK), canonical_citation_id="u", quoted_span=quote)
        answer = LlmAnswer(
            abstained=False,
            abstain_reason=None,
            conclusion_polarity="affirmative",
            answer_segments=[AnswerSegment(claim="주장", citations=[citation])],
        )
        assert bool(CitationVerifier({CHUNK: [unit]}).verify(answer).claims) is ok


def test_partial_failure_is_separated() -> None:
    good = Citation(
        chunk_id=str(CHUNK),
        canonical_citation_id=UNIT.canonical_id,
        quoted_span="보증금 전액을 반환한다",
    )
    bad = good.model_copy(update={"quoted_span": "보증금을 절대로 반환하지 않는다"})
    answer = CitationVerifier({CHUNK: [UNIT]}).verify(
        LlmAnswer(
            abstained=False,
            abstain_reason=None,
            conclusion_polarity="affirmative",
            answer_segments=[
                AnswerSegment(claim="근거 있음", citations=[good, bad]),
                AnswerSegment(claim="근거 없음", citations=[bad]),
                AnswerSegment(claim="인용 없음", citations=[]),
            ],
        )
    )
    assert [c.claim for c in answer.claims] == ["근거 있음"]
    assert len(answer.claims[0].citations) == 1 and len(answer.rejected_citations) == 2
    assert answer.unverified_claims == ["근거 없음", "인용 없음"]


def test_abstained_answer_never_carries_claims() -> None:
    answer = CitationVerifier({}).verify(
        LlmAnswer(
            abstained=True,
            abstain_reason="근거 부족",
            conclusion_polarity="affirmative",
            answer_segments=[AnswerSegment(claim="주장", citations=[])],
        )
    )
    assert answer.abstained and answer.claims == [] and answer.unverified_claims == []
    with pytest.raises(ValidationError):
        VerifiedAnswer(**(answer.model_dump() | {"conclusion_polarity": "affirmative"}))


# 긴 조항을 나누면 상위 단위에는 항 앞의 본문만 남는다. 아래는 실측에서 상위 ID 로 온 인용이다.
APPENDIX = "contract:kr-moj-housing-lease-contract:2023-10-06:별지1"
QUOTES_UNDER_PARENT = {
    "제2항": [
        "① 수도권 전역, 광역시, 세종시 및 도(道)의 시(市) 지역에서 보증금 6천만원 또는 "
        "월차임 30만원을 초과하여 주택임대차",
        "금액의 변동이 있는 재계약･갱신계약 포함",
        "임대인과 임차인은 계약체결일로부터 30일 이내에 시군",
        "공동(계약서를 제출하는 경우 단독신고 가능)으로 신고하여야 합니다.",
        "계약을 체결(금액의 변동이 있는 재계약･갱신계약 포함)한 경우, 임대인과 임차인은 "
        "계약체결일로부터 30일 이내에 시군",
    ],
    "제3항": [
        "계약기간 중 보증금을 증액하거나, 재계약 또는 계약갱신 과정에서 보증금을 증액한 경우에는 "
        "증액된 보증금액에 대한 우선",
        "변제권을 확보하기 위하여 반드시 다시 확정일자를 받아야 합니다.",
    ],
}


def cite_appendix(quote: str, unit: str, paragraph: str) -> VerifiedAnswer:
    """실제 표준계약서에서 별지1 의 한 항만 프롬프트에 넣었을 때의 검증 결과."""
    entry, text = next(
        (e, t) for e, t in load_manifest(Settings().corpus_dir) if APPENDIX.startswith(e.id_prefix)
    )
    doc = chunk_document(text, entry.doc_type, entry.id_prefix)
    chunk = next(c for c in doc.chunks if f"{APPENDIX}:{paragraph}" in c.unit_ids)
    allowed = [
        UnitRef(uuid.uuid4(), DOC, u.canonical_id, u.content, u.char_start)
        for u in doc.units
        if u.canonical_id in chunk.unit_ids
    ]
    citation = Citation(chunk_id=str(CHUNK), canonical_citation_id=unit, quoted_span=quote)
    answer = CitationVerifier({CHUNK: allowed}).verify(
        LlmAnswer(
            abstained=False,
            abstain_reason=None,
            conclusion_polarity="affirmative",
            answer_segments=[AnswerSegment(claim="주장", citations=[citation])],
        )
    )
    for claim in answer.claims:
        for c in claim.citations:
            assert text[c.char_start : c.char_end] == c.quoted_text
    return answer


@pytest.mark.parametrize(("paragraph", "quotes"), QUOTES_UNDER_PARENT.items())
def test_parent_id_is_narrowed_to_the_quoted_paragraph(paragraph: str, quotes: list[str]) -> None:
    for quote in quotes:
        cited = cite_appendix(quote, APPENDIX, paragraph).claims[0].citations[0]
        assert cited.canonical_citation_id == f"{APPENDIX}:{paragraph}"


def test_narrowing_never_leaves_the_given_chunk_or_parent() -> None:
    (quote, *_), other = QUOTES_UNDER_PARENT["제3항"], QUOTES_UNDER_PARENT["제2항"][0]
    # 프롬프트에 없던 항의 구절, 고친 구절, 형제 항의 ID 는 그대로 거부한다.
    assert reason(cite_appendix(quote, APPENDIX, "제2항")) is RejectReason.SPAN_MISMATCH
    altered = other.replace("6천만원", "9천만원")
    assert reason(cite_appendix(altered, APPENDIX, "제2항")) is RejectReason.SPAN_MISMATCH
    parent = UnitRef(uuid.uuid4(), DOC, "c:제1조", "제1조 머리글입니다", 0)
    sibling = UnitRef(uuid.uuid4(), DOC, "c:제1조의2:제1항", "임차인은 차임을 매월 지급한다", 20)
    citation = Citation(
        chunk_id=str(CHUNK), canonical_citation_id="c:제1조", quoted_span="차임을 매월 지급한다"
    )
    verifier = CitationVerifier({CHUNK: [parent, sibling]})
    assert verifier._check(citation) is RejectReason.SPAN_MISMATCH
    # 항과 호 모두에 있으면 가장 좁은 단위로 적는다.
    wide = UnitRef(uuid.uuid4(), DOC, "c:제1조:제1항", "① 1. 차임을 매월 지급한다", 20)
    narrow = UnitRef(uuid.uuid4(), DOC, "c:제1조:제1항:제1호", "1. 차임을 매월 지급한다", 22)
    found = CitationVerifier({CHUNK: [parent, wide, narrow]})._check(citation)
    assert isinstance(found, VerifiedCitation)
    assert (found.canonical_citation_id, found.char_start) == ("c:제1조:제1항:제1호", 25)
