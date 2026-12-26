"use client";

import { useCallback, useEffect, useState } from "react";
import { EvalComparison } from "@/components/eval-compare";
import { EvalResultView } from "@/components/eval-result";
import { Button, Notice } from "@/components/ui";
import { api, messageOf, type Comparison, type EvalRun, type EvalRunDetail } from "@/lib/api";
import {
  comparable,
  DATASETS,
  finalVerdict,
  inOrder,
  percent,
  RUN_STATUS,
  TAGS,
  VERDICTS,
  when,
} from "@/lib/evals";

const TONES = { pass: "bg-act-soft text-act", fail: "bg-stop text-white", needs_human_review: "bg-warn-soft text-warn" };
export const TABLE = "w-full border-collapse text-left text-sm [&_td]:border-t [&_td]:border-line [&_td]:px-3 [&_td]:py-2 [&_th]:px-3 [&_th]:py-2 [&_th]:font-semibold [&_th]:text-mute";

export function VerdictBadge({ verdict }: { verdict: keyof typeof TONES }) {
  return (
    <span className={`rounded px-1.5 py-0.5 text-[13px] font-semibold whitespace-nowrap ${TONES[verdict]}`}>
      {VERDICTS[verdict]}
    </span>
  );
}

export function EvalRuns({ canJudge, onError }: { canJudge: boolean; onError: (e: unknown) => void }) {
  const [runs, setRuns] = useState<EvalRun[] | null>(null);
  const [run, setRun] = useState<EvalRunDetail | null>(null);
  const [picked, setPicked] = useState<EvalRun[]>([]);
  const [comparison, setComparison] = useState<Comparison | null>(null);
  const [error, setError] = useState("");

  const guard = useCallback(
    async (work: () => Promise<void>) => {
      setError("");
      try {
        await work();
      } catch (e) {
        setError(messageOf(e));
        onError(e);
      }
    },
    [onError],
  );
  const refresh = useCallback(async () => setRuns(await api.evalRuns()), []);
  useEffect(() => {
    api.evalRuns().then(setRuns, (e) => {
      setError(messageOf(e));
      onError(e);
    });
  }, [onError]);

  const [first, second] = picked;

  function pick(next: EvalRun) {
    setPicked(picked.some((p) => p.id === next.id) ? picked.filter((p) => p.id !== next.id) : [...picked, next]);
  }

  if (comparison) return <EvalComparison comparison={comparison} onBack={() => setComparison(null)} />;
  if (run)
    return (
      <RunDetail
        key={run.id}
        run={run}
        canJudge={canJudge}
        onError={onError}
        onChanged={async () => setRun(await api.evalRun(run.id))}
        onBack={() => {
          setRun(null);
          void guard(refresh);
        }}
      />
    );
  return (
    <section aria-label="평가 실행 목록">
      {error && <Notice tone="stop">{error}</Notice>}
      {runs?.length === 0 && <p className="text-mute">아직 평가한 기록이 없습니다. 평가는 운영자가 실행합니다.</p>}
      {!runs && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {!!runs?.length && (
        <>
          <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
            <p className="text-sm text-mute">
              비교할 실행 두 개를 고르세요. 문항과 반복 횟수가 같고 끝난 실행끼리만 비교할 수 있습니다.
            </p>
            <Button
              disabled={!second}
              onClick={() =>
                void guard(async () => {
                  if (!first || !second) return;
                  const [base, target] = inOrder(first, second);
                  setComparison(await api.compareRuns(base.id, target.id));
                })
              }
            >
              두 실행 비교
            </Button>
          </div>
          <div className="overflow-x-auto rounded-lg border border-line bg-paper">
            <table className={TABLE}>
              <thead>
                <tr>
                  <th>비교</th>
                  <th>실행</th>
                  <th>상태</th>
                  <th>통과</th>
                  <th>판정 대기</th>
                  <th>비용</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => {
                  const chosen = picked.some((p) => p.id === r.id);
                  const allowed = chosen || (first ? !second && comparable(first, r) : r.status === "completed");
                  const passed = r.headline.find((m) => m.key === "overall" || m.key === "passed");
                  return (
                    <tr key={r.id}>
                      <td>
                        <input
                          type="checkbox"
                          aria-label={`${when(r.created_at)} 실행을 비교에 넣기`}
                          checked={chosen}
                          disabled={!allowed}
                          onChange={() => pick(r)}
                        />
                      </td>
                      <td>
                        <button
                          type="button"
                          className="text-left font-semibold text-act hover:underline"
                          onClick={() => void guard(async () => setRun(await api.evalRun(r.id)))}
                        >
                          {DATASETS[r.dataset] ?? r.dataset}
                        </button>
                        <p className="text-[13px] text-mute">
                          {when(r.created_at)} · {r.item_ids.length}문항
                          {r.repeat_count > 1 && ` ${r.repeat_count}회`} · {r.model}
                        </p>
                      </td>
                      <td>{RUN_STATUS[r.status]}</td>
                      <td>{r.is_measurement && passed ? percent(passed) : "측정값 아님"}</td>
                      <td>{r.pending}건</td>
                      <td>{r.spent ? `$${Number(r.spent.estimated_cost_usd).toFixed(2)}` : "없음"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  );
}

function RunDetail({
  run,
  canJudge,
  onChanged,
  onError,
  onBack,
}: {
  run: EvalRunDetail;
  canJudge: boolean;
  onChanged: () => Promise<void>;
  onError: (e: unknown) => void;
  onBack: () => void;
}) {
  const [open, setOpen] = useState<{ item: string; repeat: number } | null>(null);
  if (open)
    return (
      <EvalResultView
        key={`${open.item}#${open.repeat}`}
        runId={run.id}
        itemId={open.item}
        repeat={open.repeat}
        canJudge={canJudge}
        onChanged={onChanged}
        onError={onError}
        onBack={() => setOpen(null)}
      />
    );
  return (
    <section aria-label="평가 실행">
      <Button variant="quiet" className="-ml-4" onClick={onBack}>
        목록으로
      </Button>
      <h2 className="mt-1 text-xl font-bold">{DATASETS[run.dataset] ?? run.dataset}</h2>
      <p className="mt-1 text-sm text-mute">
        {when(run.created_at)} · {RUN_STATUS[run.status]} · {run.model}
      </p>
      {run.is_measurement ? (
        <dl className="mt-4 grid gap-x-8 gap-y-3 sm:grid-cols-3 lg:grid-cols-4">
          {run.headline.map((m) => (
            <div key={m.key}>
              <dt className="text-sm text-mute">{m.label}</dt>
              <dd className="font-bold">{percent(m)}</dd>
              {m.target !== null && <dd className="text-[13px] text-mute">목표 {Math.round(m.target * 100)}% 이상</dd>}
            </div>
          ))}
        </dl>
      ) : (
        <p className="mt-4 text-sm text-mute">모의 응답으로 돌린 실행이라 품질 지표를 보여 주지 않습니다.</p>
      )}
      <div className="mt-5 overflow-x-auto rounded-lg border border-line bg-paper">
        <table className={TABLE}>
          <thead>
            <tr>
              <th>문항</th>
              <th>결과</th>
              <th>오류 분류</th>
            </tr>
          </thead>
          <tbody>
            {run.items.map((i) => (
              <tr key={`${i.item_id}#${i.repeat}`}>
                <td>
                  <button
                    type="button"
                    className="text-left hover:underline"
                    onClick={() => setOpen({ item: i.item_id, repeat: i.repeat })}
                  >
                    <span className="font-semibold text-act">
                      {i.item_id}
                      {run.repeat_count > 1 && ` (${i.repeat}회차)`}
                    </span>{" "}
                    {i.title}
                  </button>
                </td>
                <td>
                  <VerdictBadge verdict={finalVerdict(i)} />
                </td>
                <td>{i.human_tags.map((t) => TAGS[t] ?? t).join(", ")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
