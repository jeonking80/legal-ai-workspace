"use client";

import { useCallback, useEffect, useState } from "react";
import { ExpectedView } from "@/components/eval-item";
import { useNotedSave } from "@/components/eval-note";
import { VerdictBadge } from "@/components/eval-runs";
import { Button, Notice } from "@/components/ui";
import { api, messageOf, type DraftContent, type EvalResultDetail, type QaResult, type Scores } from "@/lib/api";
import { unitLabel } from "@/lib/citation";
import { BADGES } from "@/lib/draft";
import { AXES, finalVerdict, TAGS } from "@/lib/evals";

export function EvalResultView({
  runId,
  itemId,
  repeat,
  canJudge,
  onChanged,
  onError,
  onBack,
}: {
  runId: string;
  itemId: string;
  repeat: number;
  canJudge: boolean;
  onChanged: () => Promise<void>;
  onError: (e: unknown) => void;
  onBack: () => void;
}) {
  const [result, setResult] = useState<EvalResultDetail | null>(null);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(0);
  const fail = useCallback(
    (e: unknown) => {
      setError(messageOf(e));
      onError(e);
    },
    [onError],
  );
  useEffect(() => {
    api.evalResult(runId, itemId, repeat).then(setResult, fail);
  }, [runId, itemId, repeat, fail]);

  return (
    <section aria-label="문항 결과">
      <Button variant="quiet" className="-ml-4" onClick={onBack}>
        문항 목록으로
      </Button>
      {error && <Notice tone="stop">{error}</Notice>}
      {result && (
        <>
          <h2 className="mt-1 flex flex-wrap items-center gap-2 text-xl font-bold">
            {result.item_id} <VerdictBadge verdict={finalVerdict(result)} />
          </h2>
          <p className="mt-1 text-sm text-mute">
            {result.title}
            {result.human_verdict && " (사람이 판정함)"}
          </p>
          <div className="mt-4 grid gap-5 lg:grid-cols-2">
            <section aria-label="문항과 정답" className="rounded-lg border border-line bg-paper p-5">
              <h3 className="font-bold">문항과 정답</h3>
              <ExpectedView item={result.expected} />
            </section>
            <section aria-label="AI 결과" className="rounded-lg border border-line bg-paper p-5">
              <h3 className="font-bold">AI 결과</h3>
              {result.answer && <AnswerView answer={result.answer} />}
              {result.draft && <DraftView draft={result.draft} />}
              {!result.answer && !result.draft && (
                <p className="mt-3 text-sm text-mute">결과가 만들어지지 않았습니다.</p>
              )}
            </section>
          </div>
          {saved > 0 && (
            <div className="mt-5">
              <Notice>판정을 저장했습니다.</Notice>
            </div>
          )}
          {canJudge && (
            <JudgeForm
              key={saved}
              runId={runId}
              result={result}
              onError={onError}
              onSaved={async () => {
                try {
                  setResult(await api.evalResult(runId, itemId, repeat));
                  await onChanged();
                  setSaved((n) => n + 1);
                } catch (e) {
                  fail(e);
                }
              }}
            />
          )}
        </>
      )}
    </section>
  );
}

function AnswerView({ answer }: { answer: QaResult["answer"] }) {
  if (answer.abstained)
    return <p className="mt-3 text-sm leading-relaxed">답변을 보류했습니다. {answer.abstain_reason}</p>;
  return (
    <>
      <ul className="mt-3 space-y-3 text-sm leading-relaxed">
        {answer.claims.map((c, i) => (
          <li key={i}>
            {c.claim}
            {c.citations.map((q, j) => (
              <blockquote key={j} className="mt-1 border-l-2 border-line pl-3 text-mute">
                {unitLabel(q.canonical_citation_id)}: {q.quoted_text}
              </blockquote>
            ))}
          </li>
        ))}
      </ul>
      {answer.unverified_claims.length > 0 && (
        <div className="mt-4">
          <Notice tone="warn">
            <p className="font-semibold">근거 미확인</p>
            {answer.unverified_claims.map((c, i) => (
              <p key={i}>{c}</p>
            ))}
          </Notice>
        </div>
      )}
    </>
  );
}

