import assert from "node:assert/strict";
import { test } from "node:test";
import { amount, detailLines, plain, positive, positiveInteger, splitLines, splitWords } from "./admin.ts";

test("규칙 칸은 빈 줄과 겹친 말을 빼고 나눈다", () => {
  assert.deepEqual(splitWords("주소, 성명\n주소,, 계약 "), ["주소", "성명", "계약"]);
  // 정규식에는 쉼표가 들어가므로 줄로만 나눈다.
  assert.deepEqual(splitLines("[\\d,]+원\n\n제\\d+조"), ["[\\d,]+원", "제\\d+조"]);
});

test("한도는 0보다 큰 숫자만 받는다", () => {
  for (const value of ["1", " 5000 ", "0.72"]) assert.ok(positive(value));
  for (const value of ["", "0", "-1", "1,000", "1e9", "abc"]) assert.ok(!positive(value));
  for (const value of ["1", " 5000 "]) assert.ok(positiveInteger(value));
  for (const value of ["0", "10.5", "1.0"]) assert.ok(!positiveInteger(value));
});

test("작은 금액이 0달러로 보이지 않는다", () => {
  assert.equal(amount("11.0327715"), "$11.03");
  assert.equal(amount("0.0012"), "$0.0012");
  assert.equal(amount(0), "$0.00");
  assert.equal(amount("5.0E-7"), "$0.0000005");
});

test("저장된 금액을 그대로 고칠 수 있는 숫자로 바꾼다", () => {
  for (const [stored, shown] of [["5.0E-7", "0.0000005"], ["50.00000000", "50"], ["100", "100"], ["0.72", "0.72"]]) {
    assert.equal(plain(stored!), shown);
    assert.ok(positive(shown!));
  }
  assert.equal(plain(null), "");
});

test("감사 기록의 대상과 내용을 줄로 보인다", () => {
  assert.deepEqual(detailLines({ target_type: "user", target_id: "u1", detail: { before: "reviewer", count: 1 } }), [
    ["대상", "user u1"],
    ["before", "reviewer"],
    ["count", "1"],
  ]);
  assert.deepEqual(detailLines({ target_type: null, target_id: null, detail: {} }), []);
});
