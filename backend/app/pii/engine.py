"""PII 탐지(정규식 + 로컬 NER)와 가명 치환.

원본 ↔ 가명 대응표는 어디에도 반환·저장하지 않는다.
"""

from __future__ import annotations

import logging
import re
import time
from bisect import bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import accumulate
from pathlib import Path
from typing import Any, Protocol, Self

import re2
import yaml

from app.core.errors import AppError
from app.core.model_files import PinnedModel
from app.pii import patterns

logger = logging.getLogger(__name__)
# 문서 하나에서 예외 표현을 찾는 데 쓰는 시간
ALLOW_SECONDS = 5.0


class PiiEngineUnavailableError(AppError):
    code = "PII_ENGINE_UNAVAILABLE"
    http_status = 503


class InvalidPiiSpanError(AppError):
    code = "INVALID_PII_SPAN"
    http_status = 422


class InvalidPiiRuleError(AppError):
    code = "INVALID_PII_RULE"
    http_status = 422


class PiiKind(StrEnum):
    PERSON = "인물"
    CONTACT = "연락처"
    ADDRESS = "주소"
    ACCOUNT = "계좌"
    ID_NUMBER = "식별번호"  # 주민·사업자·카드·면허·여권번호, 생년월일


@dataclass(frozen=True, order=True)
class PiiSpan:
    start: int
    end: int
    kind: PiiKind


class NerModel(Protocol):
    """로컬 추론 전용. 인물·주소 구간을 돌려준다."""

    def find(self, text: str) -> list[PiiSpan]: ...


class NerConfig(PinnedModel):
    config: str

    @classmethod
    def load(cls, path: Path) -> Self:
        return cls.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def load_ner(path: Path, models_dir: Path) -> NerModel:
    """모델이 없거나 손상되면 정규식만으로 우회하지 않고 막는다."""
    config = NerConfig.load(path)
    try:
        from app.pii.ner_onnx import OnnxNer

        directory = config.verify(models_dir)
        return OnnxNer(
            directory / config.model, directory / config.tokenizer, directory / config.config
        )
    except Exception as err:
        raise PiiEngineUnavailableError(
            "개인정보 탐지 모델을 불러올 수 없어 문서를 받을 수 없습니다"
        ) from err


@dataclass(frozen=True)
class PiiRules:
    """화면에서 바꿀 수 있는 예외. 완전히 포함된 탐지 결과를 버릴 표현과, 이름이 아닌 낱말."""

    # 표준 re 는 식 하나로 서버를 멈출 수 있어 되짚기가 없는 re2 만 쓴다.
    allow_patterns: tuple[Any, ...]
    not_person: frozenset[str]

    @classmethod
    def build(cls, allow_patterns: Iterable[str], not_person: Iterable[str]) -> PiiRules:
        options = re2.Options()
        options.log_errors = False
        compiled = []
        for pattern in allow_patterns:
            try:
                rule = re2.compile(pattern, options)
            except re2.error as err:
                raise InvalidPiiRuleError(f"쓸 수 없는 식입니다: {pattern}") from err
            if rule.search(""):
                raise InvalidPiiRuleError(f"빈 글에도 맞는 식은 쓸 수 없습니다: {pattern}")
            compiled.append(rule)
        return cls(tuple(compiled), frozenset(not_person))

    def allowed(self, text: str) -> list[tuple[int, int]]:
        """re2 도 찾기 한 번만 글 길이에 비례한다. 되풀이해 찾는 시간은 여기서 막는다.

        다 찾지 못하면 예외가 덜 적용될 뿐이라 더 많이 가리는 쪽이 된다.
        """
        found: list[tuple[int, int]] = []
        deadline = time.monotonic() + ALLOW_SECONDS
        for pattern in self.allow_patterns:
            if time.monotonic() > deadline:
                break
            for m in pattern.finditer(text):
                if time.monotonic() > deadline:
                    break
                if m.start() < m.end():
                    found.append(m.span())
        if time.monotonic() > deadline:
            logger.warning("개인정보 예외 표현을 찾는 시간이 한도를 넘었습니다")
        return found


def _covers(spans: Iterable[tuple[int, int]]) -> Callable[[int, int], bool]:
    """어느 한 구간에 완전히 들어가는지 묻는 함수. 구간을 합치면 두 예외에 걸친 것까지 빠진다."""
    ordered = sorted(spans)
    starts = [start for start, _ in ordered]
    furthest = list(accumulate((end for _, end in ordered), max))

    def covered(start: int, end: int) -> bool:
        i = bisect_right(starts, start)
        return i > 0 and end <= furthest[i - 1]

    return covered


@dataclass(frozen=True)
class MaskedText:
    text: str
    counts: dict[str, int] = field(default_factory=dict)  # 유형별 치환 건수(감사 로그용)


# ── 이름 문맥 ────────────────────────────────────────────────────────────────

