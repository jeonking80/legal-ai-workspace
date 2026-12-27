"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Disclaimer, Notice } from "@/components/ui";
import { api, ApiError, messageOf, type User } from "@/lib/api";
import { ROLES } from "@/lib/roles";

/** 평가·관리 화면의 머리글과 탭. 로그인이 풀리면 로그인 화면으로 보낸다. */
export function ConsoleShell<T extends string>({
  title,
  tabs,
  children,
}: {
  title: string;
  tabs: readonly (readonly [T, string])[];
  children: (props: { user: User; tab: T; onTab: (tab: T) => void; onError: (e: unknown) => void }) => {
    note?: ReactNode;
    /** 없으면 탭을 보이지 않는다. */
    panel?: ReactNode;
  };
}) {
  const router = useRouter();
  const [user, setUser] = useState<User | null>(null);
  const [tab, setTab] = useState<T>(() => tabs[0]![0]);
  const [error, setError] = useState("");

  const onError = useCallback(
    (e: unknown) => {
      if (e instanceof ApiError && e.status === 401) router.replace("/login");
    },
    [router],
  );
  useEffect(() => {
    api.me().then(setUser, (e) => {
      setError(messageOf(e));
      onError(e);
    });
  }, [onError]);

  const body = user && children({ user, tab, onTab: setTab, onError });
  return (
    <div className="min-h-full">
      <Disclaimer />
      <header className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2 border-b border-line bg-paper px-5 py-2.5">
        <h1 className="text-lg font-extrabold tracking-tight">{title}</h1>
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
        {body?.panel && (
          <div role="tablist" aria-label={`${title} 메뉴`} className="flex flex-wrap border-b border-line">
            {tabs.map(([value, name]) => (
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
        )}
        {body?.note && <p className="mt-4 text-sm text-mute">{body.note}</p>}
        {body?.panel && (
          <div id={`panel-${tab}`} role="tabpanel" aria-labelledby={`tab-${tab}`} className="mt-5">
            {body.panel}
          </div>
        )}
      </main>
    </div>
  );
}
