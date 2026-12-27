"use client";

import { useState } from "react";
import { useNotedSave } from "@/components/eval-note";
import { TABLE } from "@/components/eval-runs";
import { Button, Modal, Notice } from "@/components/ui";
import { useLoaded } from "@/components/use-loaded";
import { api, type BudgetItem } from "@/lib/api";
import { amount, plain, positive, positiveInteger } from "@/lib/admin";
import { SCOPE_LABELS } from "@/lib/budget";

const INPUT = "mt-1 w-full rounded-md border border-line bg-paper px-3 py-2 text-sm font-normal";

export function BudgetLimits({ onError }: { onError: (e: unknown) => void }) {
  const { data, error, reload } = useLoaded(api.budget, onError);
  const [open, setOpen] = useState<{ item: BudgetItem; unlock: boolean } | null>(null);
  return (
    <section aria-label="예산 한도">
      <p className="mb-3 text-sm text-mute">
        한도에 닿으면 새 요청이 멈춥니다. 한도를 바꿔도 중단은 풀리지 않으므로 따로 풀어야 합니다.
      </p>
      {error && <Notice tone="stop">{error}</Notice>}
      {!data && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {data && (
        <div className="overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE}>
            <thead>
              <tr>
                <th>항목</th>
                <th>쓴 양</th>
                <th>토큰 한도</th>
                <th>금액 한도</th>
                <th>상태</th>
                <th>
                  <span className="sr-only">조정</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {data.map((item) => (
                <tr key={item.scope} className="whitespace-nowrap tabular-nums">
                  <td className="font-semibold">{SCOPE_LABELS[item.scope] ?? item.scope}</td>
                  <td>
                    {item.consumed_tokens === undefined
                      ? "건마다 셈"
                      : `${item.consumed_tokens.toLocaleString()}토큰 · ${amount(item.consumed_cost_usd)}`}
                  </td>
                  <td>{item.max_tokens?.toLocaleString() ?? "없음"}</td>
                  <td>{item.max_cost_usd === null ? "없음" : amount(item.max_cost_usd)}</td>
                  <td>
                    {item.hard_stop_locked ? (
                      <strong className="text-stop">중단됨</strong>
                    ) : item.scope === "demo_temp" ? (
                      "임시"
                    ) : item.calibration_status === "calibrated" ? (
                      "확정"
                    ) : (
                      "확정 전(요청 거부)"
                    )}
                    {!!item.one_time_override_tokens && (
                      <span className="block text-[13px] text-mute">
                        1회 추가 {item.one_time_override_tokens.toLocaleString()}토큰
                      </span>
                    )}
                  </td>
                  <td className="text-right whitespace-nowrap">
                    <Button
                      variant="quiet"
                      aria-label={`${SCOPE_LABELS[item.scope] ?? item.scope} 한도 바꾸기`}
                      onClick={() => setOpen({ item, unlock: false })}
                    >
                      바꾸기
                    </Button>
                    {item.hard_stop_locked && (
                      <Button
                        aria-label={`${SCOPE_LABELS[item.scope] ?? item.scope} 중단 풀기`}
                        onClick={() => setOpen({ item, unlock: true })}
                      >
                        중단 풀기
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {open && (
        <BudgetForm
          {...open}
          onError={onError}
          onClose={() => setOpen(null)}
          onSaved={async () => {
            setOpen(null);
            await reload();
          }}
        />
      )}
    </section>
  );
}

function BudgetForm({
  item,
  unlock,
  onError,
  onClose,
  onSaved,
}: {
  item: BudgetItem;
  unlock: boolean;
  onError: (e: unknown) => void;
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const label = SCOPE_LABELS[item.scope] ?? item.scope;
  const [tokens, setTokens] = useState(unlock ? "" : String(item.max_tokens ?? ""));
  const [cost, setCost] = useState(unlock ? "" : plain(item.max_cost_usd));
  const [once, setOnce] = useState("");
  const [calibrated, setCalibrated] = useState(item.calibration_status === "calibrated");
  const noted = useNotedSave(onError);

  const filled = (v: string) => !!v.trim();
  const entered = [tokens, cost, once].some(filled);
  const right = [tokens, once].filter(filled).every(positiveInteger) && [cost].filter(filled).every(positive);
  const valid = entered && right;
  const number = (value: string) => (value.trim() ? Number(value) : null);

  return (
    <Modal title={unlock ? `${label} 중단 풀기` : `${label} 한도 바꾸기`} onClose={onClose}>
      <form
        className="mt-4 space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          void noted
            .save((extra) =>
              unlock
                ? api.unlockBudget({
                    scope: item.scope,
                    new_limit_tokens: number(tokens),
                    new_limit_cost_usd: cost.trim() || null,
                    one_time_override_tokens: number(once),
                    ...extra,
                  })
                : api.setBudget({
                    scope: item.scope,
                    max_tokens: number(tokens),
                    max_cost_usd: cost.trim() || null,
                    calibrated,
                    ...extra,
                  }),
            )
            .then((saved) => (saved ? onSaved() : undefined));
        }}
      >
        <p className="text-sm text-mute">
          {unlock
            ? `새 한도나 1회 추가량 중 하나는 적어야 합니다. 지금 한도: ${item.max_tokens?.toLocaleString() ?? "없음"}토큰, ${item.max_cost_usd === null ? "금액 없음" : amount(item.max_cost_usd)}`
            : "비우면 그 한도를 없앱니다. 둘 중 하나는 있어야 합니다. 남아 있던 1회 추가량은 사라집니다."}
        </p>
        <label className="block text-sm font-semibold">
          {unlock ? "새 토큰 한도" : "토큰 한도"}
          <input inputMode="numeric" className={INPUT} value={tokens} onChange={(e) => setTokens(e.target.value)} />
        </label>
        <label className="block text-sm font-semibold">
          {unlock ? "새 금액 한도(달러)" : "금액 한도(달러)"}
          <input inputMode="decimal" className={INPUT} value={cost} onChange={(e) => setCost(e.target.value)} />
        </label>
        {unlock ? (
          <label className="block text-sm font-semibold">
            1회 추가 토큰
            <input inputMode="numeric" className={INPUT} value={once} onChange={(e) => setOnce(e.target.value)} />
          </label>
        ) : item.scope === "demo_temp" ? null : (
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" checked={calibrated} onChange={(e) => setCalibrated(e.target.checked)} />
            확정한 한도(끄면 이 항목의 요청을 거부합니다)
          </label>
        )}
        {!right && (
          <p className="text-sm text-warn">0보다 큰 숫자를 쉼표 없이 적어 주세요. 토큰은 소수로 적을 수 없습니다.</p>
        )}
        {noted.field("사유")}
        <div className="flex justify-end gap-2">
          <Button variant="plain" onClick={onClose}>
            취소
          </Button>
          <Button type="submit" disabled={noted.busy || !valid || !noted.note.trim()}>
            {unlock ? "중단 풀기" : "한도 저장"}
          </Button>
        </div>
      </form>
    </Modal>
  );
}
