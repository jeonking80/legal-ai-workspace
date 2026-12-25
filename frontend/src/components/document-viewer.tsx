"use client";

import { memo, useEffect, useMemo, useRef, type ReactNode } from "react";
import type { DocumentDetail } from "@/lib/api";
import { articleTitle, buildToc } from "@/lib/citation";
import { OffsetMap, type Range } from "@/lib/offsets";
import { cut } from "@/lib/spans";

export interface Highlight extends Range {
  documentId: string;
}

const DECORATION =
  /(^\s*제\d+조(?:의\d+)?\([^)\n]*\))|(\[(?:인물|연락처|주소|계좌|식별번호)(?:[A-Z]+|\d+)\])|(<[^<>\n]*\d{4}\.[^<>\n]*>|\[[^[\]\n]*\d{4}\. ?\d+\. ?\d+\.\])/g;

/** 조문 제목은 굵게, 가명은 표시로, 개정 이력은 흐리게. 글자 자체는 바꾸지 않는다. */
function decorate(text: string, atStart: boolean): ReactNode[] {
  const out: ReactNode[] = [];
  let position = 0;
  for (const m of text.matchAll(DECORATION)) {
    if (m[1] && !atStart) continue;
    out.push(text.slice(position, m.index));
    const style = m[1] ? "font-bold" : m[2] ? "rounded bg-desk px-0.5 font-semibold" : "text-[0.8em] text-mute";
    out.push(
      <span key={m.index} className={style}>
        {m[0]}
      </span>,
    );
    position = m.index + m[0].length;
  }
  out.push(text.slice(position));
  return out;
}

const Section = memo(function Section({
  text,
  from,
  to,
  mark,
}: {
  text: string;
  from: number;
  to: number;
  mark: Range | null;
}) {
  const target = useRef<HTMLElement>(null);
  useEffect(() => {
    if (mark) target.current?.scrollIntoView({ block: "center" });
  }, [mark]);
  return cut(text, mark ? [mark] : [], from, to).map((piece) =>
    piece.mark ? (
      <mark key={piece.start} ref={target} data-testid="citation-highlight" className="bg-marker text-ink">
        {piece.text}
      </mark>
    ) : (
      <span key={piece.start}>{decorate(piece.text, piece.start === from)}</span>
    ),
  );
});

export function DocumentViewer({
  doc,
  highlight,
  onHighlight,
}: {
  doc: DocumentDetail;
  highlight: Highlight | null;
  onHighlight: (highlight: Highlight) => void;
}) {
  const scroller = useRef<HTMLDivElement>(null);
  const { sections, toc, map } = useMemo(() => {
    const map = new OffsetMap(doc.text);
    const units = doc.citation_units.map((u) => {
      const { start, end } = map.rangeToUtf16({ start: u.char_start, end: u.char_end });
      return { ...u, char_start: start, char_end: end };
    });
    const toc = buildToc(units);
    const sections: (Range & { id: string })[] = [];
    let position = 0;
    for (const { unit } of toc) {
      if (position < unit.char_start) sections.push({ id: `s-${position}`, start: position, end: unit.char_start });
      sections.push({ id: `u-${unit.id}`, start: unit.char_start, end: unit.char_end });
      position = unit.char_end;
    }
    if (position < doc.text.length) sections.push({ id: `s-${position}`, start: position, end: doc.text.length });
    return { sections, toc, map };
  }, [doc]);

  const mark = useMemo(
    () => (highlight?.documentId === doc.id ? map.rangeToUtf16(highlight) : null),
    [highlight, doc.id, map],
  );

  useEffect(() => {
    if (highlight?.documentId !== doc.id) scroller.current?.scrollTo(0, 0);
    // 문서를 바꿀 때만 맨 위로 간다.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [doc.id]);

  function jump(id: string) {
    document.getElementById(id)?.scrollIntoView({ block: "start" });
  }

  const label = (article: string | null, start: number, end: number) => {
    const title = articleTitle(doc.text.slice(start, end));
    return `${article ?? "본문"}${title ? ` ${title}` : ""}`;
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <header className="border-b border-line px-5 py-3">
        <h2 className="text-lg leading-snug font-bold">{doc.title}</h2>
        <p className="mt-0.5 text-sm text-mute">
          {doc.is_public_corpus
            ? `공개 자료, ${doc.version}${doc.effective_date ? `, ${doc.effective_date} 기준` : ""}`
            : "내가 올린 문서. 개인정보를 가린 글만 보관합니다."}
        </p>
        {toc.length > 0 && (
          <select
            aria-label="목차에서 이동"
            defaultValue=""
            onChange={(e) => jump(e.target.value)}
            className="mt-2 w-full rounded-md border border-line bg-paper px-2 py-2 text-sm 2xl:hidden"
          >
            <option value="" disabled>
              조문·특약으로 이동
            </option>
            {toc.map(({ unit }) => (
              <option key={unit.id} value={`u-${unit.id}`}>
                {label(unit.article_no, unit.char_start, unit.char_end)}
              </option>
            ))}
          </select>
        )}
      </header>
      <div className="flex min-h-0 flex-1">
        {toc.length > 0 && (
          <nav aria-label="목차" className="hidden w-52 shrink-0 overflow-y-auto border-r border-line py-3 2xl:block">
            <ul>
              {toc.map(({ unit, children }) => (
                <li key={unit.id}>
                  <button
                    type="button"
                    onClick={() => jump(`u-${unit.id}`)}
                    className="w-full px-4 py-1 text-left text-sm hover:bg-act-soft"
                  >
                    {label(unit.article_no, unit.char_start, unit.char_end)}
                  </button>
                  {children.length > 1 && (
                    <p className="flex flex-wrap gap-x-2 px-4 pb-1 text-[13px] text-mute">
                      {children.map((c) => (
                        <button
                          key={c.id}
                          type="button"
                          onClick={() =>
                            onHighlight({
                              documentId: doc.id,
                              ...map.rangeToCodePoint({ start: c.char_start, end: c.char_end }),
                            })
                          }
                          className="hover:text-act hover:underline"
                        >
                          {c.paragraph_no}
                        </button>
                      ))}
                    </p>
                  )}
                </li>
              ))}
            </ul>
          </nav>
        )}
        <div ref={scroller} tabIndex={0} aria-label="문서 본문" role="region" className="min-w-0 flex-1 overflow-y-auto px-6 py-5">
          <article className="mx-auto max-w-[68ch] text-base leading-[1.85]">
            {sections.map((s) => (
              <div key={s.id} id={s.id} className="mb-3 scroll-mt-4 whitespace-pre-wrap">
                <Section
                  text={doc.text}
                  from={s.start}
                  to={s.end}
                  mark={mark && mark.start < s.end && s.start < mark.end ? mark : null}
                />
              </div>
            ))}
          </article>
          {doc.pseudonym_hints.length > 0 && (
            <section className="mx-auto mt-8 max-w-[68ch] border-t border-line pt-4">
              <h3 className="font-bold">가명이 처음 나온 곳</h3>
              <dl className="mt-2 space-y-1 text-sm">
                {doc.pseudonym_hints.map((h) => (
                  <div key={h.token} className="flex gap-3">
                    <dt className="w-24 shrink-0 font-semibold">{h.token}</dt>
                    <dd className="text-mute">{h.hint}</dd>
                  </div>
                ))}
              </dl>
            </section>
          )}
        </div>
      </div>
    </div>
  );
}
