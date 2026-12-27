"use client";

import { useEffect, useState } from "react";
import { TABLE } from "@/components/eval-runs";
import { Button, Notice } from "@/components/ui";
import { api, messageOf, type AdminUser, type AuditEntry, type AuditFilter } from "@/lib/api";
import { ACTORS, detailLines, EVENTS } from "@/lib/admin";
import { when } from "@/lib/evals";

const FIELD = "mt-1 block rounded-md border border-line bg-paper px-3 py-2 text-sm font-normal";

export function AuditLogs({ onError }: { onError: (e: unknown) => void }) {
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [filter, setFilter] = useState<AuditFilter>({});
  /** 지금까지 연 쪽들의 시작 번호. 첫 쪽은 undefined */
  const [pages, setPages] = useState<(number | undefined)[]>([undefined]);
  const [found, setFound] = useState<{ items: AuditEntry[]; next: number | null } | null>(null);
  const [error, setError] = useState("");
  const before = pages.at(-1);

  useEffect(() => {
    api.adminUsers().then(setUsers, onError);
  }, [onError]);
  useEffect(() => {
    let active = true; // 늦게 온 앞 조건의 결과가 지금 결과를 덮지 않게 한다.
    api.auditLogs({ ...filter, before }).then(
      (next) => {
        if (!active) return;
        setFound(next);
        setError("");
      },
      (e) => {
        if (!active) return;
        setError(messageOf(e));
        onError(e);
      },
    );
    return () => {
      active = false;
    };
  }, [filter, before, onError]);

  function narrow(change: AuditFilter) {
    setFilter({ ...filter, ...change });
    setPages([undefined]);
  }

  return (
    <section aria-label="감사 기록">
      <div role="group" aria-label="조건" className="mb-4 flex flex-wrap items-end gap-4">
        <label className="text-sm font-semibold">
          시작일
          <input type="date" className={FIELD} value={filter.start ?? ""} max={filter.end} onChange={(e) => narrow({ start: e.target.value || undefined })} />
        </label>
        <label className="text-sm font-semibold">
          종료일
          <input type="date" className={FIELD} value={filter.end ?? ""} min={filter.start} onChange={(e) => narrow({ end: e.target.value || undefined })} />
        </label>
        <label className="text-sm font-semibold">
          종류
          <select className={FIELD} value={filter.event_type ?? ""} onChange={(e) => narrow({ event_type: e.target.value || undefined })}>
            <option value="">모두</option>
            {Object.entries(EVENTS).map(([value, name]) => (
              <option key={value} value={value}>
                {name}
              </option>
            ))}
          </select>
        </label>
        <label className="text-sm font-semibold">
          사용자
          <select className={FIELD} value={filter.actor_id ?? ""} onChange={(e) => narrow({ actor_id: e.target.value || undefined })}>
            <option value="">모두</option>
            {users.map((u) => (
              <option key={u.id} value={u.id}>
                {u.name} ({u.email})
              </option>
            ))}
          </select>
        </label>
      </div>
      {error && <Notice tone="stop">{error}</Notice>}
      {!found && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {found?.items.length === 0 && <p className="text-mute">조건에 맞는 기록이 없습니다.</p>}
      {found && found.items.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE}>
            <thead>
              <tr>
                <th>때</th>
                <th>한 일</th>
                <th>사용자</th>
                <th>내용</th>
              </tr>
            </thead>
            <tbody>
              {found.items.map((entry) => (
                <tr key={entry.id} className="align-top">
                  <td className="whitespace-nowrap">{when(entry.created_at)}</td>
                  <td className="font-semibold">{EVENTS[entry.event_type] ?? entry.event_type}</td>
                  <td>
                    {entry.actor && `${entry.actor} · `}
                    {ACTORS[entry.actor_role] ?? entry.actor_role}
                  </td>
                  <td>
                    <details>
                      <summary className="text-act">자세히</summary>
                      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-[13px]">
                        {detailLines(entry).map(([key, value]) => (
                          <div key={key} className="contents">
                            <dt className="text-mute">{key}</dt>
                            <dd className="break-all">{value}</dd>
                          </div>
                        ))}
                      </dl>
                    </details>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <div className="mt-4 flex items-center gap-2">
        <Button variant="plain" disabled={pages.length === 1} onClick={() => setPages(pages.slice(0, -1))}>
          최근 쪽
        </Button>
        <Button variant="plain" disabled={!found?.next} onClick={() => found?.next && setPages([...pages, found.next])}>
          이전 쪽
        </Button>
        <span className="text-sm text-mute">{pages.length}쪽</span>
      </div>
    </section>
  );
}
