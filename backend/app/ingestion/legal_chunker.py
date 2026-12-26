"""법률 문서 → 검색 청크 + 인용 단위 (N:M).

불변식: 모든 인용 단위와 청크 본문 구간은 `text[char_start:char_end] == content` 이다.
(분할된 조문과 부칙 청크는 앞에 조 제목·부칙 제목을 덧붙이므로 `body` 로 구간을 비교한다.)
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.errors import AppError

DocType = Literal["statute", "contract", "precedent", "case_doc"]

MAX_ARTICLE_CHARS = 1_200
_CASE_MIN, _CASE_MAX, _CASE_OVERLAP = 500, 800, 100


class LegalStructureError(AppError):
    code = "LEGAL_STRUCTURE_NOT_FOUND"
    http_status = 422


@dataclass(frozen=True)
class CitationUnit:
    canonical_id: str
    article_no: str | None
    paragraph_no: str | None
    item_no: str | None
    content: str
    char_start: int
    char_end: int

    @property
    def span_sha256(self) -> str:
        return hashlib.sha256(self.content.encode()).hexdigest()


@dataclass(frozen=True)
class Chunk:
    content: str
    article_no: str | None
    char_start: int
    char_end: int
    unit_ids: tuple[str, ...]
    is_special_clause: bool = False
    cross_references: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class ChunkedDocument:
    units: list[CitationUnit]
    chunks: list[Chunk]


@dataclass
class _Section:
    """조·특약·별표·전문 한 덩어리."""

    label: str
    start: int
    body: int  # 제목 뒤 본문이 시작하는 위치
    end: int = 0
    special: bool = False
    # 부칙 제목 줄(`부칙 <법률 제17470호, 2020. 7. 31.>`). `이 법 시행 당시`가 언제인지 알려 준다.
    heading: str = ""


@dataclass
class _Part:
    number: str
    start: int
    end: int = 0
    items: list[_Part] = field(default_factory=list)


# ── 구조 인식 ────────────────────────────────────────────────────────────────

_ARTICLE = {
    # 법령 조 제목은 항상 괄호로 끝나거나 삭제 표시가 온다. 줄 첫머리의 본문 참조와 구분된다.
    "statute": re.compile(
        r"^[ \t]*제(\d+)조(?:의(\d+))?[ \t]*(?:\([^)\n]*\)(?!에|의|를|을|및|와|과|부터|까지)"
        r"|(?=삭제))",
        re.MULTILINE,
    ),
    # 계약서는 `제1조 목적`, `제 1 조 [목적]`, `제1조(목적)` 이 섞여 쓰인다.
    "contract": re.compile(
        r"^[ \t]*제[ \t]*(\d+)[ \t]*조(?:의[ \t]*(\d+))?"
        r"(?:[ \t]*(?:\([^)\n]*\)(?!에|의|를|을|및|와|과|부터|까지)|\[[^\]\n]*\]|【[^】\n]*】)"
        r"|[ \t]+(?!제[ \t]*\d|및|또는|내지|부터)|[ \t]*$)",
        re.MULTILINE,
    ),
}
_HEADING = re.compile(r"^[ \t]*제\s*\d+\s*[편장절관](?:의\d+)?(?=[ \t(]|$).*$", re.MULTILINE)
_ADDENDA = re.compile(r"^[ \t]*부[ \t]*칙(?=[ \t<(\[]|$).*$", re.MULTILINE)
# `별표 1과 같다`처럼 줄 첫머리에 온 본문 속 언급은 제외한다.
_APPENDIX = re.compile(
    r"^[ \t]*[\[<【(]?[ \t]*별[ \t]*([표지])[ \t]*+(\d+)?+"
    r"(?!에|의|와|과|을|를|은|는|이|가|로|및).*$",
    re.MULTILINE,
)
# 계약서 끝의 서명란. 특약에 섞이지 않게 끊는다.
_CLOSING = re.compile(
    r"^[ \t]*(?:본|위|이)[ \t]*계약을[ \t]*증명하기[ \t]*위하여.*$"
    r"|^[ \t]*(?:\d{4})?[ \t]*년[ \t]*\d{0,2}[ \t]*월[ \t]*\d{0,2}[ \t]*일[ \t]*$",
    re.MULTILINE,
)
_SPECIAL = re.compile(
    r"^[ \t]*[\[<【(]?[ \t]*특[ \t]*약[ \t]*(?:사[ \t]*항)?[ \t]*[\]>】)]?[ \t]*:?[ \t]*$",
    re.MULTILINE,
)
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳㉑㉒㉓㉔㉕㉖㉗㉘㉙㉚㉛㉜㉝㉞㉟"
_PARA_MARK = re.compile(f"[{_CIRCLED}]")
# 첫 호가 조 제목이나 항 번호와 같은 줄에 오기도 한다: `제5조(정의) 1. …`
_ITEM_MARK = re.compile(
    rf"(?:^|(?<=[){_CIRCLED}]))[ \t]*(\d+)(?:의(\d+))?\.(?=[ \t]*\D)", re.MULTILINE
)
_CLAUSE_MARK = re.compile(
    rf"^[ \t]*(?:제?(\d+)[.):항][ \t]*|\((\d+)\)[ \t]*|([{_CIRCLED}])[ \t]*"
    r"|[-·•][ \t]+(?!\d+[ \t]*(?:/[ \t]*\d+[ \t]*)?-[ \t]*$))(?=\S)",
    re.MULTILINE,
)
_PROVISO = re.compile(
    r"^[^\w]*(?:다만|그러나|전항|제\d+항(?:부터|까지|및|·|,|\s|제\d+항)*에도 불구하고"
    r"|제\d+항의 (?:경우|규정))"
)


def _sections(text: str, doc_type: str) -> list[_Section]:
    events: list[tuple[int, int, str, tuple[int, int]]] = []
    for m in _ARTICLE[doc_type].finditer(text):
        events.append((m.start(), m.end(), "article", (int(m[1]), int(m[2] or 0))))
    if doc_type == "statute":
        events += [(m.start(), m.end(), "addenda", (0, 0)) for m in _ADDENDA.finditer(text)]
    else:
        events += [(m.start(), m.end(), "special", (0, 0)) for m in _SPECIAL.finditer(text)]
        events += [(m.start(), m.end(), "closing", (0, 0)) for m in _CLOSING.finditer(text)]
    events += [(m.start(), m.end(), "heading", (0, 0)) for m in _HEADING.finditer(text)]
    events += [
        (m.start(), m.end(), "별" + m[1], (int(m[2] or 0), 0)) for m in _APPENDIX.finditer(text)
    ]
    events.sort()

    sections: list[_Section] = []
    if events and text[: events[0][0]].strip() and doc_type == "contract":
        # 당사자·목적물 표시는 대개 제1조 앞에 있다.
        sections.append(_Section("전문", 0, 0, events[0][0]))
    prefix, last, addenda, heading = "", (0, 0), 0, ""
    seen: set[tuple[int, int]] = set()
    appendix = {"별표": 0, "별지": 0}
    open_section: _Section | None = None
    for start, end, kind, number in events:
        if kind == "article":
            # 표가 섞인 계약서 PDF 는 제2조가 제1조보다 먼저 나오기도 한다. 처음 보는 번호이고
            # 괄호 제목이 있으면 순서가 달라도 조항으로 인정한다.
            titled = doc_type == "contract" and text[end - 1] == ")" and number not in seen
            if number <= last and not titled:
                continue  # 줄 첫머리에 온 본문 속 참조
            last = max(last, number)
            seen.add(number)
            label = prefix + f"제{number[0]}조" + (f"의{number[1]}" if number[1] else "")
            section = _Section(label, start, end, heading=heading)
        elif kind == "addenda":
            addenda += 1
            heading = text[start:end].strip()
            prefix, last = f"부칙{addenda}:", (0, 0)
            section = _Section(f"부칙{addenda}", start, end)
        elif kind in appendix:
            appendix[kind] = number[0] or appendix[kind] + 1
            section = _Section(f"{kind}{appendix[kind]}", start, end)
        elif kind == "closing":
            # 날짜만 있는 줄은 특약 뒤에 올 때만 서명란의 시작으로 본다.
            if open_section is None or open_section.label != "특약":
                continue
            section = _Section("서명란", start, start)
        elif kind == "special":
            section = _Section("특약", start, end, special=True)
        else:
            section = _Section("", start, end)  # 장·절 제목: 앞 조문을 끊기만 한다
        if open_section is not None:
            open_section.end = start
        sections.append(section)
        open_section = section
    if open_section is not None:
        open_section.end = len(text)

    labels: set[str] = set()
    kept = []
    for section in sections:
        section.start, section.end = _trim(text, section.start, section.end)
        section.body = min(section.body, section.end)
        # 조문을 거느린 부칙의 제목 줄만 있는 구간은 인용할 내용이 없다.
        bare = not text[section.body : section.end].strip()
        if not section.label or (bare and re.fullmatch(r"부칙\d+", section.label)):
            continue
        if section.label in labels:
            raise LegalStructureError(f"같은 조항 번호가 두 번 나옵니다: {section.label}")
        labels.add(section.label)
        kept.append(section)
    return kept


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _close(text: str, parts: list[_Part], end: int) -> list[_Part]:
    ends = [p.start for p in parts[1:]] + [end]
    for part, following in zip(parts, ends, strict=False):
        part.start, part.end = _trim(text, part.start, following)
    return parts


def _paragraphs(text: str, section: _Section) -> list[_Part]:
    """①②… 항. 번호가 순서대로 이어지고 줄·문장 경계에 있는 것만 인정한다."""
    parts: list[_Part] = []
    for m in _PARA_MARK.finditer(text, section.body, section.end):
        before = text[section.body : m.start()].rstrip(" \t")
        at_boundary = not before or before[-1] in "\n.>)]」"
        if at_boundary and _CIRCLED.index(m[0]) == len(parts):
            parts.append(_Part(f"제{len(parts) + 1}항", m.start()))
    parts = _close(text, parts, section.end)
    for part in parts:
        part.items = _items(text, part.start, part.end)
    return parts


def _items(text: str, start: int, end: int) -> list[_Part]:
    parts: list[_Part] = []
    last = (0, 0)
    for m in _ITEM_MARK.finditer(text, start, end):
        number = (int(m[1]), int(m[2] or 0))
        if number in {(last[0] + 1, 0), (last[0], last[1] + 1), (last[0], 2)} and number > last:
            last = number
            parts.append(
                _Part(f"제{number[0]}호" + (f"의{number[1]}" if number[1] else ""), m.start())
            )
    return _close(text, parts, end)


def _special_clauses(text: str, section: _Section) -> list[_Part]:
    parts: list[_Part] = []
    for m in _CLAUSE_MARK.finditer(text, section.body, section.end):
        raw = m[1] or m[2] or (str(_CIRCLED.index(m[3]) + 1) if m[3] else None)
        # 번호가 있으면 순서가 맞을 때만, 글머리표면 나오는 순서대로 센다.
        if raw is None or int(raw) == len(parts) + 1:
            parts.append(_Part(f"특약{len(parts) + 1}", m.start()))
    if not parts:
        start, end = _trim(text, section.body, section.end)
        return [_Part("특약1", start, end)] if start < end else []
    return _close(text, parts, section.end)


# ── 준용·참조 ────────────────────────────────────────────────────────────────

_ARTICLE_REF = r"제\d+조(?:의\d+)?(?:[ \t]?제\d+항)?(?:[ \t]?제\d+호)?"
_REF = re.compile(
    r"(?:[「｢](?P<law>[^」｣\n]+)[」｣]"
    r"|(?P<same>같은 법|동법)(?P<sub>[ \t]?시행(?:령|규칙))?"
    # 시행령은 모법을 `「…법」(이하 “법”이라 한다)`로 정의한 뒤 `법 제14조`라고 쓴다.
    r"|(?<![가-힣])(?<!이 )(?P<parent>법)(?=[ \t]제)"
    # 계약서는 `주택임대차보호법 제6조의3`처럼 괄호 없이 쓴다. `이 법`은 해당하지 않는다.
    r"|(?P<bare>(?:[가-힣]{2,}법|민법|상법|형법)(?:률)?(?:[ \t]시행(?:령|규칙))?))?[ \t]*"
    r"(?:\(이하 [^)\n]*\)[ \t]*)?"
    rf"(?P<ref>{_ARTICLE_REF})"
    r"|[「｢](?P<only>[^」｣\n]+)[」｣]"
)
# 앞 조문과 이어지는 나열: `「타법」 제6조, 제7조 및 제10조부터 제12조까지`
_LISTING = re.compile(
    r"(?:[\s,·ㆍ]|\([^)\n]*\)|및|또는|내지|부터|까지|와|과|중|제\d+[항호](?:의\d+)?"
    r"|같은 [조항]|본문|단서|[전후]단|각 호|에 대한 부분)*"
)
_PARENT_LAW = re.compile(r"[「｢]([^」｣\n]+)[」｣][ \t]*\(이하 [“\"]법[”\"]이라 한다\)")


def _cross_references(
    text: str,
    start: int,
    end: int,
    own: str,
    articles: Collection[str],
    laws: Mapping[str, str],
    law_articles: Mapping[str, Collection[str]],
) -> tuple[dict[str, Any], ...]:
    parent = _PARENT_LAW.search(text)
    found: dict[tuple[str | None, str], dict[str, Any]] = {}
    mentioned: str | None = None  # `같은 법`이 가리키는 법령
    previous: tuple[int, str | None] | None = None  # 직전 조문의 (끝 위치, 법령)
    for m in _REF.finditer(text, start, end):
        law = m["law"] or m["only"] or m["bare"]
        if law:
            mentioned = law
        elif m["same"] and mentioned:
            law = mentioned + (f" {m['sub'].strip()}" if m["sub"] else "")
        elif m["parent"] and parent:
            law = parent[1]
        elif previous and _LISTING.fullmatch(text, previous[0], m.start()):
            law = previous[1]
        previous = (m.end(), law) if m["ref"] else None
        ref = re.sub(r"[ \t]", "", m["ref"] or "")
        article = re.match(r"제\d+조(?:의\d+)?", ref)
        if law is None and article and article[0] == own.split(":")[-1]:
            continue
        # 뒤쪽 문장 하나 안에서 '준용' 여부를 본다.
        sentence = re.split(r"[.\n]", text[m.end() : end], maxsplit=1)[0]
        if law is None:
            in_corpus = bool(article and article[0] in articles)
        else:
            # 발췌해 실은 법령(민법 등)은 법령명만 보고 `있음`으로 판단하면 안 된다.
            known = law_articles.get(laws[law]) if law in laws else None
            in_corpus = law in laws and (article is None or known is None or article[0] in known)
        found.setdefault(
            (law, ref),
            {
                "ref": f"「{law}」 {ref}".strip() if law else ref,
                "kind": "준용" if "준용" in sentence else "참조",
                "in_corpus": in_corpus,
                **({"doc_key": laws[law]} if law and law in laws else {}),
            },
        )
    return tuple(found.values())


# ── 조립 ─────────────────────────────────────────────────────────────────────


def _unit(
    text: str, id_prefix: str, label: str, start: int, end: int, *numbers: str
) -> CitationUnit:
    path = ":".join((label, *numbers))
    para = next((n for n in numbers if n.endswith("항")), None)
    item = next((n for n in numbers if "호" in n), None)
    return CitationUnit(f"{id_prefix}:{path}", label, para, item, text[start:end], start, end)


def _pack(groups: list[list[_Part]], limit: int) -> list[tuple[int, int]]:
    """이웃한 항 묶음을 한도 안에서 합친다(`제5항에 따른 …` 같은 짧은 항이 홀로 남지 않게)."""
    spans: list[tuple[int, int]] = []
    for group in groups:
        start, end = group[0].start, group[-1].end
        if spans and end - spans[-1][0] <= limit:
            spans[-1] = (spans[-1][0], end)
        else:
            spans.append((start, end))
    return spans


def _structured(
    text: str,
    doc_type: str,
    id_prefix: str,
    known_laws: Mapping[str, str],
    law_articles: Mapping[str, Collection[str]],
) -> ChunkedDocument:
    sections = _sections(text, doc_type)
    if not any("조" in s.label for s in sections):
        if doc_type == "statute":
            raise LegalStructureError("조문(제N조)을 찾지 못했습니다")
        return _paragraph_windows(text, id_prefix, "문단")
    articles = {s.label for s in sections}
    units: list[CitationUnit] = []
    chunks: list[Chunk] = []

    for section in sections:
        label = section.label
        if section.special:
            for clause in _special_clauses(text, section):
                unit = _unit(text, id_prefix, clause.number, clause.start, clause.end)
                units.append(unit)
                refs = _cross_references(
                    text, clause.start, clause.end, "", articles, known_laws, law_articles
                )
                chunks.append(
                    Chunk(
                        unit.content,
                        clause.number,
                        clause.start,
                        clause.end,
                        (unit.canonical_id,),
                        True,
                        refs,
                    )
                )
            continue

        whole = _unit(text, id_prefix, label, section.start, section.end)
        paragraphs = _paragraphs(text, section)
        section_units = [whole]
        groups: list[list[_Part]] = []
        if paragraphs:
            for p in paragraphs:
                section_units.append(_unit(text, id_prefix, label, p.start, p.end, p.number))
                section_units += [
                    _unit(text, id_prefix, label, i.start, i.end, p.number, i.number)
                    for i in p.items
                ]
                if groups and _PROVISO.match(text[p.start : p.end].lstrip(_CIRCLED + " \t")):
                    groups[-1].append(p)
                else:
                    groups.append([p])
        elif label not in ("전문", "서명란"):
            section_units += [
                _unit(text, id_prefix, label, i.start, i.end, i.number)
                for i in _items(text, section.body, section.end)
            ]

        lead = f"{section.heading}\n" if section.heading else ""
        spans = [(section.start, section.end)]
        if len(whole.content) > MAX_ARTICLE_CHARS and len(groups) > 1:
            head_end = _trim(text, section.start, paragraphs[0].start)[1]
            lead += text[section.start : head_end] + "\n"
            spans = _pack(groups, MAX_ARTICLE_CHARS - len(lead))
            # 조 전체는 어느 청크에도 다 들어가지 않는다. 연결하면 프롬프트에 없던 항을 인용할 수
            # 있게 되므로 빼고, 항보다 앞에 본문이 있을 때만 그 부분을 조 단위로 남긴다.
            has_body = bool(text[section.body : head_end].strip())
            section_units[:1] = (
                [_unit(text, id_prefix, label, section.start, head_end)] if has_body else []
            )
        units += section_units
        for start, end in spans:
            chunks.append(
                Chunk(
                    lead + text[start:end],
                    label,
                    start,
                    end,
                    tuple(
                        u.canonical_id
                        for u in section_units
                        if (start <= u.char_start and u.char_end <= end)
                        or (len(spans) > 1 and u.char_start == section.start)
                    ),
                    False,
                    _cross_references(text, start, end, label, articles, known_laws, law_articles),
                )
            )
    return ChunkedDocument(units, chunks)


def _paragraph_windows(text: str, id_prefix: str, label: str) -> ChunkedDocument:
    """사건 문서: 문단 인용 단위 + 500~800자 겹침 청크."""
    spans = [m.span() for m in re.finditer(r"\S(?:.|\n(?!\s*\n))*", text)]
    if len(spans) == 1 and len(text) > _CASE_MAX:  # 빈 줄이 없는 문서(PDF 추출본 등)
        spans = [m.span() for m in re.finditer(r"\S.*", text)]
    units = []
    for n, (start, end) in enumerate(spans, 1):
        start, end = _trim(text, start, end)
        units.append(
            CitationUnit(f"{id_prefix}:{label}{n}", None, None, None, text[start:end], start, end)
        )

    paragraph_ends = {u.char_end for u in units}
    chunks: list[Chunk] = []
    start, last = _trim(text, 0, len(text))
    while start < last:
        end = min(start + _CASE_MAX, last)
        if end < last:
            window = range(end, start + _CASE_MIN, -1)
            end = next(
                (i for i in window if i in paragraph_ends),
                next(
                    (i for i in window if text[i - 1] in ".\n!?"),
                    next((i for i in window if text[i].isspace()), end),
                ),
            )
        c_start, c_end = _trim(text, start, end)
        inside = [
            u.canonical_id
            for u in units
            if _overlap(text, u, c_start, c_end) >= min(8, len(re.sub(r"\s", "", u.content)))
        ]
        chunks.append(Chunk(text[c_start:c_end], None, c_start, c_end, tuple(inside)))
        if end >= last:
            break
        # 겹침 시작점을 문장·어절 경계로 맞춘다.
        back = end - _CASE_OVERLAP
        start = next((i for i in range(back, end) if text[i - 1] in ".\n "), back)
    return ChunkedDocument(units, chunks)


def _overlap(text: str, unit: CitationUnit, start: int, end: int) -> int:
    return len(re.sub(r"\s", "", text[max(start, unit.char_start) : min(end, unit.char_end)]))


_HOLDINGS = re.compile(
    r"\A(?P<meta>\S[^\n]*)\n【판시사항】\n(?P<issues>.+?)\n【판결요지】\n(?P<rulings>.+?)\s*\Z",
    re.DOTALL,
)
_HOLDING_MARK = re.compile(r"^(?:\[(\d+)\]|([가나다라마바사아자차])\.)(?=\s)", re.MULTILINE)
_OPINION = re.compile(r"(?:다수|별개|반대|보충)의견")


def _holdings(text: str, label: str, start: int, end: int) -> dict[int, _Part]:
    """`[1]`·`가.` 로 나뉜 항목. 나뉘지 않았으면 0 번 하나."""
    parts: list[_Part] = []
    for m in _HOLDING_MARK.finditer(text, start, end):
        number = int(m[1]) if m[1] else "가나다라마바사아자차".index(m[2]) + 1
        if number != len(parts) + 1:
            raise LegalStructureError(f"{label} 번호가 이어지지 않습니다: {m[0].strip()}")
        parts.append(_Part(f"{label}{number}", m.start()))
    if not parts:
        return {0: _Part(label, *_trim(text, start, end))}
    if text[start : parts[0].start].strip():
        raise LegalStructureError(f"{label} 첫 번호 앞에 글이 있습니다")
    return dict(enumerate(_close(text, parts, end), 1))


def _precedent(
    text: str,
    id_prefix: str,
    known_laws: Mapping[str, str],
    law_articles: Mapping[str, Collection[str]],
) -> ChunkedDocument:
    """판결요지 항목마다 한 청크. 사건 표시와 같은 번호의 판시사항을 앞에 붙인다."""
    m = _HOLDINGS.match(text)
    if m is None:
        raise LegalStructureError("판시사항과 판결요지를 찾지 못했습니다")
    if _OPINION.search(text):
        # 반대의견이 판례의 법리로 인용되면 결론이 뒤집힌다.
        raise LegalStructureError("의견이 나뉜 판결요지는 싣지 않습니다")
    issues = _holdings(text, "판시사항", *m.span("issues"))
    rulings = _holdings(text, "판결요지", *m.span("rulings"))
    if issues.keys() != rulings.keys():
        raise LegalStructureError("판시사항과 판결요지의 번호가 다릅니다")
    units: list[CitationUnit] = []
    chunks: list[Chunk] = []
    for number, ruling in rulings.items():
        issue = issues[number]
        pair = [_unit(text, id_prefix, p.number, p.start, p.end) for p in (issue, ruling)]
        references = _cross_references(
            text, ruling.start, ruling.end, "", (), known_laws, law_articles
        )
        units += pair
        chunks.append(
            Chunk(
                f"{m['meta']}\n【판시사항】\n{pair[0].content}\n【판결요지】\n{pair[1].content}",
                ruling.number,
                ruling.start,
                ruling.end,
                tuple(u.canonical_id for u in pair),
                False,
                # 법령 이름 없는 `제6조` 는 어느 법인지 알 수 없다. `자료 없음` 으로 적으면
                # 실려 있는 조문까지 없는 것으로 읽힌다.
                tuple(r for r in references if r["ref"].startswith("「")),
            )
        )
    return ChunkedDocument(units, chunks)


def chunk_document(
    text: str,
    doc_type: DocType,
    id_prefix: str,
    known_laws: Mapping[str, str] | None = None,
    law_articles: Mapping[str, Collection[str]] | None = None,
) -> ChunkedDocument:
    """id_prefix 예: `statute:{doc_key}:{시행일}`, `contract:{doc_id}:v1`, `case_doc:{doc_id}:v1`,
    `precedent:{법원}:{사건번호}`.

    known_laws: 코퍼스에 있는 법령명 → doc_key.
    law_articles: doc_key → 실제로 실린 조 번호. 발췌본에 없는 조를 `있음`으로 적지 않는다.
    """
    if doc_type == "case_doc":
        return _paragraph_windows(text, id_prefix, "p")
    if doc_type == "precedent":
        return _precedent(text, id_prefix, known_laws or {}, law_articles or {})
    return _structured(text, doc_type, id_prefix, known_laws or {}, law_articles or {})
