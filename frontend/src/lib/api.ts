import type { PiiSpan } from "./spans.ts";
import type { UnitLike } from "./citation.ts";

export interface User {
  id: string;
  email: string;
  name: string;
  role: "practitioner" | "reviewer" | "admin";
}
export interface DocumentSummary {
  id: string;
  doc_type: "statute" | "contract" | "precedent" | "case_doc";
  title: string;
  effective_date: string | null;
  version: string;
  is_public_corpus: boolean;
}
export interface CitationUnit extends UnitLike {
  id: string;
}
export interface DocumentDetail extends DocumentSummary {
  source: string;
  text: string;
  citation_units: CitationUnit[];
  pseudonym_hints: { token: string; hint: string }[];
}
export interface Review {
  review_session_id: string;
  text: string;
  title: string;
  text_spans: PiiSpan[];
  title_spans: PiiSpan[];
  warnings: string[];
}
export interface Citation {
  unit_id: string;
  document_id: string;
  canonical_citation_id: string;
  quoted_text: string;
  char_start: number;
  char_end: number;
}
export interface QaResult {
  message_id: string;
  session_id: string;
  question_masked: string;
  answer: {
    abstained: boolean;
    abstain_reason: string | null;
    conclusion_polarity: "affirmative" | "negative" | "conditional" | "not_applicable";
    claims: { claim: string; citations: Citation[] }[];
    unverified_claims: string[];
    rejected_citations: unknown[];
  };
  sources: { document_id: string; title: string; version: string }[];
  answered_by: "live" | "cache" | "mock" | "replay" | "none";
}
export interface BudgetReport {
  exceeded_scope: string;
  stopped_at_step: string;
  consumed_tokens: number;
  requested_tokens: number;
  max_tokens: number | null;
  reason: string;
}
export interface BudgetItem {
  scope: string;
  calibration_status: "pending" | "calibrated";
  max_tokens: number | null;
  max_cost_usd: string | number | null;
  one_time_override_tokens?: number;
  hard_stop_locked: boolean;
  locked_reason: string | null;
  consumed_tokens?: number;
  reserved_tokens?: number;
  consumed_cost_usd?: string | number;
  reserved_cost_usd?: string | number;
}

export type DraftType = "notice" | "review_opinion";
export type RunStep =
  | "FACT_STRUCTURING"
  | "RETRIEVAL"
  | "ISSUE_CHECKLIST"
  | "DRAFT_GENERATION"
  | "INDEPENDENT_VERIFICATION";
export type DraftStatus =
  | RunStep
  | "PENDING_REVIEWER_APPROVAL"
  | "APPROVED"
  | "REJECTED"
  | "USER_EDITING"
  | "PAUSED_BUDGET"
  | "FAILED";
export interface DraftSummary {
  id: string;
  doc_type: DraftType;
  title: string | null;
  status: DraftStatus;
  author_id: string;
  reviewer_id: string | null;
  updated_at: string;
}
export interface DraftCitation {
  id: string;
  document_id: string;
  canonical_citation_id: string;
  quote: string;
  char_start: number;
  char_end: number;
  verdict: "SUPPORTED" | "INSUFFICIENT" | "CONTRADICTED" | null;
  reason: string;
}
export type ParagraphStatus =
  | "unchecked"
  | "supported"
  | "insufficient"
  | "contradicted"
  | "needs_source"
  | "uncited";
export interface DraftContent {
  title: string;
  sections: {
    heading: string;
    paragraphs: { text: string; citations: DraftCitation[]; status: ParagraphStatus }[];
  }[];
  excluded: { text: string; reason: string }[];
  missing_facts: string[];
}
export interface DraftDetail extends Omit<DraftSummary, "title"> {
  attached_doc_ids: string[];
  facts_masked: string;
  /** {출처: {문서 가명: 초안 별칭}} */
  entity_binding_json: Record<string, Record<string, string>>;
  resume_step: RunStep | null;
  final_draft_json: DraftContent | null;
  verified_content_sha256: string | null;
  reviewer_feedback_masked: string | null;
  steps: { step_name: string; error: string | null; budget_report: BudgetReport | null }[];
  pseudonym_notice: string;
}
export interface BindingSource {
  key: string;
  label: string;
  tokens: { token: string; hint: string }[];
}
export interface BindingPreview {
  facts_masked: string;
  facts_sha256: string;
  sources: BindingSource[];
}
export type Aliases = Record<string, Record<string, string>>;
export interface DraftEdit {
  title: string;
  sections: { heading: string; paragraphs: { text: string; citation_ids: string[] }[] }[];
}

