"""PII 벤치마크 채점(LLM 미사용). 유형과 무관하게 정답 구간의 글자가 모두 가려졌는지를 본다."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from app.pii.engine import PiiEngine, PiiKind, PiiSpan

_MARK = re.compile(r"\{\{([^:{}]+):([^{}]+)\}\}")


@dataclass
class Score:
    expected: dict[str, int] = field(default_factory=dict)
    found: dict[str, int] = field(default_factory=dict)
    detected: int = 0
    correct: int = 0
    missed: list[str] = field(default_factory=list)
    false_positives: list[str] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return sum(self.found.values()) / max(1, sum(self.expected.values()))

    @property
    def precision(self) -> float:
        return self.correct / max(1, self.detected)


def parse_marked(marked: str) -> tuple[str, list[PiiSpan]]:
    text, spans, position = "", [], 0
    for m in _MARK.finditer(marked):
        text += marked[position : m.start()]
        spans.append(PiiSpan(len(text), len(text) + len(m[2]), PiiKind(m[1])))
        text += m[2]
        position = m.end()
    return text + marked[position:], spans


def run(engine: PiiEngine, path: Path) -> Score:
    data = json.loads(path.read_text(encoding="utf-8"))
    score = Score()
    for case in [*data["cases"], *data["traps"]]:
        text, expected = parse_marked(case["text"])
        detected = engine.detect(text)
        covered = {i for s in detected for i in range(s.start, s.end)}
        for span in expected:
            kind = span.kind.value
            score.expected[kind] = score.expected.get(kind, 0) + 1
            if covered.issuperset(range(span.start, span.end)):
                score.found[kind] = score.found.get(kind, 0) + 1
            else:
                score.missed.append(f"{case['id']} {kind}: {text[span.start : span.end]}")
        score.detected += len(detected)
        for span in detected:
            if any(span.start < e.end and e.start < span.end for e in expected):
                score.correct += 1
            else:
                score.false_positives.append(f"{case['id']}: {text[span.start : span.end]}")
    return score
