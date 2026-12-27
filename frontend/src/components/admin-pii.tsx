"use client";

import { useState } from "react";
import { useNotedSave } from "@/components/eval-note";
import { TABLE } from "@/components/eval-runs";
import { Button, Notice } from "@/components/ui";
import { useLoaded } from "@/components/use-loaded";
import { api, messageOf, type PiiRuleVersion } from "@/lib/api";
import { splitLines, splitWords } from "@/lib/admin";
import { when } from "@/lib/evals";

const AREA = "mt-1 w-full rounded-md border border-line bg-paper px-3 py-2 text-sm leading-relaxed font-normal";

export function PiiRules({ onError }: { onError: (e: unknown) => void }) {
  const { data, error, reload } = useLoaded(api.piiRules, onError);
  const [busy, setBusy] = useState("");
  const [result, setResult] = useState<{ tone: "info" | "stop"; text: string } | null>(null);
  const active = data?.versions.find((v) => v.is_active);

  async function applied(scores: { recall: number; precision: number }) {
    const percent = (n: number) => `${(n * 100).toFixed(1)}%`;
    setResult({
      tone: "info",
      text: `새 규칙을 쓰고 있습니다. 재현율 ${percent(scores.recall)}, 정밀도 ${percent(scores.precision)}`,
    });
    await reload();
  }

  async function revert(version: PiiRuleVersion) {
    setBusy(version.id);
    setResult(null);
    try {
      await applied(await api.activatePiiRules(version.id));
    } catch (e) {
      setResult({ tone: "stop", text: messageOf(e) });
      onError(e);
    } finally {
      setBusy("");
    }
  }

  return (
    <section aria-label="개인정보 규칙">
      <p className="mb-3 text-sm text-mute">
        개인정보로 잘못 잡히는 말을 빼는 규칙입니다. 번호·생년월일 찾기와 이름·주소 모델은 여기서 바꿀 수 없습니다. 저장할 때
        평가 문항으로 확인하고, 기준을 통과하면 바로 씁니다.
      </p>
      {error && <Notice tone="stop">{error}</Notice>}
      {!data && !error && <p className="text-mute">불러오는 중입니다.</p>}
      {result && <Notice tone={result.tone}>{result.text}</Notice>}
      {data && active && (
        <RuleForm key={active.id} active={active} limits={data.limits} onError={onError} onSaved={applied} />
      )}
      {data && (
        <div className="mt-6 overflow-x-auto rounded-lg border border-line bg-paper">
          <table className={TABLE} aria-label="규칙 버전">
            <thead>
              <tr>
                <th>버전</th>
                <th>메모</th>
                <th>만든 때</th>
                <th>상태</th>
              </tr>
            </thead>
            <tbody>
              {data.versions.map((v) => (
                <tr key={v.id}>
                  <td className="font-semibold">{v.version_tag}</td>
                  <td>{v.note}</td>
                  <td>
                    {when(v.created_at)}
                    {v.author && ` · ${v.author}`}
                  </td>
                  <td>
                    {v.is_active ? (
                      "쓰는 중"
                    ) : (
                      <Button variant="quiet" disabled={!!busy} onClick={() => void revert(v)}>
                        {busy === v.id ? "확인하는 중" : `${v.version_tag}로 되돌리기`}
                      </Button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function RuleForm({
  active,
  limits,
  onError,
  onSaved,
}: {
  active: PiiRuleVersion;
  limits: { patterns: number; pattern_chars: number };
  onError: (e: unknown) => void;
  onSaved: (scores: { recall: number; precision: number }) => Promise<void>;
}) {
  const [patterns, setPatterns] = useState(active.allow_patterns.join("\n"));
  const [words, setWords] = useState(active.not_person.join(", "));
  const noted = useNotedSave(onError);
  const next = { allow_patterns: splitLines(patterns), not_person: splitWords(words) };
  const changed =
    next.allow_patterns.join("\n") !== active.allow_patterns.join("\n") ||
    next.not_person.join("\n") !== active.not_person.join("\n");
  return (
    <form
      aria-label="규칙 고치기"
      className="mt-4 space-y-4 rounded-lg border border-line bg-paper p-5"
      onSubmit={(e) => {
        e.preventDefault();
        let scores = { recall: 0, precision: 0 };
        void noted
          .save(async (extra) => {
            scores = await api.savePiiRules({ base_id: active.id, ...next, ...extra });
          })
          .then((saved) => (saved ? onSaved(scores) : undefined));
      }}
    >
      <label className="block text-sm font-semibold">
        이름이 아닌 말(쉼표나 줄바꿈으로 나눔)
        <textarea rows={6} className={AREA} value={words} onChange={(e) => setWords(e.target.value)} />
        <span className="mt-1 block font-normal text-mute">
          모든 문서에서 이 말은 가리지 않습니다. 실제 사람 이름은 넣지 마세요.
        </span>
      </label>
      <label className="block text-sm font-semibold">
        개인정보가 아닌 표현(한 줄에 정규식 하나)
        <textarea
          rows={7}
          spellCheck={false}
          className={`${AREA} font-mono`}
          value={patterns}
          onChange={(e) => setPatterns(e.target.value)}
        />
        <span className="mt-1 block font-normal text-mute">
          {limits.patterns}개, 하나에 {limits.pattern_chars}자까지입니다. 앞뒤 살피기와 되부르기 문법은 쓸 수 없습니다.
        </span>
      </label>
      {changed && (
        <>
          {noted.field("무엇을 왜 바꿨나요")}
          <Button type="submit" disabled={noted.busy || !noted.note.trim()}>
            {noted.busy ? "평가 문항으로 확인하는 중" : "확인하고 적용"}
          </Button>
        </>
      )}
    </form>
  );
}
