"""문서마다 따로 매긴 가명(`[인물A]`)을 초안 전체에서 하나뿐인 별칭으로 잇는다.

문서1의 `[인물A]` 와 문서2의 `[인물A]` 는 다른 사람일 수 있다. 인물은 사용자가 역할을 정해야 하고,
주소·연락처 등은 따로 합치지 않는 한 `[문서1:주소1]` 처럼 출처를 붙여 구분한다.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence, Set
from dataclasses import dataclass

from app.core.errors import AppError
from app.pii.engine import PiiKind

FACTS = "facts"
FACTS_LABEL = "사실관계"
_TOKEN = re.compile(rf"\[({'|'.join(PiiKind)})(?:[A-Z]+|\d+)\]")
# 원문에 별칭과 같은 모양이 있으면 어느 쪽인지 가릴 수 없다.
_ALIAS_LIKE = re.compile(r"\[(?:케이스|사실관계|문서\d+):[^\[\]\n]*\]")
# 검토 의견·수정 지시의 가명. 누구인지 정해진 적이 없어 초안에 옮기면 안 된다.
_NOTE_TOKEN = re.compile(r"\[(?:의견|지시):[^\[\]\n]*\]")
# 자유 입력을 받으면 별칭에 실명이 들어갈 수 있어 정해진 역할만 쓴다.
CASE_ROLES: dict[PiiKind, tuple[str, ...]] = {
    PiiKind.PERSON: (
        "임대인",
        "임차인",
        "공동임차인",
        "전차인",
        "보증인",
        "대리인",
        "공인중개사",
        "기타인물",
    ),
    PiiKind.ADDRESS: ("목적물주소", "주소"),
    PiiKind.CONTACT: ("연락처",),
    PiiKind.ACCOUNT: ("계좌",),
    PiiKind.ID_NUMBER: ("식별번호",),
}


class BindingError(AppError):
    code = "INVALID_BINDING"
    http_status = 422


class PersonBindingRequiredError(BindingError):
    code = "PERSON_BINDING_REQUIRED"


class DuplicateAliasError(BindingError):
    code = "DUPLICATE_ALIAS_IN_DOCUMENT"


class ReservedTokenError(BindingError):
    code = "RESERVED_TOKEN_IN_TEXT"


@dataclass(frozen=True)
class BindingSource:
    key: str  # FACTS 또는 문서 id
    label: str  # `사실관계`, `문서1`
    text: str


def tokens_in(text: str) -> dict[str, PiiKind]:
    return {m[0]: PiiKind(m[1]) for m in _TOKEN.finditer(text)}


def _check_case_alias(alias: str, kind: PiiKind) -> None:
    roles = "|".join(CASE_ROLES[kind])
    if not re.fullmatch(rf"\[케이스:(?:{roles})[1-9][0-9]?\]", alias):
        raise BindingError(f"{kind.value} 가명에 쓸 수 없는 별칭입니다")


def check_reserved(sources: Sequence[BindingSource]) -> None:
    for source in sources:
        if _ALIAS_LIKE.search(source.text):
            raise ReservedTokenError(
                f"{source.label}에 별칭으로 쓰는 표기([케이스:…] 등)가 이미 들어 있습니다"
            )


def bind(
    sources: Sequence[BindingSource], chosen: Mapping[str, Mapping[str, str]]
) -> dict[str, dict[str, str]]:
    """출처별 {문서 가명: 별칭}. chosen 은 사용자가 정한 것만 담는다."""
    if set(chosen) - {s.key for s in sources}:
        raise BindingError("이 초안에 없는 문서의 매칭이 들어 있습니다")
    check_reserved(sources)
    bound: dict[str, dict[str, str]] = {}
    for source in sources:
        tokens = tokens_in(source.text)
        picks = chosen.get(source.key, {})
        if set(picks) - tokens.keys():
            raise BindingError(f"{source.label}에 없는 가명의 매칭이 들어 있습니다")
        missing = [t for t, k in tokens.items() if k is PiiKind.PERSON and t not in picks]
        if missing:
            raise PersonBindingRequiredError(
                f"{source.label}의 인물이 누구인지 정해 주세요: {', '.join(missing)}"
            )
        for token, alias in picks.items():
            _check_case_alias(alias, tokens[token])
        aliases = {t: picks.get(t, f"[{source.label}:{t[1:-1]}]") for t in tokens}
        if len(set(aliases.values())) != len(aliases):
            raise DuplicateAliasError(
                f"{source.label}의 서로 다른 가명을 같은 대상으로 묶을 수 없습니다"
            )
        bound[source.key] = aliases
    return bound


def to_aliases(text: str, aliases: Mapping[str, str]) -> str:
    """문서 가명 → 별칭(프롬프트에 넣기 직전). 역방향은 CitationVerifier 의 alias_maps 가 맡는다."""
    return _TOKEN.sub(lambda m: aliases[m[0]], text)


def unknown_tokens(text: str, known: Set[str]) -> set[str]:
    """이 초안에 없는 별칭·가명. LLM 이 지어냈거나 사용자가 잘못 적은 것이다."""
    found = {m[0] for p in (_TOKEN, _ALIAS_LIKE, _NOTE_TOKEN) for m in p.finditer(text)}
    return found - known
