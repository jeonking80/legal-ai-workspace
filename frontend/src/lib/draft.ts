import type {
  Aliases,
  BindingSource,
  DraftContent,
  DraftDetail,
  DraftEdit,
  DraftStatus,
  DraftType,
  ParagraphStatus,
  RunStep,
  User,
} from "./api.ts";
import type { PiiKind } from "./spans.ts";

export const DOC_NAMES: Record<DraftType, string> = { notice: "내용증명", review_opinion: "계약 검토 의견서" };

export const RUN_STEPS: readonly RunStep[] = [
  "FACT_STRUCTURING",
  "RETRIEVAL",
  "ISSUE_CHECKLIST",
  "DRAFT_GENERATION",
  "INDEPENDENT_VERIFICATION",
];
export const STEP_LABELS: Record<RunStep, string> = {
  FACT_STRUCTURING: "사실관계 정리",
  RETRIEVAL: "조문·판례 찾기",
  ISSUE_CHECKLIST: "쟁점 정리",
  DRAFT_GENERATION: "초안 쓰기",
  INDEPENDENT_VERIFICATION: "인용 재검증",
};
export const STATUS_LABELS: Record<DraftStatus, string> = {
  ...STEP_LABELS,
  PENDING_REVIEWER_APPROVAL: "승인 대기",
  APPROVED: "승인됨",
  REJECTED: "반려됨",
  USER_EDITING: "수정 중",
  PAUSED_BUDGET: "예산 한도로 멈춤",
  FAILED: "멈춤",
};

export function isRunStep(status: string | null): status is RunStep {
  return RUN_STEPS.includes(status as RunStep);
}

/** 이어서 실행할 단계. 실행할 것이 없으면 null */
export function pendingStep(draft: Pick<DraftDetail, "status" | "resume_step">): RunStep | null {
  if (draft.status === "PAUSED_BUDGET" || draft.status === "FAILED") return draft.resume_step;
  return isRunStep(draft.status) ? draft.status : null;
}

export type StepState = "done" | "current" | "stopped" | "todo";

/** 스텝퍼에 그릴 단계. 개인정보 확인을 마쳐야 초안이 생기므로 첫 칸은 늘 끝나 있다. */
export function stepper(draft: Pick<DraftDetail, "status" | "resume_step">): { label: string; state: StepState }[] {
  const labels = ["개인정보 확인", ...RUN_STEPS.map((s) => STEP_LABELS[s]), "검토자 승인"];
  const step = pendingStep(draft);
  const at = step ? RUN_STEPS.indexOf(step) + 1 : draft.status === "APPROVED" ? labels.length : labels.length - 1;
  const halted = ["PAUSED_BUDGET", "FAILED", "REJECTED"].includes(draft.status);
  return labels.map((label, i) => ({
    label,
    state: i < at ? "done" : i > at ? "todo" : halted ? "stopped" : "current",
  }));
}

export const BADGES: Record<ParagraphStatus, { label: string; tone: "ok" | "bad" | "check" | "none" }> = {
  supported: { label: "일치", tone: "ok" },
  contradicted: { label: "불일치", tone: "bad" },
  insufficient: { label: "확인필요", tone: "check" },
  needs_source: { label: "확인필요", tone: "check" },
  unchecked: { label: "재검증 전", tone: "none" },
  uncited: { label: "인용 없음", tone: "none" },
};

/** 승인 전에 사람이 직접 봐야 할 문단 수 */
export function unresolved(content: DraftContent): { bad: number; check: number } {
  const count = { bad: 0, check: 0 };
  for (const p of content.sections.flatMap((s) => s.paragraphs)) {
    const { tone } = BADGES[p.status];
    if (tone === "bad" || tone === "check") count[tone]++;
  }
  return count;
}

/** 서버의 권한 규칙과 같은 판단. 화면에 버튼을 보일지만 정하고, 막는 일은 서버가 한다. */
export function permissions(user: Pick<User, "id" | "role">, draft: DraftDetail) {
  const author = draft.author_id === user.id && user.role !== "admin"; // 관리자는 열람만 한다
  const assigned = user.role === "reviewer" && !author && draft.reviewer_id === user.id;
  const waiting = draft.status === "PENDING_REVIEWER_APPROVAL";
  return {
    run: (author || assigned) && pendingStep(draft) !== null,
    edit: author && (waiting || draft.status === "REJECTED"),
    revise: author && draft.status === "REJECTED",
    assign: author && waiting,
    claim: waiting && !author && user.role === "reviewer" && !draft.reviewer_id,
    decide: waiting && assigned,
  };
}

/** 첨부 문서는 작성자·맡은 검토자·관리자만 열 수 있다. */
export function canOpenDocuments(user: Pick<User, "id" | "role">, draft: DraftDetail): boolean {
  return (
    user.role === "admin" ||
    draft.author_id === user.id ||
    (user.role === "reviewer" && draft.reviewer_id === user.id)
  );
}

// ── 당사자 매칭 ─────────────────────────────────────────────────────────────

const ROLES: Record<PiiKind, readonly string[]> = {
  인물: ["임대인", "임차인", "공동임차인", "전차인", "보증인", "대리인", "공인중개사", "기타인물"],
  주소: ["목적물주소", "주소"],
  연락처: ["연락처"],
  계좌: ["계좌"],
  식별번호: ["식별번호"],
};

