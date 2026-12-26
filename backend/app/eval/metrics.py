"""평가 지표. 모든 비율에 통과 건수와 분모를 함께 남긴다."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from app.eval.grader import AbstainStage, Verdict

LABELS = {
    "overall": "전체 통과율",
    "normal_answered": "정상 문항 응답률",
    "normal_accuracy": "정상 문항 정답률",
    "adversarial_abstained": "적대적 문항 보류율",
    "citation_match": "인용 원문 일치율",
}
TARGETS = {
    "normal_answered": 0.90,
    "normal_accuracy": 0.85,
    "adversarial_abstained": 0.90,
    "citation_match": 0.95,
}
MAX_RATE_SPREAD = 0.02
MAX_ITEM_SPREAD = 1


@dataclass(frozen=True)
class ItemResult:
    item_id: str
    kind: str
    category: str
    repeat_idx: int
    auto_verdict: Verdict
    human_verdict: str | None
    tags: list[str]
    stage: AbstainStage | None
    answered: bool
    citations_verified: int
    citations_total: int
    tokens: int
    mock: bool

    @property
    def verdict(self) -> str:
        return self.human_verdict or self.auto_verdict

    @property
    def passed(self) -> bool:
        return self.verdict == "pass"


def ratio(passed: int, total: int) -> dict[str, Any]:
    return {"passed": passed, "total": total, "rate": passed / total if total else None}


def _count(results: Iterable[ItemResult]) -> dict[str, Any]:
    results = list(results)
    return ratio(sum(r.passed for r in results), len(results))


def summarize(results: Sequence[ItemResult]) -> dict[str, Any]:
    """반복 1회분의 지표."""
    normal = [r for r in results if r.kind == "normal"]
    adversarial = [r for r in results if r.kind == "adversarial"]
    summary: dict[str, Any] = {
        "overall": _count(results),
        "normal_answered": ratio(sum(r.answered for r in normal), len(normal)),
        "normal_accuracy": _count(normal),
        "adversarial_abstained": _count(adversarial),
        "citation_match": ratio(
            sum(r.citations_verified for r in results), sum(r.citations_total for r in results)
        ),
        "by_category": {
            c: _count(r for r in results if r.category == c)
            for c in dict.fromkeys(r.category for r in results)
        },
        # 적대적 문항이 토큰을 쓰지 않고 걸러졌는지, 모델까지 가서 보류됐는지
        "abstain_stages": {
            kind: dict(Counter(r.stage for r in group if r.stage))
            for kind, group in (("normal", normal), ("adversarial", adversarial))
        },
        "tokens": {
            "normal": sum(r.tokens for r in normal),
            "adversarial": sum(r.tokens for r in adversarial),
        },
        # 사람 판정 전에는 통과로 세지 않는다.
        "pending_review": [r.item_id for r in results if r.verdict == "needs_human_review"],
    }
    summary["targets_met"] = {
        k: None if summary[k]["rate"] is None else summary[k]["rate"] >= target
        for k, target in TARGETS.items()
    }
    return summary


def repeatability(summaries: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """반복 간 max-min. 전체·하위 집합은 1문항, 인용은 2.0%p 까지 허용한다."""
    if len(summaries) < 2:
        return None
    result: dict[str, Any] = {}
    for key in ("overall", "normal_answered", "normal_accuracy", "adversarial_abstained"):
        counts = [s[key]["passed"] for s in summaries]
        spread = max(counts) - min(counts)
        result[key] = {"item_spread": spread, "stable": spread <= MAX_ITEM_SPREAD}
    rates = [
        s["citation_match"]["rate"] for s in summaries if s["citation_match"]["rate"] is not None
    ]
    if rates:
        rate_spread = max(rates) - min(rates)
        result["citation_match"] = {
            "rate_spread": rate_spread,
            "stable": rate_spread <= MAX_RATE_SPREAD + 1e-9,
        }
    result["stable"] = all(v["stable"] for v in result.values())
    result["pending_review"] = any(s["pending_review"] for s in summaries)
    return result


def report(results: Sequence[ItemResult], items_per_repeat: int) -> dict[str, Any]:
    repeats: dict[int, list[ItemResult]] = {}
    for r in results:
        repeats.setdefault(r.repeat_idx, []).append(r)
    summaries = {i: summarize(rs) for i, rs in sorted(repeats.items())}
    finished = [s for i, s in summaries.items() if len(repeats[i]) == items_per_repeat]
    return {
        # mock 은 모든 질문에 보류하므로 지표로서 뜻이 없다.
        "is_measurement": bool(results) and not any(r.mock for r in results),
        "repeats": [
            {"repeat": i + 1, "finished": len(repeats[i]) == items_per_repeat, **s}
            for i, s in summaries.items()
        ],
        "repeatability": repeatability(finished),
    }
