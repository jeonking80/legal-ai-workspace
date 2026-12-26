"use client";

import { useEffect, useRef, useState } from "react";
import { Button, Modal, Notice } from "@/components/ui";
import { api, ApiError, messageOf, type CostEstimate } from "@/lib/api";

/** 최대 비용을 보여 주고 확인을 받은 뒤에만 실행한다. 그사이 값이 달라지면 다시 셈해 보여 준다. */
export function CostConfirm({
  title,
  estimate,
  run,
  onDone,
  onClose,
  onError,
}: {
  title: string;
  estimate: () => ReturnType<typeof api.estimateRun>;
  run: (cost: string) => Promise<unknown>;
  onDone: () => void;
  onClose: () => void;
  onError: (e: unknown) => void;
}) {
  const [cost, setCost] = useState<CostEstimate | null>(null);
  const [round, setRound] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const latest = useRef({ estimate, onError });
  useEffect(() => {
    latest.current = { estimate, onError };
  });
  useEffect(() => {
    let current = true;
    latest.current.estimate().then(
      (found) => current && setCost(found),
      (e) => {
        if (!current) return;
        setError(messageOf(e));
        latest.current.onError(e);
      },
    );
    return () => {
      current = false;
    };
  }, [round]);

  async function start(confirmed: string) {
    setBusy(true);
    setError("");
    try {
      await run(confirmed);
      onDone();
    } catch (e) {
      setError(messageOf(e));
      setBusy(false);
      if (e instanceof ApiError && e.code === "EVAL_COST_CHANGED") {
        setCost(null);
        setRound((n) => n + 1);
      }
      onError(e);
    }
  }

  return (
    <Modal title={title} onClose={onClose}>
      {error && <Notice tone="stop">{error}</Notice>}
      {!cost && !error && <p className="text-sm text-mute">최대 비용을 계산하는 중입니다.</p>}
      {cost && (
        <>
          <p className="text-sm leading-relaxed">
            {cost.items}문항에 AI를 최대 {cost.calls}번 부르고, 비용은 많아야{" "}
            <strong>${Number(cost.max_cost_usd).toFixed(2)}</strong>입니다. 실제로는 대개 이보다 적게 듭니다.
          </p>
          <div className="mt-4 flex gap-2">
            <Button disabled={busy} onClick={() => void start(cost.max_cost_usd)}>
              {busy ? "시작하는 중" : "비용 확인하고 실행"}
            </Button>
            <Button variant="plain" onClick={onClose}>
              취소
            </Button>
          </div>
        </>
      )}
    </Modal>
  );
}
