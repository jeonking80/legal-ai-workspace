"""법률 문서 → 검색 청크 + 인용 단위 (N:M).

불변식: 모든 인용 단위와 청크 본문 구간은 `text[char_start:char_end] == content` 이다.
(분할된 조문 청크만 앞에 조 제목을 덧붙이므로 `body` 로 구간을 비교한다.)
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

from app.core.errors import AppError

DocType = Literal["statute", "contract", "case_doc"]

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
_APPENDIX = re.compile(
    r"^[ \t]*[\[<【(]?[ \t]*별[ \t]*표[ \t]*(\d+)?[ \t]*[\]>】)]?.*$", re.MULTILINE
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
    rf"^[ \t]*(?:제?(\d+)[.):항][ \t]*|\((\d+)\)[ \t]*|([{_CIRCLED}])[ \t]*|[-·•][ \t]+)(?=\S)",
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
    events += [(m.start(), m.end(), "heading", (0, 0)) for m in _HEADING.finditer(text)]
    events += [
        (m.start(), m.end(), "appendix", (int(m[1] or 0), 0)) for m in _APPENDIX.finditer(text)
    ]
    events.sort()

    sections: list[_Section] = []
    if events and text[: events[0][0]].strip() and doc_type == "contract":
        # 당사자·목적물 표시는 대개 제1조 앞에 있다.
        sections.append(_Section("전문", 0, 0, events[0][0]))
    prefix, last, addenda, appendix = "", (0, 0), 0, 0
    open_section: _Section | None = None
    for start, end, kind, number in events:
        if kind == "article":
            if number <= last:
                continue  # 줄 첫머리에 온 본문 속 참조
            last = number
            label = prefix + f"제{number[0]}조" + (f"의{number[1]}" if number[1] else "")
            section = _Section(label, start, end)
        elif kind == "addenda":
            addenda += 1
            prefix, last = f"부칙{addenda}:", (0, 0)
            section = _Section(f"부칙{addenda}", start, end)
        elif kind == "appendix":
            appendix = number[0] or appendix + 1
            section = _Section(f"별표{appendix}", start, end)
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

_REF = re.compile(
    r"(?:「(?P<law>[^」\n]+)」|(?P<same>같은 법|동법))?[ \t]*"
    r"(?P<ref>제\d+조(?:의\d+)?(?:제\d+항)?(?:제\d+호)?)"
    r"|「(?P<only>[^」\n]+)」"
)


def _cross_references(
    text: str, start: int, end: int, own: str, articles: Collection[str], laws: Mapping[str, str]
) -> tuple[dict[str, Any], ...]:
    found: dict[tuple[str | None, str], dict[str, Any]] = {}
    current_law: str | None = None
    for m in _REF.finditer(text, start, end):
        law = m["law"] or m["only"]
        if law:
            current_law = law
        elif m["same"]:
            law = current_law
        ref = m["ref"] or ""
        article = re.match(r"제\d+조(?:의\d+)?", ref)
        if law is None and article and article[0] == own.split(":")[-1]:
            continue
        # 뒤쪽 문장 하나 안에서 '준용' 여부를 본다.
        sentence = re.split(r"[.\n]", text[m.end() : end], maxsplit=1)[0]
        in_corpus = law in laws if law else bool(article and article[0] in articles)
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


def _structured(
    text: str, doc_type: str, id_prefix: str, known_laws: Mapping[str, str]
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
                refs = _cross_references(text, clause.start, clause.end, "", articles, known_laws)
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
        elif label != "전문":
            section_units += [
                _unit(text, id_prefix, label, i.start, i.end, i.number)
                for i in _items(text, section.body, section.end)
            ]
        units += section_units

        def add_chunk(
            start: int,
            end: int,
            lead: str,
            current: _Section = section,
            candidates: list[CitationUnit] = section_units,
        ) -> None:
            inside = [u for u in candidates if start <= u.char_start and u.char_end <= end]
            chunks.append(
                Chunk(
                    lead + text[start:end],
                    current.label,
                    start,
                    end,
                    tuple(u.canonical_id for u in inside),
                    False,
                    _cross_references(text, start, end, current.label, articles, known_laws),
                )
            )

        if len(whole.content) <= MAX_ARTICLE_CHARS or len(groups) < 2:
            add_chunk(section.start, section.end, "")
        else:
            lead = text[section.start : paragraphs[0].start].strip() + "\n"
            for group in groups:
                add_chunk(group[0].start, group[-1].end, lead)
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


def chunk_document(
    text: str,
    doc_type: DocType,
    id_prefix: str,
    known_laws: Mapping[str, str] | None = None,
) -> ChunkedDocument:
    """id_prefix 예: `statute:{doc_key}:{시행일}`, `contract:{doc_id}:v1`, `case_doc:{doc_id}:v1`.

    known_laws: 코퍼스에 있는 법령명 → doc_key.
    """
    if doc_type == "case_doc":
        return _paragraph_windows(text, id_prefix, "p")
    return _structured(text, doc_type, id_prefix, known_laws or {})
