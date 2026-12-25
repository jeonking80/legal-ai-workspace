"""한국어 키워드 토큰(형태소 + 조문·사건번호). tsvector 색인과 질의에 같은 함수를 쓴다."""

from __future__ import annotations

import re
import threading

from kiwipiepy import Kiwi

# 명사·어근·외국어·한자·숫자와 동사·형용사 어간.
_TAGS = ("NNG", "NNP", "XR", "SL", "SH", "SN", "VV", "VA")
_LEGAL = re.compile(
    r"제?(?P<art>\d+)조(?:의(?P<sub>\d+))?"
    r"|제?(?P<num>\d+)(?P<unit>항|호)(?![가-힣]*실)"
    r"|(?P<case>\d{2,4}[가-힣]{1,3}\d+)"
)
# 거의 모든 문장에 나와 검색에 도움이 되지 않는 용언.
_STOP = {"하", "되", "있", "없", "않", "이", "같", "받", "주", "알", "보", "경우", "때", "수"}


class KeywordTokenizer:
    def __init__(self) -> None:
        self._kiwi = Kiwi()
        self._lock = threading.Lock()

    def tokens(self, text: str) -> list[str]:
        """나온 순서대로(중복 포함). 조문은 `제6조의3` 한 토큰으로 묶는다."""
        legal: list[str] = []

        def take(m: re.Match[str]) -> str:
            if m["art"]:
                legal.append(f"제{m['art']}조" + (f"의{m['sub']}" if m["sub"] else ""))
            elif m["num"]:
                legal.append(f"제{m['num']}{m['unit']}")
            else:
                legal.append(m["case"])
            return " "

        rest = _LEGAL.sub(take, text)
        with self._lock:
            morphemes = self._kiwi.tokenize(rest)
        words = [
            t.form.lower()
            for t in morphemes
            if t.tag.split("-")[0] in _TAGS and t.form not in _STOP and re.fullmatch(r"\w+", t.form)
        ]
        return legal + words


def is_article(token: str) -> bool:
    return re.fullmatch(r"제\d+조(?:의\d+)?", token) is not None
