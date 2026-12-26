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
④ 제7조 및 「민법」 제618조를 준용한다.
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
    assert {i for c in doc.chunks for i in c.unit_ids} == by_id.keys()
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
    assert refs["제7조"]["in_corpus"] and not refs["제3조제1항"]["in_corpus"]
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


def test_split_article_without_orphans_and_small_chunks() -> None:
    long = "가" * 500
    body = f"① {long}.\n② {long}.\n③ {long}.\n④ 제3항에 따른 금액으로 한다."
    doc = make(f"제3조(대항력) {body}", "contract")
    assert "제3조" not in ids(doc)  # 어느 청크에도 다 들어가지 않는 조 전체는 인용 단위가 아니다
    assert [len(c.unit_ids) for c in doc.chunks] == [2, 2]
    # 항보다 앞에 본문이 있으면 그 부분만 조 단위로 인용할 수 있다.
    doc = make(f"제3조(대항력) 다음과 같이 정한다.\n{body}", "contract")
    assert doc.units[0].content == "제3조(대항력) 다음과 같이 정한다."


def test_contract_tail_is_not_special_clause() -> None:
    doc = make(
        "제1조(목적) 가\n[특약사항]\n1. 도배한다\n- 2 / 4 -\n2. 청소한다\n"
        "별지 1에 적은 물품은 임대인이 둔다\n본 계약을 증명하기 위하여 서명한다.\n2024년 1월 2일\n"
        "임대인 가상인\n별지1) 중요확인사항\n내용\n별지2) 거절통지서\n별표 1\n목록",
        "contract",
    )
    special = [c.content for c in doc.chunks if c.is_special_clause]
    assert len(special) == 2 and special[1].endswith("임대인이 둔다")
    assert ids(doc) == ["제1조", "특약1", "특약2", "서명란", "별지1", "별지2", "별표1"]


def test_references_in_lists_and_bare_names() -> None:
    doc = make(
        "제6조(가) 가\n제7조(나) 나\n제13조(다) 「소액사건심판법」 제6조, 제7조제1항ㆍ제2항 및 "
        "제10조부터 제12조까지를 준용한다. 제7조를 본다. 민법 제618조, 이 법 제6조에 따른다.",
        "statute",
    )
    refs = {r["ref"]: r["in_corpus"] for r in doc.chunks[-1].cross_references}
    assert refs == {
        "「소액사건심판법」 제6조": False,
        "「소액사건심판법」 제7조제1항": False,
        "「소액사건심판법」 제10조": False,
        "「소액사건심판법」 제12조": False,
        "제7조": True,
        "「민법」 제618조": True,
        "제6조": True,
    }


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


DECREE = """제2조(법인) 「주택임대차보호법」(이하 “법”이라 한다) 제3조제2항에 따른다.
제3조(조정) 법 제2조제1항에 따른 조정은 이 법 제2조와 다르다. 방법 제2조는 참조가 아니다.
부칙 <대통령령 제100호, 2020. 7. 31.>
제1조(시행일) 이 영은 공포한 날부터 시행한다.
제2조(적용례) 이 영 시행 당시 존속 중인 임대차에도 적용한다.
"""


def test_abbreviated_parent_law_is_not_own_article() -> None:
    laws = {"주택임대차보호법": "act"}
    chunks = chunk_document(DECREE, "statute", "s", laws, {"act": {"제3조"}}).chunks
    refs = {r["ref"]: r["in_corpus"] for r in chunks[1].cross_references}
    assert refs["「주택임대차보호법」 제2조제1항"] is False  # 법령은 있으나 그 조는 실려 있지 않다
    first = {r["ref"]: r["in_corpus"] for r in chunks[0].cross_references}
    assert first["「주택임대차보호법」 제3조제2항"] is True


def test_addenda_chunk_carries_its_law_number() -> None:
    chunk = chunk_document(DECREE, "statute", "s").chunks[-1]
    assert chunk.content.startswith("부칙 <대통령령 제100호, 2020. 7. 31.>\n제2조")
    assert DECREE[chunk.char_start : chunk.char_end].startswith("제2조(적용례)")
    assert chunk.unit_ids == ("s:부칙1:제2조",)


def test_listing_survives_inserted_phrases() -> None:
    text = (
        "제3조(준용) 「민사집행법」 제288조제1항, 같은 조 제2항 본문, 제289조, "
        "제290조제2항 중 제288조제1항에 대한 부분, 제291조를 준용한다."
    )
    refs = chunk_document(text, "statute", "s").chunks[0].cross_references
    assert all(r["ref"].startswith("「민사집행법」") for r in refs)
    assert {"「민사집행법」 제289조", "「민사집행법」 제291조"} <= {r["ref"] for r in refs}


