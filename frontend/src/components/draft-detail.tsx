"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { DraftEditor } from "@/components/draft-editor";
import { CheckedTextForm } from "@/components/pii-check";
import { Button, Modal, Notice } from "@/components/ui";
import {
  api,
  ApiError,
  messageOf,
  type Citation,
  type DocumentSummary,
  type DraftCitation,
  type DraftContent,
  type DraftDetail,
  type User,
} from "@/lib/api";
import { unitLabel } from "@/lib/citation";
import {
  aliasName,
  BADGES,
  canOpenDocuments,
  DOC_NAMES,
  EXCLUDED_REASONS,
  isRunStep,
  pendingStep,
  permissions,
  STATUS_LABELS,
  STEP_LABELS,
  stepper,
  stopReason,
  unresolved,
} from "@/lib/draft";

const TONES = {
  ok: "bg-act-soft text-act",
  bad: "bg-stop text-white",
  check: "bg-warn-soft text-warn",
  none: "bg-desk text-mute",
};
const EDGES = { ok: "border-line", bad: "border-stop", check: "border-[#f0b48a]", none: "border-line" };
const VERDICTS = { SUPPORTED: "일치", CONTRADICTED: "불일치", INSUFFICIENT: "확인필요" };

export type CitedSpan = Pick<Citation, "document_id" | "char_start" | "char_end">;