export interface Metric {
  key: string;
  label: string;
  target: number | null;
  passed: number;
  total: number;
  rate: number | null;
}
export interface EvalRun {
  id: string;
  dataset: string;
  scenario: string;
  version: string;
  items_sha256: string;
  item_ids: string[];
  repeat_count: number;
  status: "running" | "completed" | "paused_budget" | "failed" | "interrupted";
  llm_mode: "mock" | "replay" | "live";
  model: string;
  created_at: string;
  is_measurement: boolean;
  headline: Metric[];
  pending: number;
  spent: {
    tokens: number;
    estimated_cost_usd: string;
    /** 답을 받지 못해 최대치로 적은 호출. 이 항목이 생기기 전의 실행에는 없다. */
    unconfirmed?: { calls: number; cost_usd: string };
  } | null;
  /** 끝난 문항 수(반복 포함) */
  done: number;
  /** 설정 버전. null 은 버전이 생기기 전의 실행 */
  settings: string | null;
  stop_report: { reason?: string } | null;
}
export interface CostEstimate {
  items: number;
  calls: number;
  max_cost_usd: string;
}
export type Rules = Record<string, Record<string, string>>;
export interface ConfigVersion {
  id: string;
  version_tag: string;
  note: string;
  prompts: Rules;
  search: Record<string, number>;
  is_active: boolean;
  activated_at: string | null;
  created_at: string;
  author: string | null;
  gates: { dataset: string; met: boolean; reason: string | null }[];
}
export interface ConfigOverview {
  can_run: boolean;
  max_stage_chars: number;
  limits: Record<string, { min: number; max: number; integer: boolean }>;
  stages: {
    stage: string;
    label: string;
    segments: ({ text: string } | { slot: string; label: string; optional: boolean })[];
  }[];
  /** 고칠 수 없는 재검증 지시문 */
  verify: string;
  versions: ConfigVersion[];
}
export type Verdict = "pass" | "fail" | "needs_human_review";
export type Scores = Record<string, number>;
export interface EvalResult {
  item_id: string;
  repeat: number;
  title: string;
  auto_verdict: Verdict;
  human_verdict: "pass" | "fail" | null;
  auto_tags: string[];
  human_tags: string[];
  scores: Scores | null;
}
export interface EvalRunDetail extends EvalRun {
  items: EvalResult[];
}
/** 평가 문항. 질의응답 문항과 초안 문항이 쓰는 칸이 다르다. */
export interface EvalItem {
  id: string;
  question?: string;
  reference_answer?: string;
  required_facts?: string[][];
  expected_abstain?: boolean;
  situation?: string;
  facts?: string;
  documents?: { title: string; text: string }[];
  issues?: { title: string; citations: string[] }[];
  pitfalls?: string[];
  reference?: string;
}
export interface EvalResultDetail extends EvalResult {
  expected: EvalItem;
  answer: QaResult["answer"] | null;
  draft: DraftContent | null;
}
export interface ComparedSide {
  passed: number;
  total: number;
  pending: number;
  score: number | null;
}
export interface Comparison {
  base: EvalRun;
  target: EvalRun;
  config_changes: { key: string; base: unknown; target: unknown }[];
  tags: { tag: string; base: number; target: number }[];
  items: {
    item_id: string;
    title: string;
    base: ComparedSide;
    target: ComparedSide;
    change: "improved" | "worse" | "same" | "pending";
  }[];
}
export interface EvalDatasetSummary {
  name: string;
  description: string;
  version: string;
  total: number;
  correct: number;
  wrong: number;
}
export interface EvalDatasetItem {
  sha256: string;
  title: string;
  expected: EvalItem;
  evidence: { id: string; text: string | null }[];
  review: { correct: boolean; note: string; reviewer: string; created_at: string } | null;
}
export interface EvalDatasetDetail {
  name: string;
  items: EvalDatasetItem[];
}

