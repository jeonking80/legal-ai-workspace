import type { RoiType, TaskType } from "./api.ts";

export const TASKS: Record<TaskType, string> = {
  qa: "질의응답",
  draft_notice: "내용증명",
  draft_opinion: "계약 검토 의견서",
};
/** 한쪽이라도 이보다 적으면 참고값으로만 읽는다. */
export const FEW = 5;

export function duration(seconds: number | null): string {
  if (seconds === null) return "없음";
  const total = Math.round(seconds);
  const [h, m, s] = [Math.floor(total / 3600), Math.floor((total % 3600) / 60), total % 60];
  return [h && `${h}시간`, m && `${m}분`, s && !h && `${s}초`].filter(Boolean).join(" ") || "0초";
}

/** 늘었으면 늘었다고 적는다. */
export function saving(rate: number | null): string {
  if (rate === null) return "아직 비교할 수 없음";
  const percent = `${(Math.abs(rate) * 100).toFixed(1)}%`;
  return rate < 0 ? `${percent} 늘어남` : `${percent} 줄어듦`;
}

export function verdict(type: RoiType, target: number): string {
  if (type.elapsed_saving === null) {
    const missing = [type.passed === 0 && "도구로 한 과업", type.manual_count === 0 && "손으로 한 시간"];
    return `${missing.filter(Boolean).join("과 ")}이 필요합니다`;
  }
  const reached = type.elapsed_saving >= target ? "목표 도달" : "목표 미달";
  const few = Math.min(type.passed, type.manual_count) < FEW;
  return few ? `${reached}, 표본이 적어 참고값입니다` : reached;
}
