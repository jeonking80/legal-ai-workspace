"""설정을 바꾸기 전과 후의 두 실행을 견준다. DB 를 쓰지 않는 계산만 둔다."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from app.core.errors import AppError
from app.eval.base import HUMAN_TAGS
from app.eval.drafts import MAX_SCORE, RUBRIC
from app.eval.metrics import LABELS, TARGETS, ratio

DRAFT_LABELS = {
    "drafted": "초안 완성",
    "passed": "루브릭 통과",
    "issues_cited": "쟁점별 근거 인용",
}
Change = Literal["improved", "worse", "same", "pending"]


class NotComparableError(AppError):
    code = "EVAL_NOT_COMPARABLE"
    http_status = 409


@dataclass(frozen=True)
class Outcome:
    """한 문항의 한 회차 결과."""

    item_id: str
    verdict: str
    scores: Mapping[str, int] | None
    tags: Sequence[str]


def headline(scenario: str, metrics: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """목록과 비교에 쓰는 대표 지표. 반복한 실행은 모든 회차를 합친 건수로 낸다."""
    if not metrics:
        return []
    if scenario != "B":
        return [
            {
                "key": key,
                "label": label,
                "target": TARGETS.get(key),
                **ratio(
                    sum(r[key]["passed"] for r in metrics["repeats"]),
                    sum(r[key]["total"] for r in metrics["repeats"]),
                ),
            }
            for key, label in LABELS.items()
        ]
    axes = {
        axis: ratio(round((s["mean"] or 0) * s["scored"]), MAX_SCORE * s["scored"])
        for axis, s in metrics["rubric"].items()
    }
    total = ratio(sum(a["passed"] for a in axes.values()), sum(a["total"] for a in axes.values()))
    return [
        *(
            {"key": k, "label": label, "target": None, **metrics[k]}
            for k, label in DRAFT_LABELS.items()
        ),
        {"key": "score", "label": "루브릭 점수", "target": None, **total},
        *({"key": k, "label": label, "target": None, **axes[k]} for k, label in RUBRIC.items()),
    ]


def pending_count(scenario: str, metrics: Mapping[str, Any] | None) -> int:
    if not metrics:
        return 0
    if scenario == "B":
        return len(metrics["pending_review"])
    return sum(len(r["pending_review"]) for r in metrics["repeats"])


def ensure_comparable(base: Any, target: Any) -> None:
    """다른 문항이나 끝나지 않은 결과를 견주면 숫자가 뜻을 잃는다."""
    if base.id == target.id:
        raise NotComparableError("서로 다른 두 실행을 골라 주세요")
    if {base.status, target.status} != {"completed"}:
        raise NotComparableError("끝나지 않은 실행은 비교할 수 없습니다")
    if base.items_sha256 != target.items_sha256:
        raise NotComparableError("평가셋의 내용이 달라 비교할 수 없습니다")
    if set(base.item_ids) != set(target.item_ids):
        raise NotComparableError("돌린 문항이 달라 비교할 수 없습니다")
    if base.repeat_count != target.repeat_count:
        raise NotComparableError("반복 횟수가 달라 비교할 수 없습니다")


def _flatten(value: Any, path: str = "") -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {path: value}
    flat: dict[str, Any] = {}
    for key, inner in value.items():
        flat |= _flatten(inner, f"{path}.{key}" if path else str(key))
    return flat


def config_changes(base: Mapping[str, Any], target: Mapping[str, Any]) -> list[dict[str, Any]]:
    a, b = _flatten(base), _flatten(target)
    return [
        {"key": key, "base": a.get(key), "target": b.get(key)}
        for key in sorted(a.keys() | b.keys())
        if a.get(key) != b.get(key)
    ]


def _side(outcomes: Sequence[Outcome]) -> dict[str, Any]:
    scored = [sum(o.scores.values()) for o in outcomes if o.scores]
    return {
        "passed": sum(o.verdict == "pass" for o in outcomes),
        "total": len(outcomes),
        "pending": sum(o.verdict == "needs_human_review" for o in outcomes),
        "score": sum(scored) if scored else None,
    }


def _change(base: Mapping[str, Any], target: Mapping[str, Any]) -> Change:
    if base["pending"] or target["pending"]:
        return "pending"
    # 통과 횟수가 같으면 루브릭 점수로 가린다.
    a, b = ((s["passed"], s["score"] or 0) for s in (base, target))
    return "same" if a == b else "improved" if b > a else "worse"


def item_changes(base: Sequence[Outcome], target: Sequence[Outcome]) -> list[dict[str, Any]]:
    result = []
    for item_id in dict.fromkeys(o.item_id for o in base):
        sides = [_side([o for o in side if o.item_id == item_id]) for side in (base, target)]
        result.append(
            {"item_id": item_id, "base": sides[0], "target": sides[1], "change": _change(*sides)}
        )
    return result


def tag_counts(base: Sequence[Outcome], target: Sequence[Outcome]) -> list[dict[str, Any]]:
    return [
        {
            "tag": tag,
            "base": sum(tag in o.tags for o in base),
            "target": sum(tag in o.tags for o in target),
        }
        for tag in HUMAN_TAGS
    ]