_SURNAMES = (
    "김이박최정강조윤장임한오서신권황안송류전홍고문양손배백허유남심노하곽성차주우구민진지엄채원천방"
    "공현함변염여추도소석선설마길연위표명기반왕금옥육인맹제모탁국어은편용"
)
_NAME = rf"(?:(?:남궁|황보|제갈|사공|선우|독고)[가-힣]{{1,2}}|[{_SURNAMES}][가-힣]{{1,3}})"
_LABELED_NAME = re.compile(
    r"(?:(?:임대인|임차인|전대인|전차인|대리인|보증인|매도인|매수인|공인중개사|신청인|피신청인"
    r"|원고|피고|예금주|소유자|대표자|대표|갑|을)[ \t]*(?:\([^)\n]{1,8}\))?[ \t]*[:：|]"
    r"|(?:성[ \t]*명|이[ \t]*름|예금주)[ \t]*[:：|)]?)"
    rf"[ \t]*({_NAME})(?![가-힣])"
)
_HONORIFIC_NAME = re.compile(rf"(?<![가-힣])({_NAME})[ \t]?(?:씨|님)(?![가-힣]{{2}})")

_DATE = (
    r"(?:(?:19|20)?\d{2}[ \t]?(?:[.\-/]|년)[ \t]?\d{1,2}[ \t]?(?:[.\-/]|월)[ \t]?\d{1,2}[ \t]?일?"
    r"|(?:19|20)\d{6}|\d{6})(?!\d)"
)
_BIRTH = (
    re.compile(
        r"(?:생[ \t]*년[ \t]*월[ \t]*일|출생(?:일자?|연월일)?|생일|주민등록번호)"
        rf"[^\d\n]{{0,8}}({_DATE})"
    ),
    re.compile(rf"(?<![\d.\-])({_DATE})[.]?[ \t]?(?:출생|생(?![가-힣]{{2}}))"),
)
_NAME_THEN_DATE = re.compile(
    rf"(?<![가-힣])([가-힣]{{2,5}})[ \t]?\([ \t]*({_DATE})[^)\n\d]{{0,6}}\)"
)


def _tidy_name(text: str, span: PiiSpan) -> PiiSpan:
    """모델이 이름의 뒷글자만 잡거나 날인 표시까지 잡은 경우를 바로잡는다."""
    if span.kind is not PiiKind.PERSON:
        return span
    start, end = span.start, span.end
    seal = re.search(r"[ \t]+\(?(?:인|印)\)?$", text[start:end])
    if seal:
        end = start + seal.start()
    word = re.search(r"[가-힣]+$", text[:start][-10:])
    if word and re.match(r"[가-힣]", text[start:end]) and len(word[0]) + end - start <= 4:
        start -= len(word[0])
    return PiiSpan(start, end, span.kind)


def _overlaps(a: PiiSpan, b: PiiSpan) -> bool:
    return a.start < b.end and b.start < a.end


class PiiEngine:
    def __init__(self, ner: NerModel, rules: PiiRules) -> None:
        self._ner = ner
        self._rules = rules

    def detect(self, text: str) -> list[PiiSpan]:
        """겹치지 않는 구간을 위치 순서로 돌려준다."""
        try:
            ner_spans = self._ner.find(text)
        except Exception as err:
            raise PiiEngineUnavailableError("개인정보 탐지 모델 실행에 실패했습니다") from err
        confirmed, candidates = self._deterministic(text)
        candidates += [_tidy_name(text, s) for s in ner_spans if s.start < s.end]

        allowed = _covers(self._rules.allowed(text))
        candidates = [
            s
            for s in candidates
            if not allowed(s.start, s.end)
            and not (s.kind is PiiKind.PERSON and not self._is_name(text[s.start : s.end]))
        ]
        spans = confirmed + candidates
        spans += self._repeat_names(text, spans)
        # 사람 이름으로 확정된 뒤에만 보므로 일반 날짜 예외를 적용하지 않는다.
        spans += self._birth_dates_after(text, spans)
        existing = [m.span() for m in _TOKEN.finditer(text)]
        spans = [s for s in spans if not any(s.start < b and a < s.end for a, b in existing)]
        return _merge(spans)

    def _is_name(self, name: str) -> bool:
        # 모델이 긴 문맥에서 `차임`의 `차`처럼 한 글자만 잡는 오탐(이름 뒷글자는 앞에서 복원됨)
        if re.fullmatch(r"[가-힣]", name):
            return False
        # 끝부분만 비교하면 `김현재` 같은 실제 이름을 놓치므로 낱말 전체가 같을 때만 뺀다.
        bare = re.sub(r"(?<=..)(?:은|는|이|가|을|를|과|와|의|도)$", "", name)
        return name not in self._rules.not_person and bare not in self._rules.not_person

    def _deterministic(self, text: str) -> tuple[list[PiiSpan], list[PiiSpan]]:
        """(형식·문맥으로 확인된 것, Allowlist 를 적용할 후보)"""
        confirmed = [
            PiiSpan(start, end, PiiKind(kind)) for start, end, kind in patterns.find_numbers(text)
        ]
        for pattern in _BIRTH:
            confirmed += [PiiSpan(*m.span(1), PiiKind.ID_NUMBER) for m in pattern.finditer(text)]
        for m in _NAME_THEN_DATE.finditer(text):
            if re.fullmatch(_NAME, m[1]) and self._is_name(m[1]):
                confirmed.append(PiiSpan(*m.span(1), PiiKind.PERSON))
                confirmed.append(PiiSpan(*m.span(2), PiiKind.ID_NUMBER))
        candidates = [
            PiiSpan(start, end, PiiKind.ADDRESS) for start, end in patterns.find_addresses(text)
        ]
        for pattern in (_LABELED_NAME, _HONORIFIC_NAME):
            candidates += [
                PiiSpan(*m.span(1), PiiKind.PERSON) for m in pattern.finditer(text) if m[1]
            ]
        return confirmed, candidates

    @staticmethod
    def _birth_dates_after(text: str, spans: Iterable[PiiSpan]) -> list[PiiSpan]:
        found = []
        for span in spans:
            if span.kind is PiiKind.PERSON:
                m = re.compile(rf"[ \t]?\([ \t]*({_DATE})").match(text, span.end)
                if m:
                    found.append(PiiSpan(*m.span(1), PiiKind.ID_NUMBER))
        return found

    @staticmethod
    def _repeat_names(text: str, spans: Iterable[PiiSpan]) -> list[PiiSpan]:
        """한 번 찾은 이름은 문서의 다른 곳에서도 모두 가린다."""
        names = {text[s.start : s.end] for s in spans if s.kind is PiiKind.PERSON}
        found = []
        for name in names:
            if len(name) < 2:
                continue
            # 두 글자 이름은 다른 낱말의 앞부분일 수 있어 뒤에 조사·경계가 올 때만 본다.
            tail = (
                r"(?![가-힣])|(?=(?:은|는|이|가|을|를|과|와|의|에게|씨|님)(?![가-힣]))"
                if len(name) == 2
                else ""
            )
            for m in re.finditer(rf"(?<![가-힣]){re.escape(name)}(?:{tail})", text):
                found.append(PiiSpan(m.start(), m.end(), PiiKind.PERSON))
        return found


