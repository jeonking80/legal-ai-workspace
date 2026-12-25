"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import { addEverywhere, addSpan, cut, PII_KINDS, trimRange, type PiiKind, type PiiSpan } from "@/lib/spans";

interface Pick {
  start: number;
  end: number;
  x: number;
  y: number;
}

/** 가릴 구간을 보여 주고, 글자를 끌어 선택하면 유형을 골라 추가한다. 위치는 모두 UTF-16 기준. */
export function MaskableText({
  text,
  spans,
  onChange,
  label,
  className = "",
}: {
  text: string;
  spans: PiiSpan[];
  onChange: (spans: PiiSpan[]) => void;
  label: string;
  className?: string;
}) {
  const root = useRef<HTMLDivElement>(null);
  const [pick, setPick] = useState<Pick | null>(null);
  const toolbar = useRef<HTMLDivElement>(null);
  const open = pick !== null;

  // 유형 선택 줄은 화면에 고정되므로 글이 움직이거나 다른 곳을 누르면 닫는다.
  useEffect(() => {
    if (!open) return;
    const close = () => setPick(null);
    const onPointer = (event: PointerEvent) => {
      if (!toolbar.current?.contains(event.target as Node)) close();
    };
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Escape") return;
      event.preventDefault(); // 바깥의 확인 창까지 닫히지 않게 한다
      close();
    };
    window.addEventListener("scroll", close, true);
    window.addEventListener("pointerdown", onPointer);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("scroll", close, true);
      window.removeEventListener("pointerdown", onPointer);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const pieces = useMemo(() => cut(text, spans), [text, spans]);

  function readSelection() {
    const selection = window.getSelection();
    const node = root.current;
    if (!node || !selection || selection.rangeCount === 0 || selection.isCollapsed) return setPick(null);
    const range = selection.getRangeAt(0);
    if (!node.contains(range.startContainer) || !node.contains(range.endContainer)) return setPick(null);
    // 화면의 글자가 원문과 똑같으므로 앞부분 길이가 곧 원문 위치이다.
    const before = document.createRange();
    before.selectNodeContents(node);
    before.setEnd(range.startContainer, range.startOffset);
    const start = before.toString().length;
    const trimmed = trimRange(text, { start, end: start + range.toString().length });
    if (!trimmed) return setPick(null);
    const box = range.getBoundingClientRect();
    setPick({
      ...trimmed,
      x: Math.min(Math.max(8, box.left), window.innerWidth - 340),
      y: Math.min(box.bottom + 6, window.innerHeight - 56),
    });
  }

  function choose(kind: PiiKind) {
    if (!pick) return;
    // 끌어서 고른 곳은 사용자가 범위를 다시 정한 것이므로 겹친 구간을 바꾼다.
    const picked = addSpan(spans, { start: pick.start, end: pick.end, kind });
    onChange(addEverywhere(text, picked, text.slice(pick.start, pick.end), kind));
    window.getSelection()?.removeAllRanges();
    setPick(null);
  }

  return (
    <>
      <div
        ref={root}
        role="group"
        aria-label={label}
        onMouseUp={readSelection}
        onTouchEnd={readSelection}
        className={`whitespace-pre-wrap ${className}`}
      >
        {pieces.map((piece) =>
          piece.mark ? (
            <mark
              key={piece.start}
              data-kind={piece.mark.kind}
              className="mask rounded-sm bg-ink px-0.5 text-white"
            >
              {piece.text}
            </mark>
          ) : (
            <span key={piece.start}>{piece.text}</span>
          ),
        )}
      </div>
      {pick && (
        <div
          ref={toolbar}
          role="toolbar"
          aria-label="가릴 유형"
          style={{ left: pick.x, top: pick.y }}
          className="fixed z-20 flex rounded-md bg-ink p-1 text-sm text-white shadow-xl"
        >
          {PII_KINDS.map((kind) => (
            <button
              key={kind}
              type="button"
              onClick={() => choose(kind)}
              className="rounded px-2.5 py-1.5 font-semibold hover:bg-white/20"
            >
              {kind}
            </button>
          ))}
        </div>
      )}
    </>
  );
}
