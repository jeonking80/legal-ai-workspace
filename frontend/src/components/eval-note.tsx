"use client";

import { useCallback, useState } from "react";
import { Notice } from "@/components/ui";
import { ApiError, messageOf } from "@/lib/api";

/** 메모와 함께 저장한다. 이름처럼 보이는 말이 있으면 사람이 아니라고 확인한 뒤에만 다시 보낸다. */
export function useNotedSave(onError: (e: unknown) => void) {
  const [note, setNote] = useState("");
  const [asking, setAsking] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  /** 내용이 바뀌면 앞서 받은 개인정보 확인은 쓸 수 없다. */
  const recheck = useCallback(() => {
    setAsking(false);
    setConfirmed(false);
  }, []);
  const write = useCallback(
    (value: string) => {
      setNote(value);
      recheck();
    },
    [recheck],
  );

  async function save(send: (extra: { note: string; pii_confirmed: boolean }) => Promise<void>): Promise<boolean> {
    setBusy(true);
    setError("");
    try {
      await send({ note, pii_confirmed: confirmed });
      write("");
      return true;
    } catch (e) {
      if (e instanceof ApiError && e.code === "PII_CONFIRMATION_REQUIRED") setAsking(true);
      setError(messageOf(e));
      onError(e);
      return false;
    } finally {
      setBusy(false);
    }
  }

  const field = (label: string, maxLength = 1000) => (
    <div>
      <label className="block text-sm font-semibold">
        {label}
        <textarea
          value={note}
          onChange={(e) => write(e.target.value)}
          maxLength={maxLength}
          rows={2}
          className="mt-1 w-full rounded-md border border-line bg-paper px-3 py-2 text-sm font-normal"
        />
      </label>
      {error && (
        <div className="mt-2">
          <Notice tone="stop">{error}</Notice>
        </div>
      )}
      {asking && (
        <label className="mt-2 flex items-center gap-2 text-sm">
          <input type="checkbox" checked={confirmed} onChange={(e) => setConfirmed(e.target.checked)} />
          입력한 내용에 개인정보가 없음을 확인했습니다
        </label>
      )}
    </div>
  );
  return { note, busy, save, field, recheck };
}
