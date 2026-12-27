"use client";

import { useCallback, useState } from "react";
import { ConsoleShell } from "@/components/console-shell";
import { useNotedSave } from "@/components/eval-note";
import { TABLE } from "@/components/eval-runs";
import { Button, Notice } from "@/components/ui";
import { useLoaded } from "@/components/use-loaded";
import { positive } from "@/lib/admin";
import { api, messageOf, type Baseline, type TaskType } from "@/lib/api";
import { when } from "@/lib/evals";
import { duration, saving, TASKS, verdict } from "@/lib/roi";

const TABS = [
  ["summary", "시간 비교"],
  ["baselines", "손으로 한 시간"],
] as const;
const MAX_MINUTES = 7 * 24 * 60; // 서버의 상한
const FIELD = "mt-1 block rounded-md border border-line bg-paper px-3 py-2 text-sm font-normal";

export function Roi() {
  return (
    <ConsoleShell title="성과" tabs={TABS}>
      {({ user, tab, onError }) =>
        user.role === "practitioner"
          ? { note: "성과 화면은 검토자와 관리자가 볼 수 있습니다." }
          : { panel: tab === "summary" ? <Summary onError={onError} /> : <Baselines onError={onError} /> }
      }
    </ConsoleShell>
  );
}

function Summary({ onError }: { onError: (e: unknown) => void }) {
  const [start, setStart] = useState("");
  const [end, setEnd] = useState("");
  const load = useCallback(() => api.roiSummary({ start, end }), [start, end]);
  const { data, error } = useLoaded(load, onError);
  return (
    <section aria-label="시간 비교">
      <div role="group" aria-label="기간" className="mb-4 flex flex-wrap items-end gap-4">
        <label className="text-sm font-semibold">
          시작일
          <input type="date" className={FIELD} value={start} max={end} onChange={(e) => setStart(e.target.value)} />
        </label>
        <label className="text-sm font-semibold">
          종료일
          <input type="date" className={FIELD} value={end} min={start} onChange={(e) => setEnd(e.target.value)} />
        </label>
        <p className="max-w-xl text-sm text-mute">
          도구로 과업을 시작한 날로 고릅니다. 손으로 한 시간은 기간과 상관없이 모두 씁니다.
        </p>
      </div>
      {error && <Notice tone="stop">{error}</Notice>}
      {!data && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {data && (
        <>
          <div className="overflow-x-auto rounded-lg border border-line bg-paper">
            <table className={TABLE} aria-label="과업별 시간">
              <thead>
                <tr>
                  <th>과업</th>
                  <th>손으로 한 시간</th>
                  <th>도구로 끝낼 때까지</th>
                  <th>그중 일한 시간</th>
                  <th>끝낼 때까지 비교</th>
                  <th>비교에서 뺀 과업</th>
                </tr>
              </thead>
              <tbody>
                {data.types.map((t) => (
                  <tr key={t.task_type} className="align-top">
                    <td className="font-semibold whitespace-nowrap">{TASKS[t.task_type]}</td>
                    <td>
                      <Measure value={t.manual_median} count={t.manual_count} />
                    </td>
                    <td>
                      <Measure value={t.elapsed_median} count={t.passed} />
                    </td>
                    <td>
                      <Measure value={t.active_median} count={t.active_count} />
                      {t.active_saving !== null && (
                        <span className="block text-[13px] text-mute">{saving(t.active_saving)}</span>
                      )}
                    </td>
                    <td>
                      <strong>{saving(t.elapsed_saving)}</strong>
                      <span className="block text-[13px] text-mute">{verdict(t, data.target)}</span>
                    </td>
                    <td className="text-[13px]">
                      {t.task_type === "qa" && <span className="block">답을 얻지 못함 {t.failed}건</span>}
                      끝내지 않음 {t.unfinished}건
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="mt-3 max-w-3xl text-sm leading-relaxed text-mute">
            시간은 모두 중앙값이고, 목표는 끝낼 때까지 걸린 시간을 {data.target * 100}% 줄이는 것입니다. 초안은 사실관계를
            접수한 때부터 승인까지, 질의응답은 질문을 쓰기 시작한 때부터 답을 확인했다고 알릴 때까지 잽니다. 일한 시간은
            화면을 숨겼거나 5분 넘게 손대지 않은 동안을 뺀 값이고, 초안은 작성자와 검토자의 시간을 더합니다.
          </p>
          <h2 className="mt-6 font-bold">최근 끝낸 과업</h2>
          {data.recent.length === 0 ? (
            <p className="mt-1 text-sm text-mute">이 기간에 끝낸 과업이 없습니다.</p>
          ) : (
            <div className="mt-2 overflow-x-auto rounded-lg border border-line bg-paper">
              <table className={TABLE} aria-label="최근 끝낸 과업">
                <thead>
                  <tr>
                    <th>시작</th>
                    <th>과업</th>
                    <th>끝낼 때까지</th>
                    <th>일한 시간</th>
                    <th>결과</th>
                  </tr>
                </thead>
                <tbody>
                  {data.recent.map((t) => (
                    <tr key={t.id}>
                      <td>{when(t.started_at)}</td>
                      <td>{TASKS[t.task_type]}</td>
                      <td>{duration(t.elapsed_seconds)}</td>
                      <td>{t.active_seconds ? duration(t.active_seconds) : "기록 없음"}</td>
                      <td>{!t.quality_passed ? "답을 얻지 못함" : t.task_type === "qa" ? "답을 확인함" : "승인"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </>
      )}
    </section>
  );
}

function Measure({ value, count }: { value: number | null; count: number }) {
  return (
    <span className="whitespace-nowrap">
      {duration(value)} <span className="text-[13px] text-mute">({count}건)</span>
    </span>
  );
}

function Baselines({ onError }: { onError: (e: unknown) => void }) {
  const { data, error, reload } = useLoaded(api.baselines, onError);
  const [type, setType] = useState<TaskType>("qa");
  const [minutes, setMinutes] = useState("");
  const [failed, setFailed] = useState("");
  const [busy, setBusy] = useState("");
  const noted = useNotedSave(onError);
  const seconds = Math.round(Number(minutes) * 60);
  const valid = positive(minutes) && seconds >= 1 && Number(minutes) <= MAX_MINUTES;

  async function leaveOut(row: Baseline) {
    setBusy(row.id);
    setFailed("");
    try {
      await api.voidBaseline(row.id);
    } catch (e) {
      setFailed(messageOf(e));
      onError(e);
    }
    await reload();
    setBusy("");
  }

  return (
    <section aria-label="손으로 한 시간">
      <form
        aria-label="손으로 한 시간 등록"
        className="space-y-4 rounded-lg border border-line bg-paper p-5"
        onSubmit={(e) => {
          e.preventDefault();
          void noted
            .save(async (extra) => {
              await api.addBaseline({ task_type: type, seconds, ...extra });
            })
            .then((saved) => {
              if (!saved) return undefined;
              setMinutes("");
              return reload();
            });
        }}
      >
        <p className="text-sm text-mute">
          도구 없이 끝낸 과업을 한 건씩 적습니다. 도구로 할 때와 난도가 같고, 같은 품질 기준을 통과한 것만 넣으세요.
        </p>
        <div className="flex flex-wrap gap-4">
          <label className="text-sm font-semibold">
            과업
            <select className={FIELD} value={type} onChange={(e) => setType(e.target.value as TaskType)}>
              {Object.entries(TASKS).map(([value, name]) => (
                <option key={value} value={value}>
                  {name}
                </option>
              ))}
            </select>
          </label>
          <label className="text-sm font-semibold">
            걸린 시간(분)
            <input inputMode="decimal" className={FIELD} value={minutes} onChange={(e) => setMinutes(e.target.value)} />
          </label>
        </div>
        {minutes.trim() && !valid && <p className="text-sm text-warn">0보다 크고 {MAX_MINUTES.toLocaleString()} 이하인 숫자를 적어 주세요.</p>}
        {noted.field("어떤 과업이었나요")}
        <Button type="submit" disabled={noted.busy || !valid || !noted.note.trim()}>
          등록하기
        </Button>
      </form>
      {(error || failed) && (
        <div className="mt-4">
          <Notice tone="stop">{error || failed}</Notice>
        </div>
      )}
      {!data && !error && <p className="mt-4 text-mute">불러오는 중입니다.</p>}
      {data?.length === 0 && <p className="mt-4 text-sm text-mute">아직 등록한 시간이 없습니다.</p>}
      {data && data.length > 0 && (
        <div className="mt-5 overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE} aria-label="등록한 시간">
            <thead>
              <tr>
                <th>과업</th>
                <th>걸린 시간</th>
                <th>내용</th>
                <th>등록</th>
                <th>상태</th>
              </tr>
            </thead>
            <tbody>
              {data.map((row) => (
                <tr key={row.id} className={row.voided_at ? "text-mute" : ""}>
                  <td className="font-semibold whitespace-nowrap">{TASKS[row.task_type]}</td>
                  <td className="whitespace-nowrap">{duration(row.seconds)}</td>
                  <td>{row.note}</td>
                  <td>
                    {when(row.created_at)} · {row.author}
                  </td>
                  <td className="whitespace-nowrap">
                    {row.voided_at ? (
                      "계산에서 뺌"
                    ) : (
                      <Button variant="quiet" disabled={!!busy} onClick={() => void leaveOut(row)}>
                        계산에서 빼기
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
