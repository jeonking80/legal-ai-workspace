"use client";

import { useRef, useState, type FormEvent } from "react";
import { PiiCheckModal, type PiiCheck } from "@/components/pii-check";
import { Button, Notice } from "@/components/ui";
import { useWorkTimer } from "@/components/use-work-timer";
import { api, ApiError, messageOf, type Citation, type DocumentSummary, type QaResult } from "@/lib/api";
import { unitLabel } from "@/lib/citation";
import { codePointLength, OffsetMap } from "@/lib/offsets";
import type { PiiSpan } from "@/lib/spans";

const MAX_QUESTION = 600;
const MAX_DOCUMENTS = 10;

const POLARITY = {
  affirmative: "그렇습니다",
  negative: "아닙니다",
  conditional: "조건에 따라 다릅니다",
  not_applicable: "",
};

const ABSTAIN: Record<string, string> = {
  LOW_RETRIEVAL_CONFIDENCE: "보관 중인 자료에서 관련된 근거를 찾지 못했습니다.",
  CITATION_VERIFICATION_FAILED: "답의 근거를 원문에서 확인하지 못했습니다.",
  LLM_RESPONSE_INCOMPLETE: "답변이 끝까지 만들어지지 않았습니다. 질문을 나누어 다시 물어봐 주세요.",
  LLM_RESPONSE_INVALID: "답변 형식이 올바르지 않아 보여 드리지 않습니다. 다시 물어봐 주세요.",
  MOCK_MODE: "모의 응답 모드입니다. 실제 답변을 만들지 않습니다.",
  MODEL_ABSTAINED: "자료만으로는 결론을 내기 어렵습니다.",
};

