"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useRef, useState } from "react";
import { BudgetGauges, BudgetWarning, HardStopModal } from "@/components/budget-gauge";
import { DocumentViewer, type Highlight } from "@/components/document-viewer";
import type { CitedSpan } from "@/components/draft-detail";
import { DraftPanel } from "@/components/draft-panel";
import { MaskableText } from "@/components/maskable-text";
import { QaPanel } from "@/components/qa-panel";
import { ReviewPanel, toDraft, type ReviewDraft } from "@/components/review-panel";
import { Button, Disclaimer, Notice } from "@/components/ui";
import {
  api,
  ApiError,
  messageOf,
  type BudgetReport,
  type DocumentDetail,
  type DocumentSummary,
  type User,
} from "@/lib/api";
import { ROLES } from "@/lib/roles";
import { periodGauges, type Gauge } from "@/lib/budget";

const BUDGET_POLL_MS = 60_000;
const ACCEPT = ".pdf,.docx,.md,.txt";

export function Workspace() {
  const router = useRouter();
  const [user, setUser] = useState<User | null>(null);
  const [documents, setDocuments] = useState<DocumentSummary[]>([]);
  const [doc, setDoc] = useState<DocumentDetail | null>(null);
  const [highlight, setHighlight] = useState<Highlight | null>(null);
  const [draft, setDraft] = useState<ReviewDraft | null>(null);
  const [uploading, setUploading] = useState(false);
  const [tab, setTab] = useState<"qa" | "draft">("qa");
  const [error, setError] = useState("");
  const [gauges, setGauges] = useState<Gauge[]>([]);
  const [stop, setStop] = useState<{ report: BudgetReport | null } | null>(null);
  const acknowledged = useRef(false);
  const opening = useRef("");
  const file = useRef<HTMLInputElement>(null);

  /** 로그인이 풀렸으면 로그인 화면으로, 한도 중단이면 안내 창으로 보낸다. */
  const handle = useCallback(
    (e: unknown) => {
      if (!(e instanceof ApiError)) return;
      if (e.status === 401) router.replace("/login");
      if (e.code === "BUDGET_HARD_STOP") setStop({ report: e.report });
    },
    [router],
  );

  const refreshBudget = useCallback(async () => {
    try {
      const next = periodGauges(await api.budget());
      setGauges(next);
      const stopped = next.some((g) => g.level === "stopped");
      if (stopped && !acknowledged.current) setStop((old) => old ?? { report: null });
      if (!stopped) acknowledged.current = false;
    } catch (e) {
      handle(e);
    }
  }, [handle]);

  const open = useCallback(
    async (id: string, mark: Highlight | null = null) => {
      setError("");
      setHighlight(mark);
      opening.current = id;
      try {
        const next = await api.document(id);
        // 늦게 도착한 앞 요청이 나중에 고른 문서를 덮지 않게 한다.
        if (opening.current === id) setDoc(next);
      } catch (e) {
        setError(messageOf(e));
        handle(e);
      }
    },
    [handle],
  );

  useEffect(() => {
    let active = true;
    void (async () => {
      try {
        const [me, list] = await Promise.all([api.me(), api.documents()]);
        if (!active) return;
        setUser(me);
        setDocuments(list);
        const first = list.find((d) => d.is_public_corpus && d.doc_type === "statute") ?? list[0];
        if (first) void open(first.id);
        void refreshBudget();
      } catch (e) {
        if (!active) return;
        setError(messageOf(e));
        handle(e);
      }
    })();
    const timer = setInterval(() => void refreshBudget(), BUDGET_POLL_MS);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, [handle, open, refreshBudget]);

  async function upload(picked: File) {
    setUploading(true);
    setError("");
    try {
      setDraft(toDraft(await api.upload(picked)));
    } catch (e) {
      setError(messageOf(e));
      handle(e);
    } finally {
      setUploading(false);
      if (file.current) file.current.value = "";
    }
  }

  async function confirmed(documentId: string) {
    setDraft(null);
    void open(documentId);
    try {
      setDocuments(await api.documents());
    } catch (e) {
      handle(e);
    }
  }

  function cite(citation: CitedSpan) {
    const mark = { documentId: citation.document_id, start: citation.char_start, end: citation.char_end };
    if (doc?.id === citation.document_id) {
      opening.current = doc.id;
      setHighlight(mark);
    } else void open(citation.document_id, mark);
  }

  async function logout() {
    try {
      await api.logout();
    } finally {
      router.replace("/login");
    }
  }

  if (!user) {
    return (
      <div className="min-h-full">
        <Disclaimer />
        <div className="mx-auto max-w-md p-8">
          {error ? <Notice tone="stop">{error}</Notice> : <p className="text-mute">작업대를 여는 중입니다.</p>}
        </div>
      </div>
    );
  }

  const canWork = user.role !== "admin";
  return (
    <div className="flex min-h-full flex-col lg:h-full">
      <Disclaimer />
      <header className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 border-b border-line bg-paper px-5 py-2.5">
        <h1 className="text-lg font-extrabold tracking-tight">리걸AI 워크스페이스</h1>
        <div className="flex flex-wrap items-center gap-x-6 gap-y-2">
          <BudgetGauges gauges={gauges} />
          <Link href="/evals" className="rounded-md px-2 py-2 text-sm font-semibold text-act hover:bg-act-soft">
            평가
          </Link>
          {user.role !== "practitioner" && (
            <Link href="/roi" className="rounded-md px-2 py-2 text-sm font-semibold text-act hover:bg-act-soft">
              성과
            </Link>
          )}
          {!canWork && (
            <Link href="/admin" className="rounded-md px-2 py-2 text-sm font-semibold text-act hover:bg-act-soft">
              관리
            </Link>
          )}
          <p className="flex items-center gap-2 text-sm">
            <span className="font-semibold">{user.name}</span>
            <span className="rounded bg-ink px-1.5 py-0.5 text-[13px] font-semibold text-white">{ROLES[user.role]}</span>
            <Button variant="quiet" className="px-2" onClick={logout}>
              로그아웃
            </Button>
          </p>
        </div>
      </header>
      <BudgetWarning gauges={gauges} />

      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        <nav aria-label="문서" className="shrink-0 overflow-y-auto border-b border-line px-3 py-4 lg:w-56 lg:border-r lg:border-b-0">
          {canWork && (
            <>
              <Button className="w-full" disabled={uploading || !!draft} onClick={() => file.current?.click()}>
                {uploading ? "개인정보를 찾는 중" : "문서 올리기"}
              </Button>
              <input
                ref={file}
                type="file"
                accept={ACCEPT}
                aria-label="올릴 문서"
                className="hidden"
                onChange={(e) => {
                  const picked = e.target.files?.[0];
                  if (picked) void upload(picked);
                }}
              />
              <p className="mt-1.5 mb-4 px-1 text-[13px] text-mute">PDF, DOCX, MD, TXT 20MB까지</p>
            </>
          )}
          <DocumentList
            title={user.role === "admin" ? "올린 문서" : "내 문서"}
            empty="아직 없습니다"
            documents={documents.filter((d) => !d.is_public_corpus)}
            current={draft ? "" : (doc?.id ?? "")}
            disabled={!!draft}
            onOpen={open}
          />
          <DocumentList
            title="법령·계약서"
            empty="운영자가 자료를 등록해야 합니다"
            documents={documents.filter((d) => d.is_public_corpus && d.doc_type !== "precedent")}
            current={draft ? "" : (doc?.id ?? "")}
            disabled={!!draft}
            onOpen={open}
          />
          <DocumentList
            title="판례"
            empty="등록된 판례가 없습니다"
            documents={documents.filter((d) => d.is_public_corpus && d.doc_type === "precedent")}
            current={draft ? "" : (doc?.id ?? "")}
            disabled={!!draft}
            onOpen={open}
          />
        </nav>

        <main className="grid min-h-0 flex-1 lg:grid-cols-[minmax(0,55fr)_minmax(0,45fr)]">
          <section aria-label="문서 보기" className="flex h-[70vh] min-h-0 flex-col bg-paper lg:h-auto">
            {error && (
              <div className="p-4">
                <Notice tone="stop">{error}</Notice>
              </div>
            )}
            {draft ? (
              <>
                <header className="border-b border-line px-5 py-3">
                  <h2 className="text-lg font-bold">올린 원본</h2>
                  <p className="mt-0.5 text-sm text-mute">아직 저장하지 않았습니다. 검수를 마치면 가린 글만 남습니다.</p>
                </header>
                <div className="min-h-0 flex-1 overflow-y-auto px-6 py-5" tabIndex={0}>
                  <MaskableText
                    text={draft.text}
                    spans={draft.textSpans}
                    onChange={(textSpans) => setDraft({ ...draft, textSpans })}
                    label="본문에서 가릴 부분 선택"
                    className="mx-auto max-w-[68ch] leading-[1.85]"
                  />
                </div>
              </>
            ) : doc ? (
              <DocumentViewer doc={doc} highlight={highlight} onHighlight={setHighlight} />
            ) : (
              <p className="p-6 text-mute">왼쪽에서 문서를 고르세요.</p>
            )}
          </section>
          <section aria-label="작업" className="min-h-0 overflow-y-auto border-t border-line bg-[#f7f8f9] lg:border-t-0 lg:border-l">
            {draft && (
              <ReviewPanel
                key={draft.id}
                draft={draft}
                onChange={setDraft}
                onConfirmed={confirmed}
                onCancel={() => setDraft(null)}
              />
            )}
            {/* 검수하거나 탭을 옮겨도 앞선 답변과 작성 중인 초안을 잃지 않게 감추기만 한다. */}
            <div hidden={!!draft}>
              <div role="tablist" aria-label="작업 종류" className="flex border-b border-line bg-paper px-5">
                {(
                  [
                    ["qa", "질문"],
                    ["draft", "서면 초안"],
                  ] as const
                ).map(([value, name]) => (
                  <button
                    key={value}
                    id={`tab-${value}`}
                    type="button"
                    role="tab"
                    aria-selected={tab === value}
                    aria-controls={`panel-${value}`}
                    onClick={() => setTab(value)}
                    className="border-b-2 border-transparent px-3 py-2.5 text-sm font-semibold text-mute aria-selected:border-act aria-selected:text-act"
                  >
                    {name}
                  </button>
                ))}
              </div>
              <div id="panel-qa" role="tabpanel" aria-labelledby="tab-qa" hidden={tab !== "qa"}>
                {canWork ? (
                  <QaPanel
                    active={tab === "qa"}
                    documents={documents}
                    onCite={cite}
                    onSpent={refreshBudget}
                    onError={handle}
                  />
                ) : (
                  <p className="p-5 text-sm text-mute">
                    관리자는 문서를 열람할 수 있고 질문은 할 수 없습니다. 다른 사람이 올린 문서를 열면 감사 기록이 남습니다.
                  </p>
                )}
              </div>
              <div id="panel-draft" role="tabpanel" aria-labelledby="tab-draft" hidden={tab !== "draft"}>
                <DraftPanel
                  user={user}
                  active={tab === "draft"}
                  documents={documents}
                  onCite={cite}
                  onOpenDocument={open}
                  onSpent={refreshBudget}
                  onError={handle}
                />
              </div>
            </div>
          </section>
        </main>
      </div>

      {stop && (
        <HardStopModal
          gauges={gauges}
          report={stop.report}
          onClose={() => {
            acknowledged.current = true;
            setStop(null);
          }}
        />
      )}
    </div>
  );
}

function DocumentList({
  title,
  empty,
  documents,
  current,
  disabled,
  onOpen,
}: {
  title: string;
  empty: string;
  documents: DocumentSummary[];
  current: string;
  disabled: boolean;
  onOpen: (id: string) => void;
}) {
  return (
    <section className="mb-5">
      <h2 className="px-2 text-sm font-bold">{title}</h2>
      {documents.length === 0 && <p className="px-2 py-1 text-sm text-mute">{empty}</p>}
      <ul className="mt-1">
        {documents.map((d) => (
          <li key={d.id}>
            <button
              type="button"
              disabled={disabled}
              aria-current={current === d.id ? "page" : undefined}
              onClick={() => onOpen(d.id)}
              className="w-full rounded-md px-2 py-1.5 text-left text-sm leading-snug hover:bg-paper disabled:opacity-50 aria-[current]:bg-paper aria-[current]:font-bold aria-[current]:text-act"
            >
              {d.title}
            </button>
          </li>
        ))}
      </ul>
    </section>
  );
}
