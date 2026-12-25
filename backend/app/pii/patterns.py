"""LLM 전송 직전 최종 차단용 정형 PII 패턴.

탐지·가명 치환 엔진 전체(NER, 생년월일, Allowlist, 벤치마크)는 다음 증분에서 이 위에 얹는다.
여기서는 오탐으로 정상 법령 조문을 막지 않도록 형식이 분명한 유형만 다룬다.
"""

from __future__ import annotations

import re

_RRN = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})\s?[-–]?\s?([0-9])\d{6}(?!\d)")
_PHONE = re.compile(
    r"(?<!\d)(?:(?:\+82[-.\s]?|0)1[016789]|(?:\+82[-.\s]?|0)(?:2|[3-6][1-5]|70))"
    r"[-.\s)]{0,2}\d{3,4}[-.\s]?\d{4}(?!\d)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_CARD = re.compile(r"(?<!\d)\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}(?!\d)")
_ACCOUNT = re.compile(
    r"(?:계좌|은행|농협|뱅크)[^\n\d]{0,20}"
    r"\d{2,6}[-\s]\d{2,6}[-\s]\d{2,8}(?:-\d{1,3})?"
)


def _valid_rrn_date(m: re.Match[str]) -> bool:
    return 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31


def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def scan_kinds(text: str) -> set[str]:
    """발견된 PII 유형 이름만 돌려준다(값은 돌려주지 않는다)."""
    kinds: set[str] = set()
    # 2020-10 이후 발급 주민번호는 검증번호 체계가 없어 체크섬으로 배제하지 않는다.
    if any(_valid_rrn_date(m) for m in _RRN.finditer(text)):
        kinds.add("주민등록번호")
    if _PHONE.search(text):
        kinds.add("전화번호")
    if _EMAIL.search(text):
        kinds.add("이메일")
    if any(_luhn(re.sub(r"\D", "", m[0])) for m in _CARD.finditer(text)):
        kinds.add("카드번호")
    if _ACCOUNT.search(text):
        kinds.add("계좌번호")
    return kinds