export function QaPanel({
  active,
  documents,
  onCite,
  onSpent,
  onError,
}: {
  active: boolean;
  documents: DocumentSummary[];
  onCite: (citation: Citation) => void;
  onSpent: () => void;
  onError: (error: unknown) => void;
}) {
  const [question, setQuestion] = useState("");
  const [excluded, setExcluded] = useState<Set<string>>(new Set());
  const [results, setResults] = useState<QaResult[]>([]);
  const [check, setCheck] = useState<PiiCheck | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [cited, setCited] = useState("");
  const session = useRef<string | undefined>(undefined);
  // 시간을 재는 과업. 질문을 쓰기 시작한 때부터 답을 확인했다고 알릴 때까지이고, 여러 번 물어도 하나다.
  const [task, setTask] = useState<string | null>(null);
  const [answered, setAnswered] = useState(false);
  const [finished, setFinished] = useState(false);
  const starting = useRef<Promise<void> | null>(null);
  const flush = useWorkTimer(task, task !== null, active);

  function startTask(): Promise<void> {
    setFinished(false);
    if (task) return Promise.resolve();
    starting.current ??= api
      .startWork()
      .then(({ task_id }) => setTask(task_id))
      .catch(() => undefined) // 시간을 못 재도 질문은 할 수 있다
      .finally(() => {
        starting.current = null;
      });
    return starting.current;
  }

  function finishTask(id: string, found: boolean) {
    void guarded(async () => {
      await flush();
      await api.finishWork(id, found);
      setTask(null);
      setAnswered(false);
      setFinished(true);
    });
  }

  const mine = documents.filter((d) => !d.is_public_corpus);
  const selected = mine.filter((d) => !excluded.has(d.id));
  const tooMany = selected.length > MAX_DOCUMENTS;
  const length = codePointLength(question.trim());

  async function guarded(work: () => Promise<void>) {
    setBusy(true);
    setError("");
    try {
      await work();
    } catch (e) {
      setError(messageOf(e));
      onError(e);
    } finally {
      setBusy(false);
    }
  }

  async function ask(text: string, spans?: PiiSpan[]) {
    await startTask();
    const result = await api.ask({
      question: text,
      document_ids: selected.map((d) => d.id),
      session_id: session.current,
      pii_spans: spans,
    });
    session.current = result.session_id;
    setResults((old) => [result, ...old]);
    setQuestion("");
    setAnswered(true);
    setCheck(null);
    onSpent();
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    void guarded(async () => {
      const found = await api.checkPii(question);
      if (found.spans.length === 0) return ask(found.question);
      const map = new OffsetMap(found.question);
      setCheck({ text: found.question, spans: found.spans.map((s) => map.rangeToUtf16(s)) });
    });
  }

  function confirmed({ text, spans }: PiiCheck) {
    const map = new OffsetMap(text);
    void guarded(async () => {
      try {
        await ask(text, spans.map((s) => map.rangeToCodePoint(s)));
      } catch (e) {
        // 가리지 않은 개인정보가 남았으면 창을 열어 둔 채 고치게 한다.
        if (!(e instanceof ApiError && e.code === "UNMASKED_PII")) setCheck(null);
        throw e;
      }
    });
  }

  function cite(key: string, citation: Citation) {
    setCited(key);
    onCite(citation);
  }

  return (
    <div className="p-5">
      <form onSubmit={submit}>
        <label htmlFor="question" className="text-lg font-bold">
          무엇을 확인할까요?
        </label>
        <textarea
          id="question"
          rows={3}
          value={question}
          onChange={(e) => {
            setQuestion(e.target.value);
            if (e.target.value.trim()) void startTask();
          }}
          placeholder="예: 보증금은 한 번에 얼마까지 올릴 수 있나요?"
          className="mt-2 w-full resize-y rounded-md border border-line bg-paper px-3 py-2.5 text-base leading-relaxed"
        />
        {mine.length > 0 && (
          <fieldset className="mt-1">
            <legend className="text-sm text-mute">공개 자료와 함께 찾아볼 내 문서</legend>
            <div className="flex flex-wrap gap-x-4">
              {mine.map((d) => (
                <label key={d.id} className="flex items-center gap-1.5 py-1 text-sm">
                  <input
                    type="checkbox"
                    checked={!excluded.has(d.id)}
                    onChange={() =>
                      setExcluded((old) => {
                        const next = new Set(old);
                        if (!next.delete(d.id)) next.add(d.id);
                        return next;
                      })
                    }
                  />
                  {d.title}
                </label>
              ))}
            </div>
            {tooMany && (
              <p role="alert" className="text-sm font-semibold text-stop">
                한 번에 {MAX_DOCUMENTS}개까지 찾아볼 수 있습니다. {selected.length - MAX_DOCUMENTS}개를 빼 주세요.
              </p>
            )}
          </fieldset>
        )}
        <div className="mt-2 flex items-center justify-between">
          <span className={`text-sm tabular-nums ${length > MAX_QUESTION ? "font-bold text-stop" : "text-mute"}`}>
            {length}/{MAX_QUESTION}자
          </span>
          <Button type="submit" disabled={busy || tooMany || length < 2 || length > MAX_QUESTION}>
            {busy ? "근거를 찾는 중" : "질문하기"}
          </Button>
        </div>
      </form>
      {error && !check && (
        <div className="mt-3">
          <Notice tone="stop">{error}</Notice>
        </div>
      )}
      <p className="sr-only" role="status">
        {busy ? "답을 만들고 있습니다" : results.length > 0 ? "답변이 도착했습니다" : ""}
      </p>

      {task && answered && (
        <section aria-label="확인 마치기" className="mt-5 rounded-md border border-line bg-paper px-4 py-3">
          <p className="text-sm">원문까지 확인했으면 알려 주세요. 질문을 쓰기 시작한 때부터 걸린 시간을 기록합니다.</p>
          <div className="mt-2 flex flex-wrap gap-2">
            <Button variant="plain" disabled={busy} onClick={() => finishTask(task, true)}>
              필요한 답을 확인했습니다
            </Button>
            <Button variant="quiet" disabled={busy} onClick={() => finishTask(task, false)}>
              답을 얻지 못했습니다
            </Button>
          </div>
        </section>
      )}
      {finished && (
        <p role="status" className="mt-5 text-sm text-mute">
          걸린 시간을 기록했습니다. 다음 질문부터 새로 잽니다.
        </p>
      )}

      {results.length === 0 ? (
        <p className="mt-8 text-sm leading-relaxed text-mute">
          답변의 문장마다 원문 인용이 붙습니다. 인용을 누르면 문서에서 그 구절을 바로 보여 드립니다. 근거가 없으면 답하지
          않습니다. 앞선 질문은 이어지지 않으니 필요한 사실을 함께 적어 주세요.
        </p>
      ) : (
        <ol className="mt-6 space-y-6">
          {results.map((r) => (
            <li key={r.message_id} className="border-t border-line pt-5">
              <Answer result={r} cited={cited} onCite={cite} />
            </li>
          ))}
        </ol>
      )}

      {check && (
        <PiiCheckModal
          noun="질문"
          action="질문하기"
          check={check}
          error={error}
          busy={busy}
          busyLabel="근거를 찾는 중"
          onChange={setCheck}
          onConfirm={confirmed}
          onClose={() => setCheck(null)}
        />
      )}
    </div>
  );
}

