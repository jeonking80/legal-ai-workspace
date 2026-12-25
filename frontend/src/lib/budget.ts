import type { BudgetItem } from "./api.ts";

export const SCOPE_LABELS: Record<string, string> = {
  request: "요청 1건",
  qa_single: "질문 1건",
  eval_run: "평가 1회",
  draft_agent: "초안 1건",
  daily: "오늘",
  monthly: "이번 달",
  demo_temp: "시연",
};

export interface Gauge {
  scope: string;
  label: string;
  /** 진행 중인 예약까지 포함한 사용 비율. 상한이 없으면 null */
  ratio: number | null;
  used: number;
  reserved: number;
  limit: number | null;
  level: "unset" | "ok" | "warning" | "stopped";
  reason: string | null;
}

/** 토큰 상한과 금액 상한 중 더 많이 찬 쪽을 보여 준다. 금액은 서버가 문자열로 보낼 수 있다. */
export function toGauge(item: BudgetItem): Gauge {
  const used = item.consumed_tokens ?? 0;
  const reserved = item.reserved_tokens ?? 0;
  const ratios: number[] = [];
  if (item.max_tokens) ratios.push((used + reserved) / item.max_tokens);
  const maxCost = Number(item.max_cost_usd ?? 0);
  if (maxCost > 0) {
    ratios.push((Number(item.consumed_cost_usd ?? 0) + Number(item.reserved_cost_usd ?? 0)) / maxCost);
  }
  const ratio = ratios.length ? Math.max(...ratios) : null;
  const level = item.hard_stop_locked ? "stopped" : ratio === null ? "unset" : ratio >= 0.8 ? "warning" : "ok";
  return {
    scope: item.scope,
    label: SCOPE_LABELS[item.scope] ?? item.scope,
    ratio,
    used,
    reserved,
    limit: item.max_tokens,
    level,
    reason: item.locked_reason,
  };
}

/** 화면에 상시 보여 줄 기간 한도 */
export function periodGauges(items: readonly BudgetItem[]): Gauge[] {
  return ["daily", "monthly"].flatMap((scope) => {
    const item = items.find((i) => i.scope === scope);
    return item ? [toGauge(item)] : [];
  });
}