export function DraftDetailView({
  id,
  user,
  documents,
  autoStart,
  onCite,
  onOpenDocument,
  onSpent,
  onError,
  onApproving,
  onBack,
}: {
  id: string;
  user: User;
  documents: DocumentSummary[];
  autoStart: boolean;
  onCite: (citation: CitedSpan) => void;
  onOpenDocument: (id: string) => void;
  onSpent: () => void;
  onError: (error: unknown) => void;
  /** 승인하면 시간 기록이 닫히므로 그 전에 남은 시간을 보낸다. */
  onApproving: () => Promise<void>;
  onBack: () => void;
}) {
  const [draft, setDraft] = useState<DraftDetail | null>(null);
  const [reviewers, setReviewers] = useState<{ id: string; name: string }[]>([]);
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState(false);
  const [approving, setApproving] = useState(false);
  const [error, setError] = useState("");
  const [cited, setCited] = useState("");
  const alive = useRef(true);
  const started = useRef(false);

  const reload = useCallback(async () => {
    const next = await api.draft(id);
    if (alive.current) setDraft(next);
    return next;
  }, [id]);

  /** 한 번에 한 단계씩 끝까지. 화면을 떠나면 진행 중인 단계까지만 하고 멈춘다. */
  const run = useCallback(async () => {
    setRunning(true);
    setError("");
    try {
      while (alive.current) {
        const { status, stopped } = await api.runDraft(id);
        onSpent();
        if (stopped) onError(new ApiError(200, stopped.error, stopReason(stopped.error), stopped.report ?? null));
        if (!alive.current) return;
        await reload();
        if (stopped || !isRunStep(status)) break;
      }
    } catch (e) {
      setError(messageOf(e));
      onError(e);
      await reload().catch(() => undefined);
    } finally {
      setRunning(false);
    }
  }, [id, reload, onSpent, onError]);

  useEffect(() => {
    alive.current = true;
    void (async () => {
      try {
        const next = await reload();
        if (next.author_id === user.id) {
          const list = await api.reviewers();
          if (alive.current) setReviewers(list);
        }
        if (autoStart && !started.current && isRunStep(next.status)) {
          started.current = true;
          void run();
        }
      } catch (e) {
        setError(messageOf(e));
        onError(e);
      }
    })();
    return () => {
      alive.current = false;
    };
  }, [reload, run, autoStart, user.id, onError]);

  async function act(work: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (e) {
      setError(messageOf(e));
      onError(e);
    }
    // 다른 사람이 먼저 바꿨을 수 있으므로 실패해도 다시 읽는다.
    await reload().catch(() => undefined);
    setBusy(false);
  }

  const back = (
    <Button variant="quiet" className="px-2" onClick={onBack}>
      ← 초안 목록
    </Button>
  );
  if (!draft) {
    return (
      <div className="space-y-3 p-5">
        {back}
        {error ? <Notice tone="stop">{error}</Notice> : <p className="text-sm text-mute">초안을 여는 중입니다.</p>}
      </div>
    );
  }

  const content = draft.final_draft_json;
  const can = permissions(user, draft);
  const step = pendingStep(draft);
  const halted = draft.status === "PAUSED_BUDGET" || draft.status === "FAILED";
  const sourceName = (documentId: string) => {
    const n = draft.attached_doc_ids.indexOf(documentId);
    if (n >= 0) return `문서${n + 1}`;
    return documents.find((d) => d.id === documentId)?.title ?? "이전 판 자료";
  };
  const label = (c: DraftCitation) => `${sourceName(c.document_id)} ${unitLabel(c.canonical_citation_id)}`;
  const labels = new Map(
    (content?.sections ?? []).flatMap((s) => s.paragraphs.flatMap((p) => p.citations.map((c) => [c.id, label(c)]))),
  );
  /** 다른 사람이 먼저 바꿔 실패했으면 지금 상태를 보여 준다. */
  const orReload = async (work: () => Promise<unknown>) => {
    try {
      await work();
    } catch (e) {
      await reload().catch(() => undefined);
      throw e;
    }
  };
  const afterChange = async () => {
    setEditing(false);
    await reload();
    void run();
  };

  return (
    <div className="space-y-5 p-5">
      <div>
        {back}
        <h2 className="mt-1 text-lg font-bold">
          {DOC_NAMES[draft.doc_type]} 초안
          <span className="ml-2 rounded bg-ink px-1.5 py-0.5 align-middle text-[13px] text-white">
            {STATUS_LABELS[draft.status]}
          </span>
        </h2>
      </div>

      <ol aria-label="진행 단계" className="flex flex-wrap gap-x-4 gap-y-1.5 text-sm">
        {stepper(draft).map((s, i) => (
          <li
            key={s.label}
            aria-current={s.state === "current" || s.state === "stopped" ? "step" : undefined}
            data-state={s.state}
            className={`flex items-center gap-1.5 ${s.state === "todo" ? "text-mute" : "font-semibold"} ${s.state === "stopped" ? "text-stop" : s.state === "current" ? "text-act" : ""}`}
          >
            <span
              aria-hidden
              className={`grid size-5 place-items-center rounded-full text-xs ${
                { done: "bg-ink text-white", current: "bg-act text-white", stopped: "bg-stop text-white", todo: "border border-line bg-paper" }[
                  s.state
                ]
              }`}
            >
              {s.state === "done" ? "✓" : s.state === "stopped" ? "!" : i + 1}
            </span>
            {s.label}
            {s.state === "done" && <span className="sr-only">완료</span>}
          </li>
        ))}
      </ol>

      {error && <Notice tone="stop">{error}</Notice>}
      {halted && !running && <Notice tone="warn">{stopReason(draft.steps.at(-1)?.error)}</Notice>}
      {step && (
        <div className="space-y-2">
          <p role="status" className="text-sm">
            {running
              ? `${STEP_LABELS[step]} 중입니다. 이 화면을 벗어나면 이 단계까지만 하고 멈추며, 나중에 이어서 할 수 있습니다.`
              : `다음 단계는 ${STEP_LABELS[step]}입니다.`}
          </p>
          {can.run && !running && <Button onClick={run}>이어서 진행</Button>}
        </div>
      )}

      {draft.reviewer_feedback_masked && draft.status !== "APPROVED" && (
        <section aria-label="반려 의견" className="rounded-md border border-line bg-paper px-4 py-3">
          <h3 className="text-sm font-bold">{draft.status === "REJECTED" ? "반려 의견" : "앞선 반려 의견"}</h3>
          <p className="mt-1 text-sm whitespace-pre-wrap">{draft.reviewer_feedback_masked}</p>
        </section>
      )}

      {draft.status === "APPROVED" && (
        <Notice>
          <p className="font-bold">승인이 끝난 초안입니다.</p>
          <p className="mt-1">{draft.pseudonym_notice}</p>
        </Notice>
      )}

      {content &&
        (editing ? (
          <DraftEditor
            draft={draft}
            content={content}
            citationLabel={(c) => labels.get(c) ?? c}
            onSaved={afterChange}
            onCancel={() => setEditing(false)}
            onError={onError}
          />
        ) : (
          <Body
            content={content}
            label={label}
            cited={cited}
            onCite={(key, c) => {
              setCited(key);
              onCite(c);
            }}
          />
        ))}

      {!editing && !running && (can.assign || can.edit || can.claim || can.decide) && (
        <section aria-label="다음 할 일" className="space-y-4 rounded-md border border-line bg-paper p-4">
          {can.assign && (
            <label className="block text-sm font-bold">
              검토자
              <select
                value={draft.reviewer_id ?? ""}
                disabled={busy}
                onChange={(e) => void act(() => api.assignReviewer(id, e.target.value))}
                className="mt-1 block w-full rounded-md border border-line bg-paper px-2 py-2 font-normal"
              >
                <option value="" disabled>
                  {reviewers.length ? "검토자를 골라 주세요" : "지정할 수 있는 검토자가 없습니다"}
                </option>
                {reviewers.map((r) => (
                  <option key={r.id} value={r.id}>
                    {r.name}
                  </option>
                ))}
              </select>
            </label>
          )}
          {can.revise && (
            <CheckedTextForm
              id="instruction"
              label="AI에게 줄 추가 지시 (선택)"
              hint="반려 의견은 자동으로 전달됩니다. 더 바라는 점이 있으면 적어 주세요."
              noun="지시"
              action="다시 쓰기"
              optional
              disabled={busy}
              onSend={async (text, spans) => {
                await orReload(() => api.reviseDraft(id, text || null, spans));
                await afterChange();
              }}
              onError={onError}
            />
          )}
          {can.edit && (
            <Button variant="plain" disabled={busy} onClick={() => setEditing(true)}>
              직접 고치기
            </Button>
          )}
          {can.claim && (
            <>
              <p className="text-sm">검토자를 기다리는 초안입니다. 맡으면 첨부 문서를 열고 승인하거나 반려할 수 있습니다.</p>
              <Button disabled={busy} onClick={() => void act(() => api.assignReviewer(id, user.id))}>
                내가 검토하기
              </Button>
            </>
          )}
          {can.decide && content && (
            <>
              <Button disabled={busy} onClick={() => setApproving(true)}>
                승인하기
              </Button>
              <CheckedTextForm
                id="feedback"
                label="반려 의견"
                hint="무엇을 어떻게 고쳐야 하는지 적어 주세요."
                noun="의견"
                action="반려하기"
                variant="plain"
                disabled={busy}
                onSend={async (text, spans) => {
                  await orReload(() => api.rejectDraft(id, text, spans));
                  await reload();
                }}
                onError={onError}
              />
            </>
          )}
        </section>
      )}

      <details className="text-sm">
        <summary className="font-semibold">사실관계와 가명</summary>
        <p className="mt-2 rounded-md border border-line bg-paper p-3 leading-relaxed whitespace-pre-wrap">
          {draft.facts_masked}
        </p>
        {draft.attached_doc_ids.length > 0 && (
          <p className="mt-2 flex flex-wrap gap-2">
            {draft.attached_doc_ids.map((d, i) => (
              <Button
                key={d}
                variant="plain"
                className="px-2 py-1"
                disabled={!canOpenDocuments(user, draft)}
                onClick={() => onOpenDocument(d)}
              >
                문서{i + 1} 열기
              </Button>
            ))}
            {!canOpenDocuments(user, draft) && (
              <span className="self-center text-mute">검토를 맡으면 열 수 있습니다.</span>
            )}
          </p>
        )}
        <dl className="mt-2 space-y-1">
          {Object.entries(draft.entity_binding_json).flatMap(([source, tokens]) =>
            Object.entries(tokens).map(([token, alias]) => (
              <div key={source + token} className="flex gap-3">
                <dt className="w-40 shrink-0 text-mute">
                  {source === "facts" ? "사실관계" : sourceName(source)} {token}
                </dt>
                <dd className="font-semibold">{aliasName(alias)}</dd>
              </div>
            )),
          )}
        </dl>
      </details>

      {approving && content && (
        <ApproveModal
          content={content}
          notice={draft.pseudonym_notice}
          onClose={() => setApproving(false)}
          onApprove={() => {
            setApproving(false);
            void act(async () => {
              await onApproving();
              await api.approveDraft(id, draft.verified_content_sha256 ?? "");
            });
          }}
        />
      )}
    </div>
  );
}

