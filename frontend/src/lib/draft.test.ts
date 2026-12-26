import assert from "node:assert/strict";
import { test } from "node:test";
import type { DraftContent, DraftDetail } from "./api.ts";
import {
  aliasName,
  aliasOptions,
  batches,
  canOpenDocuments,
  pendingStep,
  permissions,
  pruneEdit,
  stepper,
  toEdit,
  unbound,
  unresolved,
} from "./draft.ts";

const draft = (values: Partial<DraftDetail>) =>
  ({ author_id: "kim", reviewer_id: null, resume_step: null, status: "FACT_STRUCTURING", ...values }) as DraftDetail;
const states = (values: Partial<DraftDetail>) =>
  stepper(draft(values))
    .map((s) => s.state[0])
    .join("");

test("스텝퍼는 멈춘 단계와 반려를 따로 보여 준다", () => {
  assert.equal(states({ status: "FACT_STRUCTURING" }), "dcttttt");
  assert.equal(states({ status: "INDEPENDENT_VERIFICATION" }), "dddddct");
  assert.equal(states({ status: "PAUSED_BUDGET", resume_step: "ISSUE_CHECKLIST" }), "dddsttt");
  assert.equal(states({ status: "PENDING_REVIEWER_APPROVAL" }), "ddddddc");
  assert.equal(states({ status: "REJECTED" }), "dddddds");
  assert.equal(states({ status: "APPROVED" }), "ddddddd");
  assert.equal(pendingStep(draft({ status: "FAILED", resume_step: "RETRIEVAL" })), "RETRIEVAL");
  assert.equal(pendingStep(draft({ status: "REJECTED" })), null);
});

test("역할과 상태에 맞는 행동만 보인다", () => {
  const on = (user: string, role: "practitioner" | "reviewer" | "admin", values: Partial<DraftDetail>) =>
    Object.entries(permissions({ id: user, role }, draft(values)))
      .filter(([, allowed]) => allowed)
      .map(([name]) => name);
  const waiting = { status: "PENDING_REVIEWER_APPROVAL" } as const;
  assert.deepEqual(on("kim", "practitioner", {}), ["run"]);
  assert.deepEqual(on("kim", "practitioner", waiting), ["edit", "assign"]);
  assert.deepEqual(on("kim", "practitioner", { status: "REJECTED" }), ["edit", "revise"]);
  assert.deepEqual(on("rev", "reviewer", waiting), ["claim"]);
  assert.deepEqual(on("rev", "reviewer", { ...waiting, reviewer_id: "rev" }), ["decide"]);
  assert.deepEqual(on("rev", "reviewer", { ...waiting, reviewer_id: "other" }), []);
  // 작성자는 검토자 역할이 있어도 자기 초안을 승인할 수 없다.
  assert.deepEqual(on("kim", "reviewer", { ...waiting, reviewer_id: "kim" }), ["edit", "assign"]);
  assert.deepEqual(on("root", "admin", waiting), []);
  assert.deepEqual(on("kim", "admin", waiting), []);
  assert.deepEqual(on("kim", "practitioner", { status: "APPROVED" }), []);
});

test("첨부 문서는 검토를 맡은 뒤에 열 수 있다", () => {
  const rev = { id: "rev", role: "reviewer" } as const;
  assert.equal(canOpenDocuments(rev, draft({})), false);
  assert.equal(canOpenDocuments(rev, draft({ reviewer_id: "rev" })), true);
  assert.equal(canOpenDocuments({ id: "kim", role: "practitioner" }, draft({})), true);
  assert.equal(canOpenDocuments({ id: "root", role: "admin" }, draft({})), true);
});

test("같은 별칭은 다른 자료에서만 다시 고를 수 있다", () => {
  const picks = { facts: { "[인물A]": "[케이스:임대인1]", "[인물B]": "[케이스:임차인1]" }, doc: {} };
  const find = (source: string, token: string, name: string) =>
    aliasOptions(source, token, picks).find((o) => aliasName(o.alias) === name);
  assert.equal(find("doc", "[인물A]", "임대인1")?.taken, false);
  assert.equal(find("facts", "[인물B]", "임대인1")?.taken, true);
  assert.equal(find("facts", "[인물A]", "임대인1")?.taken, false);
  assert.equal(find("doc", "[인물A]", "임대인2")?.taken, false);
  assert.equal(find("doc", "[인물A]", "보증인2"), undefined);
  assert.deepEqual(aliasOptions("doc", "[주소1]", picks).map((o) => aliasName(o.alias)), ["목적물주소1", "주소1"]);
  const hint = "";
  const sources = [
    { key: "facts", label: "사실관계", tokens: [{ token: "[인물A]", hint }, { token: "[연락처1]", hint }] },
    { key: "doc", label: "문서1", tokens: [{ token: "[인물A]", hint }] },
  ];
  assert.equal(unbound(sources, picks), 1);
});

test("확인할 문단을 세고, 비운 문단은 저장하지 않는다", () => {
  const paragraph = (text: string, status: string) => ({ text, status, citations: [{ id: "c1" }] });
  const content = {
    title: "내용증명",
    sections: [
      { heading: "가", paragraphs: [paragraph("하나", "supported"), paragraph("둘", "contradicted")] },
      { heading: "나", paragraphs: [paragraph("셋", "needs_source"), paragraph("넷", "uncited")] },
    ],
  } as unknown as DraftContent;
  assert.deepEqual(unresolved(content), { bad: 1, check: 1 });
  const edit = toEdit(content);
  edit.sections[0]!.paragraphs[0]!.text = " \n";
  edit.sections[1]!.paragraphs = [];
  assert.deepEqual(pruneEdit(edit), {
    title: "내용증명",
    sections: [{ heading: "가", paragraphs: [{ text: "둘", citation_ids: ["c1"] }] }],
  });
});

test("긴 글은 한도 안에서 나눈다", () => {
  assert.deepEqual(batches(["가나", "", "다라", "마바사"], 6), ["가나\n\n다라", "마바사"]);
  const parts = batches(Array.from({ length: 10 }, () => "가".repeat(3_000)));
  assert.ok(parts.length > 1 && parts.every((p) => p.length <= 9_000));
});
