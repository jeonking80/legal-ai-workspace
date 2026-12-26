"use client";

import { Button, Modal } from "@/components/ui";
import type { BudgetReport } from "@/lib/api";
import { SCOPE_LABELS, type Gauge } from "@/lib/budget";
import { isRunStep, STEP_LABELS } from "@/lib/draft";

const BAR = { unset: "bg-line", ok: "bg-act", warning: "bg-[#d9730d]", stopped: "bg-stop" };

function percent(ratio: number): string {
  return `${Math.round(ratio * 100)}%`;
}

export function BudgetGauges({ gauges }: { gauges: Gauge[] }) {
  return (
    <div className="flex gap-5">
      {gauges.map((g) => (
        <div
          key={g.scope}
          title={`사용 ${g.used.toLocaleString()} + 진행 중 ${g.reserved.toLocaleString()}토큰${g.limit ? ` / 한도 ${g.limit.toLocaleString()}` : ""}`}
          className="w-32 text-sm"
        >
          <div className="flex justify-between gap-2 tabular-nums">
            <span className="text-mute">{g.label} 사용량</span>
            <span className="font-semibold">
              {g.level === "stopped" ? "중단" : g.ratio === null ? "한도 없음" : percent(g.ratio)}
            </span>
          </div>
          <div
            role="meter"
            aria-label={`${g.label} 예산 사용률`}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.min(100, Math.round((g.ratio ?? 0) * 100))}
            className="mt-1 h-1.5 overflow-hidden rounded-full bg-line"
          >
            <div className={`h-full ${BAR[g.level]}`} style={{ width: percent(Math.min(1, g.ratio ?? 0)) }} />
          </div>
        </div>
      ))}
    </div>
  );
}

export function BudgetWarning({ gauges }: { gauges: Gauge[] }) {
  const warned = gauges.filter((g) => g.level === "warning");
  if (warned.length === 0) return null;
  return (
    <p role="alert" className="bg-warn-soft px-5 py-2 text-sm font-semibold text-warn">
      {warned.map((g) => `${g.label} 예산의 ${percent(g.ratio ?? 0)}`).join(", ")}를 썼습니다. 100%가 되면 새 질문이 자동으로
      멈춥니다.
    </p>
  );
}

export function HardStopModal({
  gauges,
  report,
  onClose,
}: {
  gauges: Gauge[];
  report: BudgetReport | null;
  onClose: () => void;
}) {
  const stopped = gauges.filter((g) => g.level === "stopped");
  return (
    <Modal title="예산 한도에 도달해 작업을 멈췄습니다" onClose={onClose}>
      <dl className="mt-4 space-y-2 text-sm">
        {stopped.map((g) => (
          <div key={g.scope} className="flex justify-between gap-4 border-b border-line pb-2">
            <dt className="font-semibold">{g.label} 한도</dt>
            <dd className="tabular-nums">
              {g.used.toLocaleString()}토큰 사용{g.limit ? ` / ${g.limit.toLocaleString()}` : ""}
            </dd>
          </div>
        ))}
        {report && (
          <>
            <div className="flex justify-between gap-4 border-b border-line pb-2">
              <dt className="font-semibold">초과한 항목</dt>
              <dd>{SCOPE_LABELS[report.exceeded_scope] ?? report.exceeded_scope}</dd>
            </div>
            <div className="flex justify-between gap-4 border-b border-line pb-2">
              <dt className="font-semibold">멈춘 곳</dt>
              <dd>
                {isRunStep(report.stopped_at_step) ? STEP_LABELS[report.stopped_at_step] : "답변 생성"}, 요청{" "}
                {report.requested_tokens.toLocaleString()}토큰
              </dd>
            </div>
          </>
        )}
      </dl>
      <p className="mt-4 text-sm text-mute">
        문서 열람은 계속할 수 있습니다. 질문과 초안 작성을 다시 하려면 운영자가 한도를 조정하거나 잠금을 풀어야 합니다.
      </p>
      <div className="mt-5 text-right">
        <Button onClick={onClose}>확인</Button>
      </div>
    </Modal>
  );
}
