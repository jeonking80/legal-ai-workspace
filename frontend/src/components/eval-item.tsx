import type { ReactNode } from "react";
import type { EvalItem } from "@/lib/api";

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <div className="mt-4">
      <h4 className="text-sm font-semibold text-mute">{title}</h4>
      <div className="mt-1 text-sm leading-relaxed whitespace-pre-wrap">{children}</div>
    </div>
  );
}

/** 문항과 정답 */
export function ExpectedView({ item }: { item: EvalItem }) {
  return (
    <>
      {item.question && <Block title="질문">{item.question}</Block>}
      {item.facts && <Block title="사실관계">{item.facts}</Block>}
      {item.documents?.map((d) => (
        <details key={d.title} className="mt-4 text-sm">
          <summary className="font-semibold text-act">첨부 문서: {d.title}</summary>
          <p className="mt-2 leading-relaxed whitespace-pre-wrap">{d.text}</p>
        </details>
      ))}
      {item.expected_abstain && <Block title="기대하는 답">답변을 보류해야 합니다.</Block>}
      {(item.reference_answer || item.reference) && (
        <Block title="정답">{item.reference_answer || item.reference}</Block>
      )}
      {!!item.required_facts?.length && (
        <Block title="꼭 들어갈 내용">{item.required_facts.map((g) => g.join(" 또는 ")).join("\n")}</Block>
      )}
      {!!item.issues?.length && <Block title="다뤄야 할 쟁점">{item.issues.map((i) => i.title).join("\n")}</Block>}
      {!!item.pitfalls?.length && <Block title="감점 사유">{item.pitfalls.join("\n")}</Block>}
    </>
  );
}
