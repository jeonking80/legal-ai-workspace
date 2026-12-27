import type { AuditEntry } from "./api.ts";
import { showValue } from "./evals.ts";
import { ROLES } from "./roles.ts";

export const DOC_TYPES = { statute: "법령", contract: "계약서", precedent: "판례", case_doc: "사건 문서" };
export const ACTORS: Record<string, string> = { ...ROLES, local_operator: "명령줄 운영자", system: "자동" };

/** 감사 기록의 종류. 여기에 없는 것은 서버가 준 이름 그대로 보인다. */
export const EVENTS: Record<string, string> = {
  DOCUMENT_UPLOADED: "문서 올림",
  ADMIN_UPLOADED_DOC_VIEWED: "관리자 열람",
  PII_REVIEW_COMPLETED_ORIGINAL_PURGED: "개인정보 검수, 원본 폐기",
  PII_TEMP_EXPIRED_PURGED: "검수 시간 지나 원본 폐기",
  QA_GENERATED: "질문에 답함",
  QA_ABSTAINED: "답변 보류",
  DRAFT_CREATED: "초안 만듦",
  DRAFT_STEP_EXECUTED: "초안 단계 실행",
  DRAFT_MODIFIED: "초안 고침",
  DRAFT_REVIEWER_ASSIGNED: "검토자 배정",
  DRAFT_APPROVED: "초안 승인",
  DRAFT_REJECTED: "초안 반려",
  EVAL_DATASET_UPDATED: "평가셋 등록",
  EVAL_DATASET_REVIEWED: "정답지 검수",
  EVAL_HUMAN_VERDICT_RECORDED: "평가 사람 판정",
  EVAL_RUN_STARTED: "평가 시작",
  EVAL_RUN_RESUMED: "평가 이어 하기",
  AI_CONFIG_SAVED: "설정 버전 저장",
  AI_CONFIG_ACTIVATED: "설정 운영 전환",
  CONFIG_UPDATED: "예산 한도 변경",
  TOKEN_WARNING_80: "예산 80% 경고",
  TOKEN_HARD_STOP_TRIGGERED: "예산 중단",
  TOKEN_HARD_STOP_RELEASED: "예산 중단 해제",
  RBAC_ROLE_UPDATED: "역할 변경",
  PII_RULE_UPDATED: "개인정보 규칙 변경",
  ROI_BASELINE_ADDED: "손으로 한 시간 등록",
  ROI_BASELINE_VOIDED: "손으로 한 시간 제외",
};

/** 대상과 세부 내용을 한 줄씩 */
export function detailLines(entry: Pick<AuditEntry, "target_type" | "target_id" | "detail">): [string, string][] {
  const target = [entry.target_type, entry.target_id].filter(Boolean).join(" ");
  return [
    ...(target ? [["대상", target] as [string, string]] : []),
    ...Object.entries(entry.detail).map(([key, value]): [string, string] => [key, showValue(value)]),
  ];
}

/** 금액. 1센트가 안 되는 값이 0으로 보이지 않게 한다. */
export function amount(value: string | number | null | undefined): string {
  const number = Number(value ?? 0);
  if (number > 0 && number < 0.0001) return `$${plain(number)}`;
  return `$${number.toFixed(number > 0 && number < 0.01 ? 4 : 2)}`;
}

/** 서버가 받는 소수 8자리까지, 지수 표기(5e-7) 없이 */
export function plain(value: string | number | null): string {
  return value === null ? "" : Number(value).toFixed(8).replace(/\.?0+$/, "");
}

export function positive(value: string): boolean {
  return /^\d+(\.\d+)?$/.test(value.trim()) && Number(value) > 0;
}

export function positiveInteger(value: string): boolean {
  return positive(value) && /^\d+$/.test(value.trim());
}

function tidy(values: string[]): string[] {
  return [...new Set(values.map((v) => v.trim()).filter(Boolean))];
}
export const splitLines = (text: string) => tidy(text.split("\n"));
export const splitWords = (text: string) => tidy(text.split(/[\n,]/));
