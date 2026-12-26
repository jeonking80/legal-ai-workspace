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

function post<T>(path: string, body: unknown = {}): Promise<T> {
  return call<T>(path, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });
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
  createDraft: (body: { doc_type: DraftType; facts: string; document_ids: string[] }) =>
    post<{ draft_id: string; facts: string; spans: PiiSpan[] }>("/drafts", body),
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
  budget: () => call<BudgetItem[]>("/budget/status"),
};

export function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : "알 수 없는 오류가 났습니다";
}
