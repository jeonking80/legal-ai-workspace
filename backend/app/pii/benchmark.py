"""PII 벤치마크 채점(LLM 미사용). 유형과 무관하게 정답 구간의 글자가 모두 가려졌는지를 본다."""

from __future__ import annotations

import asyncio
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
    same_kind: int = 0
    detected: int = 0
    correct: int = 0
    missed: list[str] = field(default_factory=list)
    false_positives: list[str] = field(default_factory=list)

    @property
    def recall(self) -> float:
        return sum(self.found.values()) / max(1, sum(self.expected.values()))

    @property
    def kind_recall(self) -> float:
        """유형까지 맞은 비율(보조 지표). `[계좌1]`·`[연락처1]` 이 뒤바뀌는 것을 드러낸다."""
        return self.same_kind / max(1, sum(self.expected.values()))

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
            # 날짜 끝 마침표처럼 문장부호만 남은 것은 유출이 아니다.
            if all(i in covered or not text[i].isalnum() for i in range(span.start, span.end)):
                score.found[kind] = score.found.get(kind, 0) + 1
                kinds = {s.kind for s in detected if s.start < span.end and s.end > span.start}
                score.same_kind += kinds == {span.kind}
            else:
                score.missed.append(f"{case['id']} {kind}: {text[span.start : span.end]}")
        score.detected += len(detected)
        for span in detected:
            if any(span.start < e.end and e.start < span.end for e in expected):
                score.correct += 1
            else:
                score.false_positives.append(f"{case['id']}: {text[span.start : span.end]}")
    return score


async def _main() -> None:
    """운영 중인 규칙의 점수. DB 가 필요하다."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.core.config import Settings
    from app.pii.engine import load_ner
    from app.pii.rules import BENCHMARK, HOLDOUT, PiiEngines

    settings = Settings()
    db = create_async_engine(settings.database_url)
    try:
        engine = await PiiEngines(
            db, lambda: load_ner(settings.config_dir / "pii_model.yaml", settings.models_dir)
        )()
    finally:
        await db.dispose()
    for name in (BENCHMARK, HOLDOUT):
        result = run(engine, settings.evals_dir / name)
        print(
            f"{name}: 재현율 {result.recall:.3f} (유형 일치 {result.kind_recall:.3f}), "
            f"정밀도 {result.precision:.3f}, 정답 {sum(result.expected.values())}건"
        )
        print("  누락:", result.missed, "\n  오탐:", result.false_positives)


if __name__ == "__main__":
    asyncio.run(_main())
