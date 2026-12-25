"use client";

import { useState, type FormEvent } from "react";
import { Button } from "@/components/ui";
import { addEverywhere, groupSpans, PII_KINDS, type PiiKind, type PiiSpan } from "@/lib/spans";

/** 가릴 표현 목록. 마우스로 선택하지 않아도 직접 적어서 추가할 수 있다. */
export function MaskList({
  text,
  spans,
  onChange,
}: {
  text: string;
  spans: PiiSpan[];
  onChange: (spans: PiiSpan[]) => void;
}) {
  const [problem, setProblem] = useState("");
  const groups = groupSpans(text, spans);

  function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = new FormData(form);
    const surface = String(data.get("surface")).trim();
    if (!surface || !text.includes(surface)) return setProblem("글에서 그 표현을 찾지 못했습니다.");
    const next = addEverywhere(text, spans, surface, data.get("kind") as PiiKind);
    if (next.length === spans.length && next.every((s, i) => s === spans[i])) {
      return setProblem("이미 모두 가려져 있습니다.");
    }
    setProblem("");
    onChange(next);
    form.reset();
  }

  return (
    <div>
      {groups.length === 0 ? (
        <p className="py-2 text-sm text-mute">가릴 부분이 없습니다.</p>
      ) : (
        <ul className="divide-y divide-line">
          {groups.map((g) => (
            <li key={`${g.kind}${g.surface}`} className="flex items-center gap-3 py-1.5 text-sm">
              <span className="w-16 shrink-0 text-mute">{g.kind}</span>
              <span className="min-w-0 flex-1 font-semibold">{g.surface}</span>
              <span className="text-mute tabular-nums">{g.spans.length}곳</span>
              <Button
                variant="quiet"
                className="px-2 py-1"
                aria-label={`${g.surface} 가리지 않기`}
                onClick={() => onChange(spans.filter((s) => !g.spans.includes(s)))}
              >
                가리지 않기
              </Button>
            </li>
          ))}
        </ul>
      )}
      <form onSubmit={add} className="mt-2 flex flex-wrap gap-2">
        <input
          name="surface"
          aria-label="직접 가릴 표현"
          placeholder="빠진 표현 직접 입력"
          onChange={() => setProblem("")}
          className="min-w-0 flex-1 rounded-md border border-line bg-paper px-2.5 py-1.5 text-sm"
        />
        <select name="kind" aria-label="유형" className="rounded-md border border-line bg-paper px-2 text-sm">
          {PII_KINDS.map((k) => (
            <option key={k}>{k}</option>
          ))}
        </select>
        <Button type="submit" variant="plain" className="py-1.5">
          추가
        </Button>
      </form>
      {problem && (
        <p role="alert" className="mt-1 text-sm text-stop">
          {problem}
        </p>
      )}
    </div>
  );
}