export interface AuditFilter {
  start?: string;
  end?: string;
  event_type?: string;
  actor_id?: string;
}
export interface AuditEntry {
  id: number;
  event_type: string;
  actor: string | null;
  actor_role: string;
  target_type: string | null;
  target_id: string | null;
  detail: Record<string, unknown>;
  created_at: string;
}
export interface AdminUser extends User {
  is_active: boolean;
  created_at: string;
}
export interface CorpusVersion {
  id: string;
  doc_type: DocumentSummary["doc_type"];
  title: string;
  version: string;
  effective_date: string | null;
  superseded_at: string | null;
  created_at: string;
}
export interface PiiRuleVersion {
  id: string;
  version_tag: string;
  note: string;
  allow_patterns: string[];
  not_person: string[];
  is_active: boolean;
  created_at: string;
  author: string | null;
}
export type TaskType = "qa" | "draft_notice" | "draft_opinion";
export interface RoiType {
  task_type: TaskType;
  passed: number;
  failed: number;
  unfinished: number;
  elapsed_median: number | null;
  active_median: number | null;
  active_count: number;
  manual_count: number;
  manual_median: number | null;
  elapsed_saving: number | null;
  active_saving: number | null;
}
export interface RoiSummary {
  target: number;
  types: RoiType[];
  recent: {
    id: string;
    task_type: TaskType;
    started_at: string;
    quality_passed: boolean;
    elapsed_seconds: number;
    active_seconds: number;
  }[];
}
export interface Baseline {
  id: string;
  task_type: TaskType;
  seconds: number;
  note: string;
  created_at: string;
  voided_at: string | null;
  author: string;
}
interface Noted {
  note: string;
  pii_confirmed: boolean;
}

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly report: BudgetReport | null;

  constructor(status: number, code: string, message: string, report: BudgetReport | null) {
    super(message);
    this.status = status;
    this.code = code;
    this.report = report;
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`/api${path}`, { cache: "no-store", ...init });
  } catch {
    throw new ApiError(0, "NETWORK", "서버에 연결하지 못했습니다. 잠시 뒤 다시 시도해 주세요", null);
  }
  if (response.status === 204) return undefined as T;
  const body = await response.json().catch(() => null);
  if (!response.ok) {
    throw new ApiError(
      response.status,
      body?.code ?? "UNKNOWN",
      body?.message ?? "요청을 처리하지 못했습니다",
      body?.report ?? null,
    );
  }
  return body as T;
}

