"""초안 단계별로 지시문(app.aiconfig.templates)에 이어 붙이는 자료."""

from __future__ import annotations

import json
from collections.abc import Sequence
from itertools import groupby

from app.agents.content import DraftContent, Issue
from app.qa.service import escape_tags, render_sources
from app.retrieval.search import RetrievedChunk

# 초안의 자료 선별(app.agents.workflow)이나 고정 문구를 바꾸면 올린다. 평가 조건에 남아, 앞서 잰 평가를
# 운영 전환의 근거로 쓰지 못하게 한다.
PROMPT_VERSION = "draft-v8"
DOC_NAMES = {"notice": "내용증명", "review_opinion": "계약 검토 의견서"}

RETRY_NOTE = "\n\n앞선 응답이 정해진 형식에 맞지 않았습니다. 스키마에 맞는 JSON 만 출력하세요."


def _tag(name: str, body: str) -> str:
    return f"<{name}>\n{escape_tags(body)}\n</{name}>"


def _lines(items: Sequence[str]) -> str:
    return "\n".join(f"- {i}" for i in items)


def facts_prompt(doc_type: str, facts: str, attached: Sequence[RetrievedChunk]) -> str:
    parts = [f"작성할 문서: {DOC_NAMES[doc_type]}", _tag("facts", facts)]
    if attached:
        parts.append(_tag("attached", "\n\n".join(f"[{c.title}]\n{c.content}" for c in attached)))
    return "\n".join(parts)


def issues_prompt(
    doc_type: str,
    facts: Sequence[str],
    missing: Sequence[str],
    chunks: Sequence[RetrievedChunk],
) -> str:
    return "\n".join(
        [
            f"작성할 문서: {DOC_NAMES[doc_type]}",
            render_sources(chunks),
            _tag("facts", _lines(facts)),
            _tag("missing_facts", _lines(missing)),
        ]
    )


def draft_prompt(
    doc_type: str,
    facts: Sequence[str],
    issues: Sequence[Issue],
    missing: Sequence[str],
    chunks: Sequence[RetrievedChunk],
    *,
    previous: DraftContent | None = None,
    feedback: str | None = None,
    instruction: str | None = None,
) -> str:
    parts = [
        f"작성할 문서: {DOC_NAMES[doc_type]}",
        render_sources(chunks),
        _tag("facts", _lines(facts)),
        _tag("issues", _lines([f"{i.title}: {i.point}" for i in issues])),
        _tag("missing_facts", _lines(missing)),
    ]
    if previous is not None:
        body = "\n\n".join(
            "\n".join([s.heading, *(p.text for p in s.paragraphs)]) for s in previous.sections
        )
        parts.append(_tag("previous_draft", f"{previous.title}\n\n{body}"))
        parts.append(_tag("reviewer_feedback", feedback or "없음"))
        parts.append(_tag("instruction", instruction or "없음"))
    return "\n".join(parts)


def verify_prompt(pairs: Sequence[tuple[str, str, str]]) -> str:
    """pairs: (주장, 확인된 출처, 구절). 한 문단의 인용은 함께 보여 준다."""
    items = [
        {
            "claim": claim,
            "evidence": [{"n": n, "source": s, "snippet": q} for n, (_, s, q) in group],
        }
        for claim, group in groupby(enumerate(pairs, 1), key=lambda pair: pair[1][0])
    ]
    return _tag("pairs", json.dumps(items, ensure_ascii=False, indent=1))
