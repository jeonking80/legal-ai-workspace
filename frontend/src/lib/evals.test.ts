import assert from "node:assert/strict";
import { test } from "node:test";
import type { EvalRun, Metric } from "./api.ts";
import { comparable, delta, inOrder, percent, sideText } from "./evals.ts";

const metric = (passed: number, total: number) =>
  ({ passed, total, rate: total ? passed / total : null }) as Metric;
const run = (values: Partial<EvalRun>) =>
  ({ id: "a", status: "completed", items_sha256: "x", repeat_count: 1, item_ids: ["1", "2"], ...values }) as EvalRun;

test("비율에는 늘 건수가 붙고, 잴 수 없는 값은 0%로 보이지 않는다", () => {
  assert.equal(percent(metric(141, 149)), "94.6% (141/149)");
  assert.equal(percent(metric(0, 0)), "해당 없음");
  assert.equal(delta(metric(1, 2), metric(2, 2)), "+50.0%p");
  assert.equal(delta(metric(2, 2), metric(1, 2)), "-50.0%p");
  assert.equal(delta(metric(0, 0), metric(1, 2)), "");
});

test("같은 문항을 끝까지 돌린 실행끼리만 견준다", () => {
  const base = run({});
  assert.ok(comparable(base, run({ id: "b", item_ids: ["2", "1"] })));
  for (const other of [
    base,
    run({ id: "b", status: "failed" }),
    run({ id: "b", items_sha256: "y" }),
    run({ id: "b", repeat_count: 3 }),
    run({ id: "b", item_ids: ["1"] }),
  ])
    assert.ok(!comparable(base, other));
});

test("먼저 돌린 실행이 기준이 된다", () => {
  const [old, recent] = [run({ created_at: "2026-01-01" }), run({ created_at: "2026-02-01" })];
  assert.deepEqual(inOrder(recent, old), [old, recent]);
  // 초 아래 자리가 없는 시각은 글자로 견주면 순서가 뒤집힌다.
  const [whole, later] = [run({ created_at: "2026-01-01T00:00:00Z" }), run({ created_at: "2026-01-01T00:00:00.5Z" })];
  assert.deepEqual(inOrder(later, whole), [whole, later]);
});

test("판정이 남은 초안을 실패로 보이게 하지 않는다", () => {
  assert.equal(sideText({ passed: 0, total: 1, pending: 1, score: 7 }), "판정 대기");
  assert.equal(sideText({ passed: 0, total: 1, pending: 0, score: 9 }), "실패 9점");
  assert.equal(sideText({ passed: 2, total: 3, pending: 0, score: null }), "2/3회 통과");
});
