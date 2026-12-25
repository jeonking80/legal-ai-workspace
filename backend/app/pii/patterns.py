"""정형 PII 패턴.

- `scan_kinds`: LLM 전송 직전 최종 차단. 정상 법령 조문을 막지 않도록 형식이 분명한 유형만 본다.
- `find_numbers` / `find_addresses`: 탐지 엔진(app.pii.engine)이 쓰는 구간 탐지.
"""

from __future__ import annotations

import re

_RRN = re.compile(r"(?<!\d)(\d{2})(\d{2})(\d{2})\s?[-–]?\s?([0-9])\d{6}(?!\d)")
_PHONE = re.compile(
    r"(?<!\d)(?:050\d|(?:\+82[-.\s]?|0)1[016789]|(?:\+82[-.\s]?|0)(?:2|[3-6][1-5]|70))"
    r"[-.\s)]{0,2}\d{3,4}[-.\s]?\d{4}(?!\d)"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_CARD = re.compile(r"(?<!\d)\d{4}[-\s]?\d{4}[-\s]?\d{4}[-\s]?\d{4}(?!\d)")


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
    if _labeled_accounts(text):
        kinds.add("계좌번호")
    return kinds


# ── 구간 탐지 ────────────────────────────────────────────────────────────────

_RRN_MASKED = re.compile(r"(?<!\d)\d{6}[ \t]?[-–][ \t]?[0-9][*●xX○]{6}")
_BUSINESS = re.compile(r"(?<![\d-])\d{3}-?\d{2}-?\d{5}(?![\d-])")
_BUSINESS_LABELED = re.compile(
    r"사업자[ \t]*(?:등록)?[ \t]*번호[^\d\n]{0,6}(\d{3}-?\d{2}-?\d{5})(?!\d)"
)
_LICENSE = re.compile(r"(?<![\d-])\d{2}-\d{2}-\d{6}-\d{2}(?![\d-])")
_PASSPORT = re.compile(r"(?<![A-Za-z0-9])[MSRODG]\d{3}[A-Z0-9]\d{4}(?![A-Za-z0-9])")
_ACCOUNT_LABELED = re.compile(
    r"(?:계좌|은행|농협|수협|신협|새마을금고|뱅크|입금처)[^\d\n]{0,20}"
    r"(\d{2,6}(?:[- \t]\d{2,8}){2,3}|\d[\d-]{8,18}\d)(?![\d-]|[ \t]?원)"
)
_ACCOUNT_SHAPE = re.compile(r"(?<![\d-])\d{2,6}-\d{2,6}-\d{2,8}(?:-\d{1,3})?(?![\d-])")


def _business_checksum(digits: str) -> bool:
    d = [int(c) for c in digits]
    total = sum(a * b for a, b in zip(d, (1, 3, 7, 1, 3, 7, 1, 3, 5), strict=False))
    return (10 - (total + d[8] * 5 // 10) % 10) % 10 == d[9]


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text)


def _labeled_accounts(text: str) -> list[tuple[int, int]]:
    # `은행 담당자 010-…` 는 연락처로 두고, 자릿수로 날짜·금액을 걸러 낸다.
    return [
        m.span(1)
        for m in _ACCOUNT_LABELED.finditer(text)
        if 10 <= len(_digits(m[1])) <= 16 and not _PHONE.fullmatch(m[1])
    ]


def find_numbers(text: str) -> list[tuple[int, int, str]]:
    """(시작, 끝, 유형). 앞선 규칙이 차지한 자리는 뒤 규칙이 다시 잡지 않는다."""
    found: list[tuple[int, int, str]] = []

    def add(span: tuple[int, int], kind: str) -> None:
        if not any(span[0] < end and start < span[1] for start, end, _ in found):
            found.append((*span, kind))

    for m in _RRN.finditer(text):
        if _valid_rrn_date(m):
            add(m.span(), "식별번호")
    for pattern in (_RRN_MASKED, _LICENSE, _PASSPORT):
        for m in pattern.finditer(text):
            add(m.span(), "식별번호")
    for m in _BUSINESS_LABELED.finditer(text):
        add(m.span(1), "식별번호")
    for m in _CARD.finditer(text):
        if _luhn(_digits(m[0])):
            add(m.span(), "식별번호")
    for m in _EMAIL.finditer(text):
        add(m.span(), "연락처")
    for span in _labeled_accounts(text):
        add(span, "계좌")
    for m in _PHONE.finditer(text):
        add(m.span(), "연락처")
    for m in _BUSINESS.finditer(text):
        if _business_checksum(_digits(m[0])):
            add(m.span(), "식별번호")
    for m in _ACCOUNT_SHAPE.finditer(text):
        if 10 <= len(_digits(m[0])) <= 16:
            add(m.span(), "계좌")
    return found


_SIDO = (
    r"(?:서울|부산|대구|인천|광주|대전|울산|세종|경기|강원|충북|충남|전북|전남|경북|경남|제주"
    r"|충청북|충청남|전라북|전라남|경상북|경상남)(?:특별자치시|특별자치도|특별시|광역시|도|시)?"
)
_REGION = (
    rf"(?:{_SIDO}[ \t]+(?:[가-힣]{{1,5}}[시군구][ \t]+){{0,2}}"
    r"|(?:[가-힣]{1,5}[시군구][ \t]+){1,2})"
)
_TOWN = r"(?:[가-힣0-9]{1,6}[읍면동리가][ \t]+){0,2}"
_ROAD = r"[가-힣A-Za-z0-9·]{1,12}(?:대로|로|길)(?:[ \t]?\d+[가-힣]?(?:번)?길)?[ \t]?\d+(?:-\d+)?"
_LOT = r"[가-힣0-9]{1,6}[동리가로][ \t]+(?:산[ \t]?)?\d+(?:-\d+)?(?:번지)?"
_UNIT = r"(?:제?\d+동[ \t]?)?(?:(?:지하|제)?[ \t]?\d+층[ \t]?)?(?:제?[ \t]?[A-Z]?\d+호)"
_BUILDING = r"[가-힣A-Za-z0-9]{1,15}(?:아파트|빌라|오피스텔|맨션|빌딩|타워|주택|하우스|연립)"
_DETAIL = (
    rf"(?:[ \t]?\([가-힣0-9]+동(?:,[ \t]?[가-힣A-Za-z0-9]+)?\))?"
    rf"(?:,?[ \t]*(?:{_BUILDING}[ \t]*)?(?:{_UNIT}|제?\d+층))?"
    rf"(?:[ \t]?\([가-힣0-9]+동(?:,[ \t]?[가-힣A-Za-z0-9 ]+)?\))?"
)
_NOT_COUNT = r"(?!(?:[\d,.]*\d)?[ \t]?(?:년|개월|월|일|회|원|만|억|명|인|%|퍼센트|조|항|차))"
_ADDRESS = (
    re.compile(rf"(?<![가-힣]){_REGION}{_TOWN}(?:{_ROAD}|{_LOT}){_NOT_COUNT}{_DETAIL}"),
    # 시·군·구가 없으면 `주소:` 같은 말이 앞에 있을 때만 도로명으로 본다.
    re.compile(
        rf"(?:주소|소재지|거주지|목적물|주택의 표시)[ \t]*(?:은|는)?[ \t]*[:：|]?[ \t]*"
        rf"((?:{_ROAD}|{_LOT}){_NOT_COUNT}{_DETAIL})"
    ),
    re.compile(rf"(?<![가-힣A-Za-z0-9]){_BUILDING}[ \t]*{_UNIT}"),
)


def find_addresses(text: str) -> list[tuple[int, int]]:
    return [m.span(m.lastindex or 0) for pattern in _ADDRESS for m in pattern.finditer(text)]
