"use client";

import { useState } from "react";
import { MaskList } from "@/components/mask-list";
import { MaskableText } from "@/components/maskable-text";
import { Button, Notice } from "@/components/ui";
import { api, ApiError, messageOf, type Review } from "@/lib/api";
import { OffsetMap } from "@/lib/offsets";
import type { PiiSpan } from "@/lib/spans";

/** 화면에서는 UTF-16 위치로 다루고 서버와 주고받을 때만 바꾼다. */
export interface ReviewDraft {
  id: string;
  text: string;
  title: string;
  textSpans: PiiSpan[];
  titleSpans: PiiSpan[];
  warnings: string[];
}

export function toDraft(review: Review): ReviewDraft {
  const text = new OffsetMap(review.text);
  const title = new OffsetMap(review.title);
  return {
    id: review.review_session_id,
    text: review.text,
    title: review.title,
    textSpans: review.text_spans.map((s) => text.rangeToUtf16(s)),
    titleSpans: review.title_spans.map((s) => title.rangeToUtf16(s)),
    warnings: review.warnings,
  };
}

export function ReviewPanel({
  draft,
  onChange,
  onConfirmed,
  onCancel,
}: {
  draft: ReviewDraft;
  onChange: (draft: ReviewDraft) => void;
  onConfirmed: (documentId: string) => void;
  onCancel: () => void;
}) {
  const [type, setType] = useState<"contract" | "case_doc">("contract");
  const [purge, setPurge] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [expired, setExpired] = useState(false);

  async function confirm() {
    setBusy(true);
    setError("");
    const text = new OffsetMap(draft.text);
    const title = new OffsetMap(draft.title);
    try {
      const { document_id } = await api.confirm(draft.id, {
        doc_type: type,
        text_spans: draft.textSpans.map((s) => text.rangeToCodePoint(s)),
        title_spans: draft.titleSpans.map((s) => title.rangeToCodePoint(s)),
      });
      onConfirmed(document_id);
    } catch (e) {
      setError(messageOf(e));
      setExpired(e instanceof ApiError && e.status === 404);
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6 p-5">
      <div>
        <h2 className="text-lg font-bold">가릴 개인정보를 확인해 주세요</h2>
        <p className="mt-1 text-sm text-mute">
          검게 표시한 부분은 [인물A] 같은 가명으로 바뀝니다. 빠진 곳은 왼쪽 글에서 끌어 선택하면 같은 표현이 모두 가려집니다.
        </p>
      </div>
      {draft.warnings.map((w) => (
        <Notice key={w} tone="warn">
          {w}
        </Notice>
      ))}
      <section>
        <h3 className="font-bold">문서 이름</h3>
        <MaskableText
          text={draft.title}
          spans={draft.titleSpans}
          onChange={(titleSpans) => onChange({ ...draft, titleSpans })}
          label="문서 이름에서 가릴 부분 선택"
          className="mt-2 rounded-md border border-line bg-paper px-3 py-2"
        />
        <MaskList
          text={draft.title}
          spans={draft.titleSpans}
          onChange={(titleSpans) => onChange({ ...draft, titleSpans })}
        />
      </section>
      <section>
        <h3 className="font-bold">본문</h3>
        <MaskList
          text={draft.text}
          spans={draft.textSpans}
          onChange={(textSpans) => onChange({ ...draft, textSpans })}
        />
      </section>
      <fieldset>
        <legend className="font-bold">문서 종류</legend>
        <div className="mt-2 flex gap-5 text-sm">
          {(
            [
              ["contract", "계약서"],
              ["case_doc", "사건 문서"],
            ] as const
          ).map(([value, name]) => (
            <label key={value} className="flex items-center gap-2 py-1">
              <input type="radio" name="doc_type" checked={type === value} onChange={() => setType(value)} />
              {name}
            </label>
          ))}
        </div>
      </fieldset>
      <label className="flex items-start gap-2 text-sm font-semibold">
        <input type="checkbox" className="mt-1" checked={purge} onChange={(e) => setPurge(e.target.checked)} />
        문서 이름과 본문을 확인했습니다. 검수를 마치면 올린 원본이 즉시 폐기되는 것에 동의합니다.
      </label>
      {error && <Notice tone="stop">{error}</Notice>}
      <div className="flex gap-2">
        <Button onClick={confirm} disabled={!purge || busy || expired}>
          {busy ? "저장하는 중" : "검수 완료"}
        </Button>
        <Button variant="plain" onClick={onCancel} disabled={busy}>
          {expired ? "닫고 다시 올리기" : "취소"}
        </Button>
      </div>
      <p className="text-sm text-mute">취소하면 저장하지 않으며, 임시로 둔 원본은 30분 안에 지워집니다.</p>
    </div>
  );
}