def _merge(spans: Iterable[PiiSpan]) -> list[PiiSpan]:
    """겹치면 하나로 합친다. 유형은 더 긴 쪽을 따른다(가려지지 않는 글자가 남지 않게)."""
    merged: list[tuple[PiiSpan, int]] = []
    for span in sorted(set(spans)):
        length = span.end - span.start
        if merged and _overlaps(merged[-1][0], span):
            last, longest = merged[-1]
            kind = span.kind if length > longest else last.kind
            merged[-1] = (
                PiiSpan(last.start, max(last.end, span.end), kind),
                max(length, longest),
            )
        else:
            merged.append((span, length))
    return [span for span, _ in merged]


# ── 가명 치환 ────────────────────────────────────────────────────────────────

_TOKEN = re.compile(rf"\[({'|'.join(PiiKind)})([A-Z]+|\d+)\]")


def _letters(n: int) -> str:
    out = ""
    while n:
        n, rest = divmod(n - 1, 26)
        out = chr(65 + rest) + out
    return out


def _index(label: str) -> int:
    if label.isdigit():
        return int(label)
    value = 0
    for ch in label:
        value = value * 26 + ord(ch) - 64
    return value


def _surface(kind: PiiKind, value: str) -> str:
    """같은 대상으로 볼 표면형. 구분 기호 차이는 무시한다."""
    if kind in (PiiKind.ACCOUNT, PiiKind.ID_NUMBER, PiiKind.CONTACT) and "@" not in value:
        digits = re.sub(r"\D", "", value)
        return re.sub(r"^82", "0", digits) if kind is PiiKind.CONTACT else digits or value
    return re.sub(r"[\s,]", "", value).lower()


def mask(text: str, spans: Sequence[PiiSpan]) -> MaskedText:
    """검수로 확정된 구간을 `[인물A]`, `[주소1]` 형태로 바꾼다."""
    ordered = sorted(spans)
    for i, span in enumerate(ordered):
        if not 0 <= span.start < span.end <= len(text):
            raise InvalidPiiSpanError("마스킹 구간이 문서 범위를 벗어났습니다")
        if i and _overlaps(ordered[i - 1], span):
            raise InvalidPiiSpanError("마스킹 구간이 서로 겹칩니다")
    # 원문에 이미 같은 모양의 토큰이 있으면 그 다음 번호부터 써서 섞이지 않게 한다.
    used = {kind: 0 for kind in PiiKind}
    for m in _TOKEN.finditer(text):
        kind = PiiKind(m[1])
        used[kind] = max(used[kind], _index(m[2]))
    tokens: dict[tuple[PiiKind, str], str] = {}
    counts: dict[str, int] = {}
    out: list[str] = []
    position = 0
    for span in ordered:
        key = (span.kind, _surface(span.kind, text[span.start : span.end]))
        if key not in tokens:
            used[span.kind] += 1
            n = used[span.kind]
            label = _letters(n) if span.kind is PiiKind.PERSON else str(n)
            tokens[key] = f"[{span.kind.value}{label}]"
        counts[span.kind.value] = counts.get(span.kind.value, 0) + 1
        out += [text[position : span.start], tokens[key]]
        position = span.end
    return MaskedText("".join([*out, text[position:]]), counts)