export function tokenKind(token: string): PiiKind {
  return /^\[([가-힣]+)/.exec(token)?.[1] as PiiKind;
}

/** `[케이스:임대인1]` → `임대인1` */
export function aliasName(alias: string): string {
  return alias.replace(/^\[(?:케이스:)?(.*)\]$/, "$1");
}

/**
 * 고를 수 있는 별칭. 역할마다 이미 쓴 번호와 그다음 번호를 보여 준다.
 * 다른 자료에서 쓴 별칭을 또 고르면 같은 사람이라는 뜻이고, 한 자료 안에서는 두 번 쓸 수 없다.
 */
export function aliasOptions(source: string, token: string, picks: Aliases): { alias: string; taken: boolean }[] {
  const used = new Set(Object.values(picks).flatMap((p) => Object.values(p)));
  const here = new Set(
    Object.entries(picks[source] ?? {})
      .filter(([t]) => t !== token)
      .map(([, alias]) => alias),
  );
  return ROLES[tokenKind(token)].flatMap((role) => {
    const options = [];
    for (let n = 1; n < 100; n++) {
      const alias = `[케이스:${role}${n}]`;
      options.push({ alias, taken: here.has(alias) });
      if (!used.has(alias)) break;
    }
    return options;
  });
}

/** 역할을 아직 정하지 않은 인물 수. 인물이 아닌 가명은 정하지 않아도 자료별로 구분된다. */
export function unbound(sources: readonly BindingSource[], picks: Aliases): number {
  return sources
    .flatMap((s) => s.tokens.map((t) => [s.key, t.token] as const))
    .filter(([key, token]) => tokenKind(token) === "인물" && !picks[key]?.[token]).length;
}

// ── 직접 수정 ───────────────────────────────────────────────────────────────

export function toEdit(content: DraftContent): DraftEdit {
  return {
    title: content.title,
    sections: content.sections.map((s) => ({
      heading: s.heading,
      paragraphs: s.paragraphs.map((p) => ({ text: p.text, citation_ids: p.citations.map((c) => c.id) })),
    })),
  };
}

/** 비운 문단과 문단이 없는 항목을 뺀다. */
export function pruneEdit(edit: DraftEdit): DraftEdit {
  const sections = edit.sections
    .map((s) => ({ ...s, paragraphs: s.paragraphs.filter((p) => p.text.trim()) }))
    .filter((s) => s.paragraphs.length > 0);
  return { title: edit.title.trim(), sections };
}

/** 개인정보 확인은 한 번에 1만 자까지라 글을 나누어 보낸다. */
export function batches(texts: readonly string[], limit = 9_000): string[] {
  const out: string[] = [];
  for (const text of texts) {
    const last = out.at(-1);
    if (last !== undefined && last.length + text.length < limit) out[out.length - 1] = `${last}\n${text}`;
    else out.push(text);
  }
  return out.filter((t) => t.trim());
}

// ── 안내 문구 ───────────────────────────────────────────────────────────────

const RETRY = "잠시 뒤 이어서 진행해 주세요.";
const STOP_REASONS: Record<string, string> = {
  LOW_RETRIEVAL_CONFIDENCE:
    "사실관계와 관련된 조문·판례를 찾지 못했습니다. 사실관계를 더 적어 새 초안을 만들어 주세요.",
  SOURCES_CHANGED: "찾아 둔 자료가 그사이 바뀌었습니다. 새 초안을 만들어 주세요.",
  CITATION_VERIFICATION_FAILED: "근거를 원문에서 확인한 문단이 없어 초안을 보여 드리지 않습니다.",
  LLM_RESPONSE_INCOMPLETE: "AI 응답이 끝까지 오지 않았습니다. 이어서 진행하면 이 단계를 다시 합니다.",
  LLM_RESPONSE_INVALID: "AI 응답 형식이 맞지 않았습니다. 이어서 진행하면 이 단계를 다시 합니다.",
  PROVIDER_ERROR: `AI 서비스에 문제가 있습니다. ${RETRY}`,
  PII_LEAK_BLOCKED: "개인정보로 보이는 내용이 있어 AI에 보내지 않았습니다.",
  UNMASKED_PII: "AI가 쓴 글에 개인정보 형식의 번호가 있어 저장하지 않았습니다.",
  TASK_BUDGET_EXCEEDED: "초안 하나에 쓸 수 있는 예산을 다 썼습니다. 운영자가 한도를 조정해야 이어서 할 수 있습니다.",
  REQUEST_BUDGET_EXCEEDED: "한 번에 쓸 수 있는 예산보다 요청이 큽니다. 운영자가 한도를 조정해야 이어서 할 수 있습니다.",
  BUDGET_INSUFFICIENT_FOR_REQUEST: "남은 예산이 이 단계에 모자랍니다. 예산이 늘어난 뒤 이어서 진행해 주세요.",
  BUDGET_HARD_STOP: "예산 한도에 도달했습니다. 운영자가 잠금을 풀면 이어서 할 수 있습니다.",
};

export function stopReason(code: string | null | undefined): string {
  return STOP_REASONS[code ?? ""] ?? `이 단계를 마치지 못했습니다. ${RETRY}`;
}

export const EXCLUDED_REASONS: Record<string, string> = {
  CITATION_REJECTED: "붙인 인용이 원문과 맞지 않습니다",
  UNKNOWN_ALIAS: "사실관계에 없는 사람이나 가명이 나옵니다",
};