function DraftView({ draft }: { draft: DraftContent }) {
  return (
    <div className="mt-3 text-sm leading-relaxed">
      <p className="font-bold">{draft.title}</p>
      {draft.sections.map((s, i) => (
        <section key={i} className="mt-4">
          <h4 className="font-semibold">{s.heading}</h4>
          {s.paragraphs.map((p, j) => (
            <div key={j} className="mt-2">
              <p>
                {p.text} <span className="text-[13px] text-mute">[{BADGES[p.status].label}]</span>
              </p>
              {p.citations.map((c) => (
                <blockquote key={c.id} className="mt-1 border-l-2 border-line pl-3 text-mute">
                  {unitLabel(c.canonical_citation_id)}: {c.quote}
                </blockquote>
              ))}
            </div>
          ))}
        </section>
      ))}
      {draft.missing_facts.length > 0 && (
        <p className="mt-4 text-mute">더 확인할 사실: {draft.missing_facts.join(", ")}</p>
      )}
    </div>
  );
}

function JudgeForm({
  runId,
  result,
  onSaved,
  onError,
}: {
  runId: string;
  result: EvalResultDetail;
  onSaved: () => Promise<void>;
  onError: (e: unknown) => void;
}) {
  const [scores, setScores] = useState<Scores>(result.scores ?? {});
  const [verdict, setVerdict] = useState(result.human_verdict);
  const [tags, setTags] = useState(result.human_tags);
  const { busy, save, field } = useNotedSave(onError);
  const asDraft = result.draft !== null;
  const complete = AXES.every(([axis]) => scores[axis] !== undefined);
  const tagsChanged = tags.length !== result.human_tags.length || tags.some((t) => !result.human_tags.includes(t));
  // 점수를 일부만 고른 채로는 저장하지 않는다. 분류만 바꾸는 것은 된다.
  const partial = asDraft && !complete && Object.keys(scores).length > 0;
  const ready = !partial && ((asDraft ? complete : verdict !== null) || tagsChanged);

  return (
    <form
      aria-label="사람 판정"
      className="mt-5 space-y-4 rounded-lg border border-line bg-paper p-5"
      onSubmit={async (event) => {
        event.preventDefault();
        const done = await save((extra) =>
          api.judge(runId, result.item_id, {
            repeat: result.repeat,
            ...(asDraft ? complete && { scores } : verdict && { verdict }),
            tags,
            ...extra,
          }),
        );
        if (done) await onSaved();
      }}
    >
      <h3 className="font-bold">사람 판정</h3>
      {asDraft ? (
        <>
          <p className="text-sm text-mute">당사자와 인용이 2점이고 나머지에 0점이 없으면 통과입니다.</p>
          <div className="flex flex-wrap gap-x-8 gap-y-3">
            {AXES.map(([axis, label]) => (
              <Choice
                key={axis}
                name={axis}
                legend={label}
                options={[0, 1, 2].map((n) => [n, `${n}점`])}
                value={scores[axis]}
                onChange={(n) => setScores({ ...scores, [axis]: n })}
              />
            ))}
          </div>
        </>
      ) : (
        result.answer && (
          <Choice
            name="verdict"
            legend="판정"
            options={[
              ["pass", "통과"],
              ["fail", "실패"],
            ]}
            value={verdict}
            onChange={setVerdict}
          />
        )
      )}
      <fieldset>
        <legend className="text-sm font-semibold">오류 분류</legend>
        <div className="mt-1 flex flex-wrap gap-x-5 gap-y-1 text-sm">
          {Object.entries(TAGS).map(([tag, label]) => (
            <label key={tag} className="flex items-center gap-1.5">
              <input
                type="checkbox"
                checked={tags.includes(tag)}
                onChange={(e) => setTags(e.target.checked ? [...tags, tag] : tags.filter((t) => t !== tag))}
              />
              {label}
            </label>
          ))}
        </div>
      </fieldset>
      {field("판정 이유(선택)")}
      <Button type="submit" disabled={busy || !ready}>
        {busy ? "저장하는 중" : "판정 저장"}
      </Button>
    </form>
  );
}

function Choice<T extends string | number>({
  name,
  legend,
  options,
  value,
  onChange,
}: {
  name: string;
  legend: string;
  options: (readonly [T, string])[];
  value: T | null | undefined;
  onChange: (value: T) => void;
}) {
  return (
    <fieldset>
      <legend className="text-sm font-semibold">{legend}</legend>
      <div className="mt-1 flex gap-4 text-sm">
        {options.map(([option, label]) => (
          <label key={option} className="flex items-center gap-1.5">
            <input type="radio" name={name} checked={value === option} onChange={() => onChange(option)} />
            {label}
          </label>
        ))}
      </div>
    </fieldset>
  );
}