function post<T>(path: string, body: unknown = {}, method = "POST"): Promise<T> {
  return call<T>(path, {
    method,
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
}

function given(filter: object): string[][] {
  return Object.entries(filter).flatMap(([k, v]) => (v ? [[k, String(v)]] : []));
}

export const api = {
  login: (email: string, password: string) => post<User>("/auth/login", { email, password }),
  logout: () => post<void>("/auth/logout"),
  me: () => call<User>("/auth/me"),
  documents: () => call<DocumentSummary[]>("/documents"),
  document: (id: string) => call<DocumentDetail>(`/documents/${id}`),
  upload: (file: File) => {
    const form = new FormData();
    form.append("file", file);
    return call<Review>("/documents/upload", { method: "POST", body: form });
  },
  confirm: (
    id: string,
    body: { doc_type: "contract" | "case_doc"; text_spans: PiiSpan[]; title_spans: PiiSpan[] },
  ) => post<{ document_id: string }>(`/documents/${id}/confirm`, body),
  checkPii: (question: string) =>
    post<{ question: string; spans: PiiSpan[] }>("/qa/check-pii", { question }),
  ask: (body: {
    question: string;
    document_ids: string[];
    session_id?: string;
    pii_spans?: PiiSpan[];
  }) => post<QaResult>("/qa/ask", body),
  checkTextPii: (text: string) => post<{ text: string; spans: PiiSpan[] }>("/pii/check", { text }),
  drafts: () => call<DraftSummary[]>("/drafts"),
  draft: (id: string) => call<DraftDetail>(`/drafts/${id}`),
  createDraft: (body: { doc_type: DraftType; facts: string; document_ids: string[]; previous_id?: string }) =>
    post<{ draft_id: string; started_at: string; facts: string; spans: PiiSpan[] }>("/drafts", body),
  previewDraft: (id: string, spans: PiiSpan[]) => post<BindingPreview>(`/drafts/${id}/preview`, { spans }),
  confirmDraft: (id: string, body: { spans: PiiSpan[]; facts_sha256: string; aliases: Aliases }) =>
    post<{ draft_id: string }>(`/drafts/${id}/confirm-pii-and-binding`, body),
  runDraft: (id: string) =>
    post<{ status: DraftStatus; stopped: { error: string; report?: BudgetReport } | null }>(`/drafts/${id}/run`),
  editDraft: (id: string, body: DraftEdit & { expected_content_sha256: string; pii_confirmed: boolean }) =>
    post<void>(`/drafts/${id}/edit`, body),
  reviseDraft: (id: string, instruction: string | null, pii_spans?: PiiSpan[]) =>
    post<void>(`/drafts/${id}/revise`, { instruction, pii_spans }),
  reviewers: () => call<{ id: string; name: string }[]>("/reviewers"),
  assignReviewer: (id: string, reviewer_id: string) => post<void>(`/drafts/${id}/assign-reviewer`, { reviewer_id }),
  approveDraft: (id: string, expected_content_sha256: string) =>
    post<{ status: string }>(`/drafts/${id}/approve`, { expected_content_sha256 }),
  rejectDraft: (id: string, feedback: string, pii_spans?: PiiSpan[]) =>
    post<void>(`/drafts/${id}/reject`, { feedback, pii_spans }),
  evalRuns: () => call<EvalRun[]>("/evals/runs"),
  evalRun: (id: string) => call<EvalRunDetail>(`/evals/runs/${id}`),
  evalResult: (id: string, item: string, repeat: number) =>
    call<EvalResultDetail>(`/evals/runs/${id}/items/${encodeURIComponent(item)}?repeat=${repeat}`),
  compareRuns: (base: string, target: string) =>
    call<Comparison>(`/evals/runs/compare?base=${base}&target=${target}`),
  judge: (
    id: string,
    item: string,
    body: { repeat: number; verdict?: "pass" | "fail"; scores?: Scores; tags: string[]; note: string; pii_confirmed: boolean },
  ) => post<void>(`/evals/runs/${id}/items/${encodeURIComponent(item)}/judgment`, body),
  estimateRun: (dataset: string, config_id: string) => post<CostEstimate>("/evals/estimate", { dataset, config_id }),
  startRun: (dataset: string, config_id: string, confirmed_cost_usd: string) =>
    post<{ run_id: string }>("/evals/runs", { dataset, config_id, confirmed_cost_usd }),
  estimateResume: (id: string) => post<CostEstimate>(`/evals/runs/${id}/estimate`),
  resumeRun: (id: string, confirmed_cost_usd: string) =>
    post<{ run_id: string }>(`/evals/runs/${id}/resume`, { confirmed_cost_usd }),
  stopRun: (id: string) => post<void>(`/evals/runs/${id}/stop`),
  configs: () => call<ConfigOverview>("/evals/configs"),
  saveConfig: (body: {
    base_id: string;
    prompts: Rules;
    search: Record<string, number>;
    note: string;
    pii_confirmed: boolean;
  }) => post<{ id: string }>("/evals/configs", body),
  activateConfig: (id: string) => post<void>(`/evals/configs/${id}/activate`),
  evalDatasets: () => call<EvalDatasetSummary[]>("/evals/datasets"),
  evalDataset: (name: string) => call<EvalDatasetDetail>(`/evals/datasets/${name}`),
  reviewItem: (
    name: string,
    item: string,
    body: { sha256: string; correct: boolean; note: string; pii_confirmed: boolean },
  ) => post<void>(`/evals/datasets/${name}/items/${encodeURIComponent(item)}/review`, body),
  budget: () => call<BudgetItem[]>("/budget/status"),
  startWork: () => post<{ task_id: string }>("/roi/work"),
  // 화면을 닫는 중에도 끝까지 보낸다.
  addWorkTime: (id: string, seconds: number) =>
    call<void>(`/roi/work/${id}/time`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ seconds }),
      keepalive: true,
    }),
  finishWork: (id: string, answered: boolean) => post<void>(`/roi/work/${id}/finish`, { answered }),
  roiSummary: (period: { start?: string; end?: string }) =>
    call<RoiSummary>(`/roi/summary?${new URLSearchParams(given(period))}`),
  baselines: () => call<Baseline[]>("/roi/baselines"),
  addBaseline: (body: Noted & { task_type: TaskType; seconds: number }) => post<{ id: string }>("/roi/baselines", body),
  voidBaseline: (id: string) => post<void>(`/roi/baselines/${id}/void`),
  auditLogs: (filter: AuditFilter & { before?: number }) =>
    call<{ items: AuditEntry[]; next: number | null }>(`/admin/audit-logs?${new URLSearchParams(given(filter))}`),
  adminDocuments: () => call<CorpusVersion[]>("/admin/documents"),
  adminUsers: () => call<AdminUser[]>("/admin/users"),
  changeRole: (id: string, role: User["role"]) => post<void>(`/admin/users/${id}/role`, { role }, "PUT"),
  setBudget: (
    body: Noted & { scope: string; max_tokens: number | null; max_cost_usd: string | null; calibrated: boolean },
  ) => post<void>("/admin/budget/policies", body, "PUT"),
  unlockBudget: (
    body: Noted & {
      scope: string;
      new_limit_tokens: number | null;
      new_limit_cost_usd: string | null;
      one_time_override_tokens: number | null;
    },
  ) => post<void>("/admin/budget/unlock", body),
  piiRules: () =>
    call<{ limits: { patterns: number; pattern_chars: number }; versions: PiiRuleVersion[] }>("/admin/pii-rules"),
  savePiiRules: (body: Noted & { base_id: string; allow_patterns: string[]; not_person: string[] }) =>
    post<{ recall: number; precision: number }>("/admin/pii-rules", body),
  activatePiiRules: (id: string) =>
    post<{ recall: number; precision: number }>(`/admin/pii-rules/${id}/activate`),
};

export function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : "알 수 없는 오류가 났습니다";
}
