"use client";

import { useCallback, useEffect, useState } from "react";
import { ExpectedView } from "@/components/eval-item";
import { useNotedSave } from "@/components/eval-note";
import { Button, Notice } from "@/components/ui";
import { api, messageOf, type EvalDatasetDetail, type EvalDatasetItem, type EvalDatasetSummary } from "@/lib/api";
import { DATASETS } from "@/lib/evals";

export function DatasetReview({ canReview, onError }: { canReview: boolean; onError: (e: unknown) => void }) {
  const [summaries, setSummaries] = useState<EvalDatasetSummary[] | null>(null);
  const [dataset, setDataset] = useState<EvalDatasetDetail | null>(null);
  const [at, setAt] = useState(0);
  const [error, setError] = useState("");

  const fail = useCallback(
    (e: unknown) => {
      setError(messageOf(e));
      onError(e);
    },
    [onError],
  );
  useEffect(() => {
    api.evalDatasets().then(setSummaries, fail);
  }, [fail]);

  async function open(name: string) {
    setError("");
    try {
      const next = await api.evalDataset(name);
      setDataset(next);
      // 아직 검수하지 않은 첫 문항부터 잇는다.
      setAt(Math.max(0, next.items.findIndex((i) => !i.review)));
    } catch (e) {
      fail(e);
    }
  }

  async function saved(name: string) {
    try {
      const next = await api.evalDataset(name);
      setDataset(next);
      setAt((n) => Math.min(n + 1, next.items.length - 1));
    } catch (e) {
      fail(e);
    }
  }

  if (!dataset)
    return (
      <section aria-label="평가셋 목록">
        {error && <Notice tone="stop">{error}</Notice>}
        <p className="text-sm text-mute">
          평가에 쓰는 정답이 맞는지 원문과 견주어 확인합니다. 문항은 여기서 고치지 않고, 틀린 문항은 메모를 보고 운영자가 고칩니다.
        </p>
        <ul className="mt-4 divide-y divide-line rounded-lg border border-line bg-paper">
          {summaries?.map((s) => (
            <li key={s.name} className="flex flex-wrap items-center justify-between gap-3 px-5 py-4">
              <div>
                <p className="font-semibold">{DATASETS[s.name] ?? s.name}</p>
                <p className="mt-0.5 text-sm text-mute">
                  {s.total}문항 중 맞음 {s.correct}, 틀림 {s.wrong}, 남음 {s.total - s.correct - s.wrong}
                </p>
              </div>
              <Button variant="plain" onClick={() => void open(s.name)}>
                {DATASETS[s.name] ?? s.name} {canReview ? "검수" : "보기"}
              </Button>
            </li>
          ))}
        </ul>
      </section>
    );

  const item = dataset.items[at];
  const done = dataset.items.filter((i) => i.review).length;
  return (
    <section aria-label="정답지 검수">
      <Button
        variant="quiet"
        className="-ml-4"
        onClick={() => {
          setDataset(null);
          api.evalDatasets().then(setSummaries, fail);
        }}
      >
        평가셋 목록으로
      </Button>
      {error && <Notice tone="stop">{error}</Notice>}
      <div className="mt-1 flex flex-wrap items-center justify-between gap-3">
        <h2 className="text-xl font-bold">{DATASETS[dataset.name] ?? dataset.name}</h2>
        <p className="text-sm text-mute">
          {dataset.items.length}문항 중 {done}문항 검수함
        </p>
      </div>
      <ol className="mt-3 flex flex-wrap gap-1.5">
        {dataset.items.map((i, n) => (
          <li key={i.expected.id}>
            <button
              type="button"
              aria-current={n === at ? "step" : undefined}
              onClick={() => setAt(n)}
              className={`rounded border px-2 py-1 text-[13px] aria-[current]:outline-2 aria-[current]:outline-act ${
                !i.review
                  ? "border-line bg-paper"
                  : i.review.correct
                    ? "border-act-soft bg-act-soft text-act"
                    : "border-stop bg-stop text-white"
              }`}
            >
              {i.expected.id}
              <span className="sr-only">{!i.review ? " 검수 전" : i.review.correct ? " 맞음" : " 틀림"}</span>
            </button>
          </li>
        ))}
      </ol>
      {item && (
        <ItemReview
          key={`${item.sha256}${item.review?.created_at ?? ""}`}
          name={dataset.name}
          item={item}
          canReview={canReview}
          onSaved={() => saved(dataset.name)}
          onError={onError}
        />
      )}
    </section>
  );
}

function ItemReview({
  name,
  item,
  canReview,
  onSaved,
  onError,
}: {
  name: string;
  item: EvalDatasetItem;
  canReview: boolean;
  onSaved: () => Promise<void>;
  onError: (e: unknown) => void;
}) {
  const { note, busy, save, field } = useNotedSave(onError);

  async function send(correct: boolean) {
    const done = await save((extra) =>
      api.reviewItem(name, item.expected.id, { sha256: item.sha256, correct, ...extra }),
    );
    if (done) await onSaved();
  }

  return (
    <>
      <div className="mt-4 grid gap-5 lg:grid-cols-2">
        <section aria-label="문항과 정답" className="rounded-lg border border-line bg-paper p-5">
          <h3 className="font-bold">{item.expected.id} 문항과 정답</h3>
          <ExpectedView item={item.expected} />
        </section>
        <section aria-label="근거 원문" className="rounded-lg border border-line bg-paper p-5">
          <h3 className="font-bold">근거 원문</h3>
          {item.evidence.length === 0 && (
            <p className="mt-3 text-sm text-mute">
              보류해야 하는 문항이라 근거가 없습니다. 자료에 정말 답이 없는지만 확인하세요.
            </p>
          )}
          {item.evidence.map((e) => (
            <div key={e.id} className="mt-4 text-sm">
              <h4 className="font-semibold text-mute">{e.id}</h4>
              <p className="mt-1 leading-relaxed whitespace-pre-wrap">
                {e.text ?? "원문을 찾지 못했습니다. 운영자가 자료를 등록했는지 확인해 주세요."}
              </p>
            </div>
          ))}
        </section>
      </div>
      <section aria-label="검수" className="mt-5 space-y-4 rounded-lg border border-line bg-paper p-5">
        {item.review ? (
          <p className="text-sm">
            <span className="font-semibold">{item.review.correct ? "맞음" : "틀림"}</span>으로 {item.review.reviewer}{" "}
            님이 검수했습니다. {item.review.note}
          </p>
        ) : (
          <p className="text-sm text-mute">아직 검수하지 않았습니다.</p>
        )}
        {canReview && (
          <>
            {field("메모(틀림이면 꼭 적어 주세요)")}
            <div className="flex gap-2">
              <Button disabled={busy} onClick={() => void send(true)}>
                정답이 맞음
              </Button>
              <Button variant="plain" disabled={busy || !note.trim()} onClick={() => void send(false)}>
                정답이 틀림
              </Button>
            </div>
          </>
        )}
      </section>
    </>
  );
}
