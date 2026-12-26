import type { Comparison, EvalResult, EvalRun, Metric } from "./api.ts";

export const DATASETS: Record<string, string> = {
  dev_tuning_10: "질의응답 조정용 10문항",
  scenario_a_50: "질의응답 50문항",
  scenario_b_drafts: "서면 초안 6건",
};
export const RUN_STATUS: Record<EvalRun["status"], string> = {
  running: "실행 중",
  completed: "완료",
  paused_budget: "예산 한도로 멈춤",
  failed: "멈춤",
  interrupted: "중간에 끊김",
};
export const VERDICTS = { pass: "통과", fail: "실패", needs_human_review: "판정 대기" };
export const TAGS: Record<string, string> = {
  hallucination: "환각",
  omission: "누락",
  over_abstention: "과잉 보류",
  wrong_citation: "잘못된 인용",
  other: "기타",
};
export const AXES: [string, string][] = [
  ["party", "당사자"],
  ["issues", "쟁점"],
  ["citations", "인용"],
  ["reasoning", "논리"],
  ["form", "형식"],
];
export const CHANGES: Record<Comparison["items"][number]["change"], string> = {
  worse: "나빠짐",
  improved: "좋아짐",
  pending: "판정 대기",
  same: "같음",
};

export function percent(metric: Pick<Metric, "rate" | "passed" | "total">): string {
  return metric.rate === null ? "해당 없음" : `${(metric.rate * 100).toFixed(1)}% (${metric.passed}/${metric.total})`;
}

/** 두 비율의 차이(%p). 한쪽이라도 잴 수 없으면 빈 문자열 */
export function delta(base: Metric, target: Metric): string {
  if (base.rate === null || target.rate === null) return "";
  const points = Math.round((target.rate - base.rate) * 1000) / 10;
  return `${points > 0 ? "+" : ""}${points.toFixed(1)}%p`;
}

export function finalVerdict(result: Pick<EvalResult, "auto_verdict" | "human_verdict">) {
  return result.human_verdict ?? result.auto_verdict;
}

export function showValue(value: unknown): string {
  if (value === null || value === undefined) return "없음";
  return typeof value === "string" ? value : JSON.stringify(value);
}

/** 두 번째 실행으로 고를 수 있는가. 서버도 같은 조건을 다시 확인한다. */
export function comparable(base: EvalRun, target: EvalRun): boolean {
  return (
    base.id !== target.id &&
    base.status === "completed" &&
    target.status === "completed" &&
    base.items_sha256 === target.items_sha256 &&
    base.repeat_count === target.repeat_count &&
    [...base.item_ids].sort().join() === [...target.item_ids].sort().join()
  );
}

/** 실행 시각이 앞선 쪽을 기준으로 둔다. */
export function inOrder(a: EvalRun, b: EvalRun): [EvalRun, EvalRun] {
  return a.created_at <= b.created_at ? [a, b] : [b, a];
}

export function when(iso: string): string {
  return new Date(iso).toLocaleString("ko-KR", { dateStyle: "medium", timeStyle: "short" });
}
