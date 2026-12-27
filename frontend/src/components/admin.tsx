"use client";

import { AuditLogs } from "@/components/admin-audit";
import { BudgetLimits } from "@/components/admin-budget";
import { PiiRules } from "@/components/admin-pii";
import { Users } from "@/components/admin-users";
import { ConsoleShell } from "@/components/console-shell";
import { TABLE } from "@/components/eval-runs";
import { Notice } from "@/components/ui";
import { useLoaded } from "@/components/use-loaded";
import { api } from "@/lib/api";
import { DOC_TYPES } from "@/lib/admin";
import { when } from "@/lib/evals";

const TABS = [
  ["audit", "감사 기록"],
  ["users", "사용자"],
  ["budget", "예산"],
  ["pii", "개인정보 규칙"],
  ["documents", "자료 버전"],
] as const;

export function Admin() {
  return (
    <ConsoleShell title="관리" tabs={TABS}>
      {({ user, tab, onError }) => {
        if (user.role !== "admin") return { note: "관리 화면은 관리자만 쓸 수 있습니다." };
        const Panel = { audit: AuditLogs, users: Users, budget: BudgetLimits, pii: PiiRules, documents: Documents }[tab];
        return { panel: <Panel user={user} onError={onError} /> };
      }}
    </ConsoleShell>
  );
}

function Documents({ onError }: { onError: (e: unknown) => void }) {
  const { data, error } = useLoaded(api.adminDocuments, onError);
  return (
    <section aria-label="자료 버전 목록">
      <p className="mb-3 text-sm text-mute">
        법령·계약서·판례의 모든 버전입니다. 지난 버전은 검색에 쓰지 않고, 그 버전으로 만든 답변의 근거로만 남깁니다.
      </p>
      {error && <Notice tone="stop">{error}</Notice>}
      {!data && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {data && (
        <div className="overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE}>
            <thead>
              <tr>
                <th>자료</th>
                <th>종류</th>
                <th>버전</th>
                <th>시행일</th>
                <th>등록한 때</th>
                <th>상태</th>
              </tr>
            </thead>
            <tbody>
              {data.map((d) => (
                <tr key={d.id}>
                  <td className="font-semibold">{d.title}</td>
                  <td>{DOC_TYPES[d.doc_type]}</td>
                  <td>{d.version}</td>
                  <td>{d.effective_date ?? ""}</td>
                  <td>{when(d.created_at)}</td>
                  <td>{d.superseded_at ? `${when(d.superseded_at)}에 바뀜` : "쓰는 중"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
