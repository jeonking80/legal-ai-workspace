from __future__ import annotations

import pytest

from app.ingestion.legal_chunker import (
    ChunkedDocument,
    DocType,
    LegalStructureError,
    chunk_document,
)

# 구조 시험용 가상 법령(실제 법령 원문이 아님)
STATUTE = """가상임대차법
제1장 총칙
제1조(목적) 이 법은 가상의 임대차를 정한다.
제2조 삭제
제6조의3(갱신 요구) ① 임대인은 다음 각 호의 사유 없이 거절하지 못한다.
1. 차임을 2기 연체한 경우
2. 임대인이 실제 거주하려는 경우
제3조 제1항에 따른 경우를 포함한다.
② 제1항의 기간은 2년으로 한다. ③ 다만, 합의가 있으면 달리 정한다.
④ 「민법」 제618조 및 제7조를 준용한다.
제7조(증감) 차임의 증감을 청구할 수 있다.
부칙 <제1호, 2020. 7. 31.>
제1조(시행일) 이 법은 공포한 날부터 시행한다.
부칙 <제2호, 2023. 1. 1.>
이 법은 2023년 1월 1일부터 시행한다."""

CONTRACT = """주택임대차계약서
임대인과 임차인은 다음과 같이 계약한다.
제 1 조 [목적] 가상 주택을 임대한다.
제2조 보증금
① 보증금은 일억원으로 한다.
② 잔금은 입주일에 지급한다.
[특약사항]
1. 임대인은 도배를 한다.
2. 반려동물은 금지한다.
별표 1
시설 목록"""


def ids(doc: ChunkedDocument) -> list[str]:
    return [u.canonical_id.split(":", 1)[1] for u in doc.units]


def make(text: str, kind: DocType) -> ChunkedDocument:
    doc = chunk_document(text, kind, "x", {"민법": "kr-civil-act"})
    by_id = {u.canonical_id: u for u in doc.units}
    assert len(by_id) == len(doc.units)
    for u in doc.units:
        assert text[u.char_start : u.char_end] == u.content and u.content.strip()
    for c in doc.chunks:
        assert c.content.endswith(text[c.char_start : c.char_end])
        assert c.unit_ids and set(c.unit_ids) <= by_id.keys()
    assert {i for c in doc.chunks for i in c.unit_ids} == by_id.keys() or kind == "statute"
    return doc


def test_statute_units() -> None:
    doc = make(STATUTE, "statute")
    assert ids(doc) == [
        "제1조", "제2조",
        "제6조의3", "제6조의3:제1항", "제6조의3:제1항:제1호", "제6조의3:제1항:제2호",
        "제6조의3:제2항", "제6조의3:제3항", "제6조의3:제4항",
        "제7조", "부칙1:제1조", "부칙2",
    ]  # fmt: skip
    by = {u.canonical_id: u.content for u in doc.units}
    assert "실제 거주" in by["x:제6조의3:제1항"] and "2년" not in by["x:제6조의3:제1항"]
    assert "제1장" not in by["x:제1조"]


def test_cross_references() -> None:
    doc = make(STATUTE, "statute")
    chunks = {c.article_no: {r["ref"]: r for r in c.cross_references} for c in doc.chunks}
    refs = chunks["제6조의3"]
    civil = refs["「민법」 제618조"]
    assert civil["kind"] == "준용" and civil["in_corpus"] and civil["doc_key"] == "kr-civil-act"
    assert refs["제7조"]["in_corpus"] and not refs["제3조"]["in_corpus"]
    assert chunks["부칙1:제1조"] == {}


@pytest.mark.parametrize(
    ("text", "kind", "expected"),
    [
        ("제5조(정의) 1. 가\n2. 나\n2의2. 다\n3. 라", "statute",
         ["제5조", "제5조:제1호", "제5조:제2호", "제5조:제2호의2", "제5조:제3호"]),
        ("제1조(목적) 가\n제2조(범위) 이 계약은\n제5조(해지)에 따라\n제3조(기타) 다", "contract",
         ["제1조", "제2조", "제3조"]),
        ("제1조(목적) 가\n특약사항\n- 가나\n- 다라", "contract", ["제1조", "특약1", "특약2"]),
        ("제1조(목적) 가 ① 나 표시는 항이다.\n연 1.5% 이율", "contract", ["제1조"]),
    ],
)  # fmt: skip
def test_tricky_structures(text: str, kind: DocType, expected: list[str]) -> None:
    assert ids(make(text, kind)) == expected


def test_long_article_splits_and_merges_proviso() -> None:
    long = "가" * 500
    text = (
        f"제3조(대항력) ① {long}.\n② 다만, 예외로 한다. {long}.\n"
        f"③ {long}.\n④ 제3항에도 불구하고 달리 정한다."
    )
    doc = make(text, "statute")
    assert [[i.split(":")[-1] for i in c.unit_ids] for c in doc.chunks] == [
        ["제1항", "제2항"],
        ["제3항", "제4항"],
    ]
    assert all(c.content.startswith("제3조(대항력)\n") for c in doc.chunks)


def test_contract_units() -> None:
    doc = make(CONTRACT, "contract")
    assert ids(doc) == [
        "전문", "제1조", "제2조", "제2조:제1항", "제2조:제2항", "특약1", "특약2", "별표1",
    ]  # fmt: skip
    assert [c.article_no for c in doc.chunks if c.is_special_clause] == ["특약1", "특약2"]


def test_contract_without_articles_falls_back_to_paragraphs() -> None:
    assert ids(make("임대차 합의\n\n보증금은 일억원이다.", "contract")) == ["문단1", "문단2"]


def test_statute_failures() -> None:
    with pytest.raises(LegalStructureError):
        chunk_document("조문이 없는 글", "statute", "x")


def test_case_doc_windows_overlap_and_cover() -> None:
    text = "\n\n".join(f"{i}번째 사실이다. " + "사실관계를 적는다. " * 12 for i in range(1, 16))
    doc = make(text, "case_doc")
    assert ids(doc) == [f"p{i}" for i in range(1, 16)]
    assert len(doc.chunks) > 3 and all(len(c.content) <= 800 for c in doc.chunks)
    for a, b in zip(doc.chunks, doc.chunks[1:], strict=False):
        assert a.char_start < b.char_start < a.char_end  # 빠진 구간 없이 겹친다


def test_case_doc_single_long_line_terminates() -> None:
    doc = make("가" * 5000, "case_doc")
    assert doc.chunks[-1].char_end == 5000
