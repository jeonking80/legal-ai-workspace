"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState } from "react";
import { ConfigVersions } from "@/components/eval-configs";
import { DatasetReview } from "@/components/eval-datasets";
import { EvalRuns } from "@/components/eval-runs";
import { Disclaimer, Notice } from "@/components/ui";
import { api, ApiError, messageOf, type User } from "@/lib/api";
import { ROLES } from "@/lib/roles";

const TABS = [
  ["runs", "평가 결과"],
  ["configs", "설정 버전"],
  ["datasets", "정답지 검수"],
] as const;

export function Evals() {
  const router = useRouter();
  const [user, setUser] = useState<User | null>(null);
  const [tab, setTab] = useState<(typeof TABS)[number][0]>("runs");
  const [error, setError] = useState("");

  const handle = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) router.replace("/login");
    },
    [router],
  );

  useEffect(() => {
    api.me().then(setUser, (e) => {
      setError(messageOf(e));
      handle(e);
    });
  }, [handle]);

  return (
    <div className="min-h-full">
      <Disclaimer />
      <header className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 border-b border-line bg-paper px-5 py-2.5">
        <h1 className="text-lg font-extrabold tracking-tight">평가</h1>
        <div className="flex items-center gap-4 text-sm">
          {user && (
            <p className="flex items-center gap-2">
              <span className="font-semibold">{user.name}</span>
              <span className="rounded bg-ink px-1.5 py-0.5 text-[13px] font-semibold text-white">{ROLES[user.role]}</span>
            </p>
          )}
          <Link href="/" className="rounded-md px-2 py-2 font-semibold text-act hover:bg-act-soft">
            작업대로
          </Link>
        </div>
      </header>
      <main className="mx-auto max-w-6xl px-5 py-5">
        {error && <Notice tone="stop">{error}</Notice>}
        {user && (
          <>
            <div role="tablist" aria-label="평가 메뉴" className="flex border-b border-line">
              {TABS.map(([value, name]) => (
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
            {user.role !== "reviewer" && (
              <p className="mt-4 text-sm text-mute">결과를 볼 수 있습니다. 실행, 설정, 판정, 검수는 검토자만 합니다.</p>
            )}
            <div id={`panel-${tab}`} role="tabpanel" aria-labelledby={`tab-${tab}`} className="mt-5">
              {tab === "runs" ? (
                <EvalRuns canJudge={user.role === "reviewer"} onError={handle} />
              ) : tab === "configs" ? (
                <ConfigVersions canEdit={user.role === "reviewer"} onError={handle} onStarted={() => setTab("runs")} />
              ) : (
                <DatasetReview canReview={user.role === "reviewer"} onError={handle} />
              )}
            </div>
          </>
        )}
      </main>
    </div>
  );
}
