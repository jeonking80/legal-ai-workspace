"use client";

import { ConsoleShell } from "@/components/console-shell";
import { ConfigVersions } from "@/components/eval-configs";
import { DatasetReview } from "@/components/eval-datasets";
import { EvalRuns } from "@/components/eval-runs";

const TABS = [
  ["runs", "평가 결과"],
  ["configs", "설정 버전"],
  ["datasets", "정답지 검수"],
] as const;

export function Evals() {
  return (
    <ConsoleShell title="평가" tabs={TABS}>
      {({ user, tab, onTab, onError }) => {
        const reviewer = user.role === "reviewer";
        return {
          note: !reviewer && "결과를 볼 수 있습니다. 실행, 설정, 판정, 검수는 검토자만 합니다.",
          panel:
            tab === "runs" ? (
              <EvalRuns canJudge={reviewer} onError={onError} />
            ) : tab === "configs" ? (
              <ConfigVersions canEdit={reviewer} onError={onError} onStarted={() => onTab("runs")} />
            ) : (
              <DatasetReview canReview={reviewer} onError={onError} />
            ),
        };
      }}
    </ConsoleShell>
  );
}