def test_contract_articles_out_of_order_are_kept() -> None:
    text = (
        "제2조(기간) 2년으로 한다.\n제3조(수리) 임대인이 한다.\n제1조(보증금) 일억원으로 한다.\n"
        "제4조(사용) 다음과 같다.\n제3조(수리)에 따라 정한다."
    )
    units = {u.article_no: u.content for u in chunk_document(text, "contract", "c").units}
    assert list(units) == ["제2조", "제3조", "제1조", "제4조"]
    assert units["제4조"].endswith("제3조(수리)에 따라 정한다.")


def test_halfwidth_brackets_name_a_law() -> None:
    text = "제1조(갱신) ｢주택임대차보호법｣ 제6조의3에 따른다."
    refs = chunk_document(text, "contract", "c", {"주택임대차보호법": "act"}).chunks[0]
    assert refs.cross_references[0]["ref"] == "「주택임대차보호법」 제6조의3"
    assert refs.cross_references[0]["in_corpus"] is True


# ── 판례 ─────────────────────────────────────────────────────────────────────

PRECEDENT = """건물인도 [대법원 2023. 1. 2. 선고 2022다1 판결]
【판시사항】
[1] 갱신요구의 취지
[2] 증명책임의 소재(=임대인)
【판결요지】
[1] 주택임대차보호법 제6조의3 제1항은 임차인을 보호한다.
[2] 증명책임은 임대인에게 있다.
"""


def test_each_ruling_is_a_chunk_with_its_own_issue() -> None:
    doc = chunk_document(
        PRECEDENT,
        "precedent",
        "precedent:대법원:2022다1",
        {"주택임대차보호법": "act"},
        {"act": {"제6조의3"}},
    )
    assert [c.unit_ids for c in doc.chunks] == [
        (f"precedent:대법원:2022다1:판시사항{n}", f"precedent:대법원:2022다1:판결요지{n}")
        for n in (1, 2)
    ]
    first, second = doc.chunks
    assert second.content.splitlines() == [
        "건물인도 [대법원 2023. 1. 2. 선고 2022다1 판결]",
        "【판시사항】",
        "[2] 증명책임의 소재(=임대인)",
        "【판결요지】",
        "[2] 증명책임은 임대인에게 있다.",
    ]
    assert first.cross_references[0]["in_corpus"] is True
    for unit in doc.units:
        assert PRECEDENT[unit.char_start : unit.char_end] == unit.content


def test_ruling_without_numbers_is_one_chunk() -> None:
    text = "사건 [대법원 판결]\n【판시사항】\n쟁점(적극)\n【판결요지】\n그렇다.\n이유는 이렇다.\n"
    (chunk,) = chunk_document(text, "precedent", "p:c:1").chunks
    assert chunk.unit_ids == ("p:c:1:판시사항", "p:c:1:판결요지")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("[2] 증명책임은", "[반대의견] 증명책임은"),
        ("[2] 증명책임은", "[3] 증명책임은"),
        ("[2] 증명책임의 소재(=임대인)\n", ""),
        ("【판결요지】\n", ""),
    ],
)
def test_ambiguous_precedent_is_refused(old: str, new: str) -> None:
    assert old in PRECEDENT
    with pytest.raises(LegalStructureError):
        chunk_document(PRECEDENT.replace(old, new), "precedent", "p:c:1")


def test_bare_articles_in_a_ruling_are_not_reported_missing() -> None:
    """판결요지의 `제6조` 는 앞에서 말한 법의 조문이다. `자료 없음` 으로 적으면 안 된다."""
    text = PRECEDENT.replace(
        "임차인을 보호한다.", "“제6조 제1항의 기간”이라고 하고, 제6조의2를 준용한다. 민법 제162조."
    )
    laws = {"주택임대차보호법": "act", "민법": "civil"}
    articles = {"act": {"제6조", "제6조의2", "제6조의3"}, "civil": {"제618조"}}
    chunk = chunk_document(text, "precedent", "p:c:1", laws, articles).chunks[0]
    assert [(r["ref"], r["in_corpus"]) for r in chunk.cross_references] == [
        ("「주택임대차보호법」 제6조의3제1항", True),
        ("「민법」 제162조", False),
    ]
