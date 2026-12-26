"use client";

import { useState, type FormEvent } from "react";
import { MaskList } from "@/components/mask-list";
import { MaskableText } from "@/components/maskable-text";
import { Button, Modal, Notice } from "@/components/ui";
import { api, ApiError, messageOf } from "@/lib/api";
import { codePointLength, OffsetMap } from "@/lib/offsets";
import type { PiiSpan } from "@/lib/spans";

/** 확인 중인 글. 위치는 UTF-16 기준 */
export interface PiiCheck {
  text: string;
  spans: PiiSpan[];
}

export function PiiCheckModal({
  noun,
  action,
  check,
  error,
  busy,
  busyLabel,
  onChange,
  onConfirm,
  onClose,
}: {
  noun: string;
  action: string;
  check: PiiCheck;
  error: string;
  busy: boolean;
  busyLabel: string;
  onChange: (check: PiiCheck) => void;
  onConfirm: (check: PiiCheck) => void;
  onClose: () => void;
}) {
  const setSpans = (spans: PiiSpan[]) => onChange({ ...check, spans });
  return (
    <Modal title={`${noun}에 개인정보가 있습니다`} onClose={() => !busy && onClose()}>
      <p className="mt-2 text-sm text-mute">
        검게 표시한 부분을 가명으로 바꿉니다. 빠진 곳은 끌어서 선택하세요.
      </p>
      <MaskableText
        text={check.text}
        spans={check.spans}
        onChange={setSpans}
        label={`${noun}에서 가릴 부분 선택`}
        className="mt-3 rounded-md border border-line p-3 leading-relaxed"
      />
      <MaskList text={check.text} spans={check.spans} onChange={setSpans} />
      {error && (
        <div className="mt-3">
          <Notice tone="stop">{error}</Notice>
        </div>
      )}
      <div className="mt-5 flex justify-end gap-2">
        <Button variant="plain" disabled={busy} onClick={onClose}>
          {noun} 고치기
        </Button>
        <Button disabled={busy} onClick={() => onConfirm(check)}>
          {busy ? busyLabel : `${check.spans.length > 0 ? "가리고" : "가리지 않고"} ${action}`}
        </Button>
      </div>
    </Modal>
  );
}

/** 반려 의견·수정 지시 입력란. 개인정보가 있을 때만 확인 창을 연다. */
export function CheckedTextForm({
  id,
  label,
  hint,
  noun,
  action,
  variant = "primary",
  optional = false,
  maxLength = 2_000,
  disabled = false,
  onSend,
  onError,
}: {
  id: string;
  label: string;
  hint: string;
  noun: string;
  action: string;
  variant?: "primary" | "plain";
  optional?: boolean;
  maxLength?: number;
  disabled?: boolean;
  onSend: (text: string, spans?: PiiSpan[]) => Promise<void>;
  onError: (error: unknown) => void;
}) {
  const [text, setText] = useState("");
  const [check, setCheck] = useState<PiiCheck | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const length = codePointLength(text.trim());

  async function guarded(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (e) {
      // 가리지 않은 개인정보가 남았으면 창을 열어 둔 채 고치게 한다.
      if (!(e instanceof ApiError && e.code === "UNMASKED_PII")) setCheck(null);
      setError(messageOf(e));
      onError(e);
    } finally {
      setBusy(false);
    }
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void guarded(async () => {
      if (length === 0) return onSend("");
      const found = await api.checkTextPii(text);
      if (found.spans.length === 0) return onSend(found.text);
      const map = new OffsetMap(found.text);
      setCheck({ text: found.text, spans: found.spans.map((s) => map.rangeToUtf16(s)) });
    });
  }

  function confirm({ text: checked, spans }: PiiCheck) {
    const map = new OffsetMap(checked);
    void guarded(() => onSend(checked, spans.map((s) => map.rangeToCodePoint(s))));
  }

  return (
    <form onSubmit={submit}>
      <label htmlFor={id} className="text-sm font-bold">
        {label}
      </label>
      <textarea
        id={id}
        rows={3}
        value={text}
        placeholder={hint}
        onChange={(e) => setText(e.target.value)}
        className="mt-1 w-full resize-y rounded-md border border-line bg-paper px-3 py-2 text-sm leading-relaxed"
      />
      {length > maxLength && (
        <p role="alert" className="text-sm font-semibold text-stop">
          {maxLength.toLocaleString()}자까지 적을 수 있습니다.
        </p>
      )}
      {error && !check && <Notice tone="stop">{error}</Notice>}
      <Button
        type="submit"
        variant={variant}
        className="mt-2"
        disabled={disabled || busy || length > maxLength || (!optional && length < 2)}
      >
        {busy ? "처리하는 중" : action}
      </Button>
      {check && (
        <PiiCheckModal
          noun={noun}
          action={action}
          check={check}
          error={error}
          busy={busy}
          busyLabel="처리하는 중"
          onChange={setCheck}
          onConfirm={confirm}
          onClose={() => setCheck(null)}
        />
      )}
    </form>
  );
}
