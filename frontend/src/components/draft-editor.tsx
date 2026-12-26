"use client";

import { useState } from "react";
import { Button, Notice } from "@/components/ui";
import { api, ApiError, messageOf, type DraftContent, type DraftDetail, type DraftEdit } from "@/lib/api";
import { batches, pruneEdit, toEdit } from "@/lib/draft";
import { OffsetMap } from "@/lib/offsets";

const FIELD = "w-full rounded-md border border-line bg-paper px-3 py-2";

/** 글은 자유롭게 고치고, 인용은 이미 확인된 것을 빼는 것만 할 수 있다. */
export function DraftEditor({
  draft,
  content,
  citationLabel,
  onSaved,
  onCancel,
  onError,
}: {
  draft: DraftDetail;
  content: DraftContent;
  citationLabel: (id: string) => string;
  onSaved: () => void;
  onCancel: () => void;
  onError: (error: unknown) => void;
}) {
  const [edit, setEdit] = useState<DraftEdit>(() => toEdit(content));
  const [suspects, setSuspects] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const pruned = pruneEdit(edit);

  function change(next: DraftEdit) {
    setSuspects([]); // 글이 바뀌면 개인정보가 아니라는 확인도 다시 받는다
    setEdit(next);
  }

  function changeSection(index: number, update: (s: DraftEdit["sections"][number]) => DraftEdit["sections"][number]) {
    change({ ...edit, sections: edit.sections.map((s, i) => (i === index ? update(s) : s)) });
  }

  async function findSuspects(): Promise<string[]> {
    const texts = [pruned.title, ...pruned.sections.flatMap((s) => [s.heading, ...s.paragraphs.map((p) => p.text)])];
    const found = new Set<string>();
    for (const text of batches(texts)) {
      const checked = await api.checkTextPii(text);
      const map = new OffsetMap(checked.text);
      for (const s of checked.spans.map((x) => map.rangeToUtf16(x))) found.add(checked.text.slice(s.start, s.end));
    }
    return [...found];
  }

  async function save(confirmed: boolean) {
    setBusy(true);
    setError("");
    try {
      await api.editDraft(draft.id, {
        ...pruned,
        expected_content_sha256: draft.verified_content_sha256 ?? "",
        pii_confirmed: confirmed,
      });
      onSaved();
    } catch (e) {
      if (e instanceof ApiError && e.code === "PII_CONFIRMATION_REQUIRED") {
        try {
          const found = await findSuspects();
          setSuspects(found);
          if (found.length === 0) setError(messageOf(e));
          return;
        } catch (inner) {
          e = inner;
        }
      }
      setError(messageOf(e));
      onError(e);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-5">
      <p className="text-sm text-mute">
        저장하면 인용을 처음부터 다시 검증합니다. 사람은 [케이스:임대인1] 같은 가명으로만 적어 주세요.
      </p>
      <input
        aria-label="초안 제목"
        value={edit.title}
        maxLength={200}
        onChange={(e) => change({ ...edit, title: e.target.value })}
        className={`${FIELD} text-lg font-bold`}
      />
      {edit.sections.map((section, i) => (
        <section key={i} className="space-y-3">
          <input
            aria-label={`${i + 1}번째 항목 제목`}
            value={section.heading}
            maxLength={200}
            onChange={(e) => changeSection(i, (s) => ({ ...s, heading: e.target.value }))}
            className={`${FIELD} font-bold`}
          />
          {section.paragraphs.map((p, j) => (
            <div key={j}>
              <textarea
                aria-label={`${i + 1}번째 항목 ${j + 1}번째 문단`}
                rows={4}
                value={p.text}
                maxLength={3_000}
                onChange={(e) =>
                  changeSection(i, (s) => ({
                    ...s,
                    paragraphs: s.paragraphs.map((x, k) => (k === j ? { ...x, text: e.target.value } : x)),
                  }))
                }
                className={`${FIELD} resize-y leading-relaxed`}
              />
              <div className="flex flex-wrap gap-1.5">
                {p.citation_ids.map((id) => (
                  <button
                    key={id}
                    type="button"
                    aria-label={`${citationLabel(id)} 인용 빼기`}
                    onClick={() =>
                      changeSection(i, (s) => ({
                        ...s,
                        paragraphs: s.paragraphs.map((x, k) =>
                          k === j ? { ...x, citation_ids: x.citation_ids.filter((c) => c !== id) } : x,
                        ),
                      }))
                    }
                    className="rounded border border-line bg-paper px-2 py-1 text-sm hover:border-stop hover:text-stop"
                  >
                    {citationLabel(id)} ×
                  </button>
                ))}
              </div>
            </div>
          ))}
          <Button
            variant="quiet"
            className="px-2"
            disabled={section.paragraphs.length >= 50}
            onClick={() =>
              changeSection(i, (s) => ({ ...s, paragraphs: [...s.paragraphs, { text: "", citation_ids: [] }] }))
            }
          >
            문단 추가
          </Button>
        </section>
      ))}
      <p className="text-sm text-mute">비운 문단은 저장할 때 빠집니다.</p>
      {error && <Notice tone="stop">{error}</Notice>}
      {suspects.length > 0 && (
        <Notice tone="warn">
          <p className="font-bold">개인정보로 보이는 표현이 있습니다: {suspects.join(", ")}</p>
          <p className="mt-1">실명이나 연락처라면 고쳐 주세요. 개인정보가 아니라면 그대로 저장할 수 있습니다.</p>
          <Button variant="plain" className="mt-2 text-ink" disabled={busy} onClick={() => save(true)}>
            개인정보가 아닙니다, 저장
          </Button>
        </Notice>
      )}
      <div className="flex gap-2">
        <Button disabled={busy || !pruned.title || pruned.sections.length === 0} onClick={() => save(false)}>
          {busy ? "저장하는 중" : "저장하고 재검증"}
        </Button>
        <Button variant="plain" disabled={busy} onClick={onCancel}>
          취소
        </Button>
      </div>
    </div>
  );
}
