"use client";

import { useState } from "react";
import { TABLE } from "@/components/eval-runs";
import { Button, Modal, Notice } from "@/components/ui";
import { useLoaded } from "@/components/use-loaded";
import { api, messageOf, type AdminUser, type User } from "@/lib/api";
import { ROLES } from "@/lib/roles";

type Role = User["role"];

export function Users({ user, onError }: { user: User; onError: (e: unknown) => void }) {
  const { data, error, reload } = useLoaded(api.adminUsers, onError);
  const [change, setChange] = useState<{ target: AdminUser; role: Role } | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState("");

  async function apply(target: AdminUser, role: Role) {
    setBusy(true);
    setFailed("");
    try {
      await api.changeRole(target.id, role);
      setChange(null);
      await reload();
    } catch (e) {
      setFailed(messageOf(e));
      onError(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-label="사용자 목록">
      <p className="mb-3 text-sm text-mute">자기 역할은 바꿀 수 없습니다. 계정은 명령줄에서 만듭니다.</p>
      {error && <Notice tone="stop">{error}</Notice>}
      {!data && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {data && (
        <div className="overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE}>
            <thead>
              <tr>
                <th>이름</th>
                <th>이메일</th>
                <th>상태</th>
                <th>역할</th>
              </tr>
            </thead>
            <tbody>
              {data.map((u) => (
                <tr key={u.id}>
                  <td className="font-semibold">{u.name}</td>
                  <td>{u.email}</td>
                  <td>{u.is_active ? "사용 중" : "사용 중지"}</td>
                  <td>
                    {u.id === user.id ? (
                      ROLES[u.role]
                    ) : (
                      <select
                        aria-label={`${u.name} 역할`}
                        value={u.role}
                        onChange={(e) => {
                          setFailed("");
                          setChange({ target: u, role: e.target.value as Role });
                        }}
                        className="rounded-md border border-line bg-paper px-2 py-1.5 text-sm"
                      >
                        {Object.entries(ROLES).map(([value, name]) => (
                          <option key={value} value={value}>
                            {name}
                          </option>
                        ))}
                      </select>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {change && (
        <Modal title="역할을 바꿀까요?" onClose={() => setChange(null)}>
          <p className="mt-3">
            {change.target.name}: {ROLES[change.target.role]} → <strong>{ROLES[change.role]}</strong>
          </p>
          <ul className="mt-3 list-disc space-y-1 pl-5 text-sm">
            <li>이 사용자는 바로 로그아웃되고 다시 로그인해야 합니다.</li>
            {change.target.role === "reviewer" && (
              <li>맡고 있던 검토 중 승인·반려하지 않은 초안은 배정이 풀립니다. 승인한 기록은 그대로 남습니다.</li>
            )}
            {change.role === "admin" && <li>관리자는 모든 문서와 초안을 열람하고 이 화면을 쓸 수 있습니다.</li>}
          </ul>
          {failed && (
            <div className="mt-3">
              <Notice tone="stop">{failed}</Notice>
            </div>
          )}
          <div className="mt-5 flex justify-end gap-2">
            <Button variant="plain" onClick={() => setChange(null)}>
              취소
            </Button>
            <Button disabled={busy} onClick={() => void apply(change.target, change.role)}>
              역할 바꾸기
            </Button>
          </div>
        </Modal>
      )}
    </section>
  );
}
