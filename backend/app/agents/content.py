"""초안 본문의 구조, 단계별 LLM 출력 계약, 인용 연결과 판정."""

from __future__ import annotations

import hashlib
import itertools
import re
from collections import Counter
from collections.abc import Mapping, Sequence, Set
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from app.agents.entity_binding import to_aliases, unknown_tokens
from app.citations.verifier import Citation, CitationVerifier, RejectReason

MAX_PAIRS = 60
# 인용 없이 법령·조항·판례를 말하는 문단은 확인이 필요하다고 표시한다.
_LEGAL_MENTION = re.compile(
    r"제\s*\d+\s*조|법률|법령|시행령|판례|대법원"
    r"|(?:(?<![가-힣])[민상형세헌]|[가-힣]+[가-힣](?<![방불위편수용문기적입합]))법(?![적인원정])"
)


class _Output(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ── LLM 출력 계약 ────────────────────────────────────────────────────────────


class StructuredFacts(_Output):
    facts: list[str]
    dispute: str
    queries: list[str]
    missing_facts: list[str]


class Issue(_Output):
    title: str
    point: str


class IssueChecklist(_Output):
    issues: list[Issue]
    missing_facts: list[str]


class GeneratedParagraph(_Output):
    text: str
    citations: list[Citation]


class GeneratedSection(_Output):
    heading: str
    paragraphs: list[GeneratedParagraph]


class GeneratedDraft(_Output):
    title: str
    sections: list[GeneratedSection]


class Verdict(StrEnum):
    SUPPORTED = "SUPPORTED"
    INSUFFICIENT = "INSUFFICIENT"
    CONTRADICTED = "CONTRADICTED"


class PairVerdict(_Output):
    # 적힌 순서대로 생성된다. 판정을 먼저 쓰면 뒤에 쓴 이유와 어긋나는 일이 있었다.
    n: int
    reason: str
    verdict: Verdict


class PairVerdicts(_Output):
    results: list[PairVerdict]


# ── 저장하는 초안 ────────────────────────────────────────────────────────────


class DraftCitation(_Output):
    id: str
    document_id: str
    canonical_citation_id: str
    quoted_text: str  # 기준본 원문 그대로
    quote: str  # 초안과 같은 별칭으로 바꾼 표시용 구절
    char_start: int
    char_end: int
    span_sha256: str
    verdict: Verdict | None = None  # None: 독립 재검증 전
    reason: str = ""


ParagraphStatus = Literal[
    "unchecked", "supported", "insufficient", "contradicted", "needs_source", "uncited"
]


class DraftParagraph(_Output):
    text: str
    citations: list[DraftCitation]
    status: ParagraphStatus = "unchecked"


class DraftSection(_Output):
    heading: str
    paragraphs: list[DraftParagraph]


class ExcludedParagraph(_Output):
    """근거를 확인하지 못해 본문에서 뺀 문단. 경고 영역에만 보여 준다."""

    text: str
    reason: str


class DraftContent(_Output):
    title: str
    sections: list[DraftSection]
    excluded: list[ExcludedParagraph]
    missing_facts: list[str]

    def citations(self) -> list[tuple[DraftParagraph, DraftCitation]]:
        return [(p, c) for s in self.sections for p in s.paragraphs for c in p.citations]


def _display(quoted_text: str, aliases: Mapping[str, str] | None) -> str:
    return quoted_text if aliases is None else to_aliases(quoted_text, aliases)


# ── 1차: 생성 직후 인용 연결 ─────────────────────────────────────────────────


def link_citations(
    generated: GeneratedDraft,
    verifier: CitationVerifier,
    binding: Mapping[str, Mapping[str, str]],
    known: Set[str],
    missing_facts: Sequence[str],
    default_title: str,
) -> tuple[DraftContent, list[RejectReason]]:
    """자료와 글자까지 맞는 인용만 남긴다. 붙인 인용이 모두 틀린 문단은 본문에서 뺀다."""
    rejected: list[RejectReason] = []
    excluded: list[ExcludedParagraph] = []
    sections = []
    count = 0
    for section in generated.sections:
        paragraphs = []
        for item in section.paragraphs:
            if not item.text.strip():
                continue
            if unknown_tokens(item.text, known):
                excluded.append(ExcludedParagraph(text=item.text, reason="UNKNOWN_ALIAS"))
                continue
            citations = []
            for raw in item.citations:
                found = verifier.check(raw)
                if isinstance(found, RejectReason):
                    rejected.append(found)
                    continue
                count += 1
                citations.append(
                    DraftCitation(
                        id=f"c{count}",
                        document_id=str(found.document_id),
                        canonical_citation_id=found.canonical_citation_id,
                        quoted_text=found.quoted_text,
                        quote=_display(found.quoted_text, binding.get(str(found.document_id))),
                        char_start=found.char_start,
                        char_end=found.char_end,
                        span_sha256=found.span_sha256,
                    )
                )
            if item.citations and not citations:
                excluded.append(ExcludedParagraph(text=item.text, reason="CITATION_REJECTED"))
                continue
            paragraphs.append(DraftParagraph(text=item.text, citations=citations))
        if paragraphs:
            heading = "" if unknown_tokens(section.heading, known) else section.heading
            sections.append(DraftSection(heading=heading, paragraphs=paragraphs))
    title = default_title if unknown_tokens(generated.title, known) else generated.title
    return (
        DraftContent(
            title=title.strip() or default_title,
            sections=sections,
            excluded=excluded,
            missing_facts=list(missing_facts),
        ),
        rejected,
    )


# ── 재검증 ───────────────────────────────────────────────────────────────────


def recheck_sources(
    content: DraftContent, texts: Mapping[str, str], binding: Mapping[str, Mapping[str, str]]
) -> tuple[DraftContent, int]:
    """저장된 인용이 지금도 기준본과 글자까지 같은지 다시 본다(토큰 0). texts: 허용된 문서만."""

    def holds(c: DraftCitation) -> bool:
        source = texts.get(c.document_id)
        return (
            source is not None
            and 0 <= c.char_start < c.char_end <= len(source)
            and source[c.char_start : c.char_end] == c.quoted_text
            and hashlib.sha256(c.quoted_text.encode()).hexdigest() == c.span_sha256
            # 2차 검증과 화면은 별칭으로 바꾼 구절을 쓴다.
            and c.quote == _display(c.quoted_text, binding.get(c.document_id))
        )

    removed = 0
    excluded = list(content.excluded)
    sections = []
    for section in content.sections:
        paragraphs = []
        for p in section.paragraphs:
            kept = [c for c in p.citations if holds(c)]
            removed += len(p.citations) - len(kept)
            if p.citations and not kept:
                excluded.append(ExcludedParagraph(text=p.text, reason="CITATION_REJECTED"))
            else:
                paragraphs.append(p.model_copy(update={"citations": kept}))
        if paragraphs:
            sections.append(DraftSection(heading=section.heading, paragraphs=paragraphs))
    return content.model_copy(update={"sections": sections, "excluded": excluded}), removed


_SEVERITY = {Verdict.SUPPORTED: 0, Verdict.INSUFFICIENT: 1, Verdict.CONTRADICTED: 2}


def apply_verdicts(content: DraftContent, verdicts: Sequence[PairVerdict]) -> DraftContent:
    """판정을 인용에 붙인다. 빠진 판정은 근거 부족, 엇갈린 판정은 나쁜 쪽으로 본다."""
    worst: dict[int, PairVerdict] = {}
    for v in verdicts:
        if v.n not in worst or _SEVERITY[v.verdict] > _SEVERITY[worst[v.n].verdict]:
            worst[v.n] = v
    n = 0
    sections = []
    for section in content.sections:
        paragraphs = []
        for p in section.paragraphs:
            citations = []
            for c in p.citations:
                n += 1
                found = worst.get(n)
                citations.append(
                    c.model_copy(
                        update={
                            "verdict": found.verdict if found else Verdict.INSUFFICIENT,
                            "reason": found.reason if found else "독립 검증 결과가 없습니다",
                        }
                    )
                )
            paragraphs.append(
                DraftParagraph(text=p.text, citations=citations, status=_status(p.text, citations))
            )
        sections.append(DraftSection(heading=section.heading, paragraphs=paragraphs))
    return content.model_copy(update={"sections": sections})


def _status(text: str, citations: Sequence[DraftCitation]) -> ParagraphStatus:
    if not citations:
        return "needs_source" if _LEGAL_MENTION.search(text) else "uncited"
    verdicts = {c.verdict for c in citations}
    if Verdict.CONTRADICTED in verdicts:
        return "contradicted"
    return "supported" if verdicts == {Verdict.SUPPORTED} else "insufficient"


def report(content: DraftContent, rejected: int) -> dict[str, Any]:
    pairs = content.citations()
    return {
        "citations": len(pairs),
        "rejected": rejected,
        "excluded_paragraphs": len(content.excluded),
        "verdicts": dict(Counter(c.verdict for _, c in pairs if c.verdict)),
        "paragraphs": dict(Counter(p.status for s in content.sections for p in s.paragraphs)),
    }


# ── 직접 수정 ────────────────────────────────────────────────────────────────


class EditedParagraph(_Output):
    text: str
    citation_ids: list[str]


class EditedSection(_Output):
    heading: str
    paragraphs: list[EditedParagraph]


class EditedDraft(_Output):
    title: str
    sections: list[EditedSection]

    def texts(self) -> list[str]:
        return [
            self.title,
            *(s.heading for s in self.sections),
            *(p.text for s in self.sections for p in s.paragraphs),
        ]


def apply_edit(current: DraftContent, edited: EditedDraft) -> DraftContent:
    """글은 자유롭게 고치되 인용은 이미 확인된 것만 다시 쓸 수 있다. 판정과 id 는 새로 매긴다."""
    ids = itertools.count(1)
    known = {
        c.id: c.model_copy(update={"verdict": None, "reason": ""}) for _, c in current.citations()
    }
    return DraftContent(
        title=edited.title,
        sections=[
            DraftSection(
                heading=s.heading,
                paragraphs=[
                    DraftParagraph(
                        text=p.text,
                        citations=[
                            known[i].model_copy(update={"id": f"c{next(ids)}"})
                            for i in dict.fromkeys(p.citation_ids)
                        ],
                    )
                    for p in s.paragraphs
                ],
            )
            for s in edited.sections
        ],
        excluded=current.excluded,
        missing_facts=current.missing_facts,
    )