function Answer({
  result,
  cited,
  onCite,
}: {
  result: QaResult;
  cited: string;
  onCite: (key: string, citation: Citation) => void;
}) {
  const { answer } = result;
  const titles = new Map(result.sources.map((s) => [s.document_id, s.title]));
  const reason = answer.abstain_reason ?? "MODEL_ABSTAINED";
  return (
    <article>
      <h3 className="leading-snug font-bold">{result.question_masked}</h3>
      {answer.abstained ? (
        <div className="mt-3 rounded-md border border-line bg-desk px-4 py-3">
          <p className="font-bold">답변을 보류했습니다</p>
          <p className="mt-1 text-sm">{ABSTAIN[reason] ?? reason}</p>
        </div>
      ) : (
        <>
          {POLARITY[answer.conclusion_polarity] && (
            <p className="mt-3 text-xl font-extrabold">{POLARITY[answer.conclusion_polarity]}</p>
          )}
          <ul className="mt-2 space-y-4">
            {answer.claims.map((c, i) => (
              <li key={i}>
                <p className="leading-relaxed">{c.claim}</p>
                <div className="mt-1.5 flex flex-wrap gap-1.5">
                  {c.citations.map((citation, j) => {
                    const key = `${result.message_id}-${i}-${j}`;
                    return (
                      <button
                        key={key}
                        type="button"
                        title={citation.quoted_text}
                        aria-pressed={cited === key}
                        onClick={() => onCite(key, citation)}
                        className="rounded border border-act/30 bg-act-soft px-2 py-1 text-left text-sm font-semibold text-act hover:border-act aria-pressed:bg-act aria-pressed:text-white"
                      >
                        {titles.get(citation.document_id)} {unitLabel(citation.canonical_citation_id)}
                      </button>
                    );
                  })}
                </div>
              </li>
            ))}
          </ul>
        </>
      )}
      {(answer.unverified_claims.length > 0 || answer.rejected_citations.length > 0) && (
        <section aria-label="근거 미확인" className="mt-4 rounded-md border border-[#f0b48a] bg-warn-soft px-4 py-3 text-warn">
          <h4 className="font-bold">근거를 확인하지 못한 내용</h4>
          <p className="mt-0.5 text-sm">
            {answer.rejected_citations.length > 0 && `원문과 맞지 않는 인용 ${answer.rejected_citations.length}건을 뺐습니다. `}
            답변으로 쓰지 마세요.
          </p>
          {answer.unverified_claims.length > 0 && (
            <ul className="mt-2 list-disc space-y-1 pl-5 text-sm">
              {answer.unverified_claims.map((c, i) => (
                <li key={i}>{c}</li>
              ))}
            </ul>
          )}
        </section>
      )}
    </article>
  );
}