function Body({
  content,
  label,
  cited,
  onCite,
}: {
  content: DraftContent;
  label: (citation: DraftCitation) => string;
  cited: string;
  onCite: (key: string, citation: DraftCitation) => void;
}) {
  return (
    <div className="space-y-5">
      {content.missing_facts.length > 0 && (
        <section aria-label="빠진 사실" className="rounded-md border border-line bg-paper px-4 py-3 text-sm">
          <h3 className="font-bold">확인이 더 필요한 사실</h3>
          <ul className="mt-1 list-disc space-y-0.5 pl-5">
            {content.missing_facts.map((f, i) => (
              <li key={i}>{f}</li>
            ))}
          </ul>
        </section>
      )}
      <article aria-label="초안 본문" className="space-y-5 rounded-md border border-line bg-paper px-5 py-5">
        <h3 className="text-xl font-extrabold">{content.title}</h3>
        {content.sections.map((s, i) => (
          <section key={i}>
            {s.heading && <h4 className="font-bold">{s.heading}</h4>}
            <div className="mt-2 space-y-4">
              {s.paragraphs.map((p, j) => {
                const badge = BADGES[p.status];
                return (
                  <div key={j} data-status={p.status} className={`border-l-2 pl-3 ${EDGES[badge.tone]}`}>
                    <p className="leading-relaxed whitespace-pre-wrap">{p.text}</p>
                    <div className="mt-1.5 flex flex-wrap items-center gap-1.5 text-sm">
                      <span className={`rounded px-1.5 py-0.5 font-bold ${TONES[badge.tone]}`}>{badge.label}</span>
                      {p.status === "needs_source" && <span className="text-warn">법을 말하지만 인용이 없습니다</span>}
                      {p.citations.map((c) => (
                        <button
                          key={c.id}
                          type="button"
                          title={c.quote}
                          aria-pressed={cited === c.id}
                          onClick={() => onCite(c.id, c)}
                          className="rounded border border-act/30 bg-act-soft px-2 py-1 text-left font-semibold text-act hover:border-act aria-pressed:bg-act aria-pressed:text-white"
                        >
                          {label(c)}
                        </button>
                      ))}
                    </div>
                    {p.citations
                      .filter((c) => c.verdict && c.verdict !== "SUPPORTED")
                      .map((c) => (
                        <p key={c.id} className="mt-1 text-sm text-warn">
                          {label(c)} {c.verdict && VERDICTS[c.verdict]}: {c.reason}
                        </p>
                      ))}
                  </div>
                );
              })}
            </div>
          </section>
        ))}
      </article>
      {content.excluded.length > 0 && (
        <section aria-label="본문에서 뺀 내용" className="rounded-md border border-[#f0b48a] bg-warn-soft px-4 py-3 text-sm text-warn">
          <h3 className="font-bold">근거를 확인하지 못해 뺀 문단</h3>
          <p>서면에 쓰지 마세요.</p>
          <ul className="mt-2 list-disc space-y-1 pl-5">
            {content.excluded.map((e, i) => (
              <li key={i}>
                {e.text} <span className="font-semibold">({EXCLUDED_REASONS[e.reason] ?? e.reason})</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

function ApproveModal({
  content,
  notice,
  onApprove,
  onClose,
}: {
  content: DraftContent;
  notice: string;
  onApprove: () => void;
  onClose: () => void;
}) {
  const [checked, setChecked] = useState(false);
  const { bad, check } = unresolved(content);
  const open = bad + check > 0;
  return (
    <Modal title="이 초안을 승인할까요?" onClose={onClose}>
      <p className="mt-3 text-sm">승인하면 더 고칠 수 없습니다. {notice}</p>
      {open && (
        <div className="mt-4">
          <Notice tone="warn">
            불일치 {bad}개, 확인필요 {check}개 문단이 남아 있습니다.
          </Notice>
          <label className="mt-3 flex items-start gap-2 text-sm font-semibold">
            <input type="checkbox" className="mt-1" checked={checked} onChange={(e) => setChecked(e.target.checked)} />
            표시된 문단의 근거를 직접 확인했습니다.
          </label>
        </div>
      )}
      <div className="mt-5 flex justify-end gap-2">
        <Button variant="plain" onClick={onClose}>
          취소
        </Button>
        <Button disabled={open && !checked} onClick={onApprove}>
          승인
        </Button>
      </div>
    </Modal>
  );
}
