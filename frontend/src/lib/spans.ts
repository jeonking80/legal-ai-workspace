import type { Range } from "./offsets.ts";

export const PII_KINDS = ["인물", "연락처", "주소", "계좌", "식별번호"] as const;
export type PiiKind = (typeof PII_KINDS)[number];
export interface PiiSpan extends Range {
  kind: PiiKind;
}

/** 새 구간과 겹치는 기존 구간은 새 구간으로 바꾼다. */
export function addSpan(spans: readonly PiiSpan[], added: PiiSpan): PiiSpan[] {
  return [...spans.filter((s) => s.end <= added.start || added.end <= s.start), added].sort(
    (a, b) => a.start - b.start,
  );
}

/**
 * 같은 표현을 글 전체에서 가린다. 이미 가린 범위는 절대 줄이지 않는다.
 * 기존 구간 안에 든 표현은 그대로 두고, 걸쳐 있으면 둘을 합친 구간으로 넓힌다.
 */
export function addEverywhere(text: string, spans: readonly PiiSpan[], surface: string, kind: PiiKind): PiiSpan[] {
  let result = [...spans];
  if (!surface) return result;
  for (let at = text.indexOf(surface); at >= 0; at = text.indexOf(surface, at + surface.length)) {
    const end = at + surface.length;
    if (result.some((s) => s.start <= at && end <= s.end)) continue;
    const touching = result.filter((s) => s.start < end && at < s.end);
    result = addSpan(result, {
      start: Math.min(at, ...touching.map((s) => s.start)),
      end: Math.max(end, ...touching.map((s) => s.end)),
      kind,
    });
  }
  return result;
}

/** 선택 구간 앞뒤의 공백을 뺀다. 남는 글자가 없으면 null */
export function trimRange(text: string, range: Range): Range | null {
  let { start, end } = range;
  while (start < end && /\s/.test(text[start] ?? "")) start++;
  while (end > start && /\s/.test(text[end - 1] ?? "")) end--;
  return start < end ? { start, end } : null;
}

export interface SpanGroup {
  surface: string;
  kind: PiiKind;
  spans: PiiSpan[];
}

export function groupSpans(text: string, spans: readonly PiiSpan[]): SpanGroup[] {
  const groups = new Map<string, SpanGroup>();
  for (const span of spans) {
    const surface = text.slice(span.start, span.end);
    const key = `${span.kind}\n${surface}`;
    const group = groups.get(key) ?? { surface, kind: span.kind, spans: [] };
    group.spans.push(span);
    groups.set(key, group);
  }
  return [...groups.values()];
}

export interface Piece<T> extends Range {
  text: string;
  mark: T | null;
}

/** 글을 표시 구간의 경계로 자른다. 구간은 겹치지 않아야 하며, 겹친 부분은 앞 구간에 속한다. */
export function cut<T extends Range>(text: string, marks: readonly T[], from = 0, to = text.length): Piece<T>[] {
  const pieces: Piece<T>[] = [];
  const push = (start: number, end: number, mark: T | null) => {
    if (start < end) pieces.push({ start, end, text: text.slice(start, end), mark });
  };
  let position = from;
  for (const mark of [...marks].sort((a, b) => a.start - b.start)) {
    const start = Math.max(mark.start, position);
    const end = Math.min(mark.end, to);
    if (start >= end) continue;
    push(position, start, null);
    push(start, end, mark);
    position = end;
  }
  push(position, to, null);
  return pieces;
}
