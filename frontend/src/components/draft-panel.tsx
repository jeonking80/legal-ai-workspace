"use client";

import { useEffect, useState } from "react";
import { DraftDetailView, type CitedSpan } from "@/components/draft-detail";
import { DraftIntake } from "@/components/draft-intake";
import { Button, Notice } from "@/components/ui";
import { useWorkTimer } from "@/components/use-work-timer";
import { api, messageOf, type DocumentSummary, type DraftSummary, type User } from "@/lib/api";
import { DOC_NAMES, STATUS_LABELS } from "@/lib/draft";

type View = { name: "list" } | { name: "new" } | { name: "draft"; id: string; autoStart: boolean };

const TIME = new Intl.DateTimeFormat("ko-KR", { dateStyle: "medium", timeStyle: "short" });

export function DraftPanel({
  user,
  active,
  documents,
  onCite,
  onOpenDocument,
  onSpent,
  onError,
}: {
  user: User;
  active: boolean;
  documents: DocumentSummary[];
  onCite: (citation: CitedSpan) => void;
  onOpenDocument: (id: string) => void;
  onSpent: () => void;
  onError: (error: unknown) => void;
}) {
  const [view, setView] = useState<View>({ name: "list" });
  // 시간을 재는 단위. 새 초안은 서버가 정한 시작 시각이고, 접수가 만료돼 시작 시각이 바뀌면 다시 잰다.
  const [run, setRun] = useState<string | null>(null);
  const flush = useWorkTimer(user.role === "admin" ? null : run, view.name === "draft" ? view.id : null, active);
  if (view.name === "new") {
    return (
      <DraftIntake
        documents={documents}
        onSubmitted={setRun}
        onCreated={(id) => setView({ name: "draft", id, autoStart: true })}
        onCancel={() => {
          setView({ name: "list" });
          setRun(null);
        }}
        onError={onError}
      />
    );
  }
  if (view.name === "draft") {
    return (
      <DraftDetailView
        key={view.id}
        id={view.id}
        user={user}
        documents={documents}
        autoStart={view.autoStart}
        onCite={onCite}
        onOpenDocument={onOpenDocument}
        onSpent={onSpent}
        onError={onError}
        onApproving={flush}
        onBack={() => {
          setView({ name: "list" });
          setRun(null);
        }}
      />
    );
  }
  return (
    <DraftList
      user={user}
      active={active}
      onNew={() => setView({ name: "new" })}
      onOpen={(id) => {
        setView({ name: "draft", id, autoStart: false });
        setRun(id);
      }}
      onError={onError}
    />
  );
}

function DraftList({
  user,
  active,
  onNew,
  onOpen,
  onError,
}: {
  user: User;
  active: boolean;
  onNew: () => void;
  onOpen: (id: string) => void;
  onError: (error: unknown) => void;
}) {
  const [drafts, setDrafts] = useState<DraftSummary[] | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!active) return; // 탭으로 돌아올 때마다 새로 읽는다
    let alive = true;
    api.drafts().then(
      (list) => {
        if (!alive) return;
        setDrafts(list);
        setError("");
      },
      (e: unknown) => {
        if (!alive) return;
        setError(messageOf(e));
        onError(e);
      },
    );
    return () => {
      alive = false;
    };
  }, [active, onError]);

  const mine = drafts?.filter((d) => d.author_id === user.id) ?? [];
  const others = drafts?.filter((d) => user.role === "admin" || d.author_id !== user.id) ?? [];
  return (
    <div className="space-y-6 p-5">
      {user.role !== "admin" && <Button onClick={onNew}>새 초안 쓰기</Button>}
      {error && <Notice tone="stop">{error}</Notice>}
      {drafts && user.role !== "admin" && (
        <Drafts title="내 초안" empty="사실관계를 적으면 조문과 판례를 인용한 서면 초안을 만듭니다." drafts={mine} onOpen={onOpen} />
      )}
      {drafts && user.role !== "practitioner" && (
        <Drafts
          title={user.role === "admin" ? "모든 초안" : "검토할 초안"}
          empty="아직 없습니다."
          drafts={others}
          onOpen={onOpen}
        />
      )}
      {user.role === "admin" && <p className="text-sm text-mute">초안을 열면 감사 기록이 남습니다.</p>}
    </div>
  );
}

function Drafts({
  title,
  empty,
  drafts,
  onOpen,
}: {
  title: string;
  empty: string;
  drafts: DraftSummary[];
  onOpen: (id: string) => void;
}) {
  return (
    <section>
      <h2 className="font-bold">{title}</h2>
      {drafts.length === 0 ? (
        <p className="mt-1 text-sm text-mute">{empty}</p>
      ) : (
        <ul className="mt-2 divide-y divide-line rounded-md border border-line bg-paper">
          {drafts.map((d) => (
            <li key={d.id}>
              <button
                type="button"
                onClick={() => onOpen(d.id)}
                className="flex w-full items-center justify-between gap-3 px-4 py-3 text-left hover:bg-act-soft"
              >
                <span className="min-w-0">
                  <span className="font-semibold">{d.title ?? DOC_NAMES[d.doc_type]}</span>
                  <span className="block text-sm text-mute">
                    {DOC_NAMES[d.doc_type]}, {TIME.format(new Date(d.updated_at))}
                  </span>
                </span>
                <span className="shrink-0 text-sm font-semibold">{STATUS_LABELS[d.status]}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
