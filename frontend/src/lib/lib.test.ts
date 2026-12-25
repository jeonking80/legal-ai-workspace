import assert from "node:assert/strict";
import { test } from "node:test";
import { toGauge } from "./budget.ts";
import { articleTitle, buildToc, unitLabel } from "./citation.ts";
import { codePointLength, OffsetMap } from "./offsets.ts";
import { isSameOrigin } from "./origin.ts";
import { addEverywhere, addSpan, cut, groupSpans, trimRange, type PiiSpan } from "./spans.ts";

test("이모지가 있어도 서버 위치와 화면 위치가 맞는다", () => {
  const text = "가😀나𠀋다";
  const map = new OffsetMap(text);
  // 서버(코드포인트)에서 "나"는 2~3, "다"는 4~5
  const na = map.rangeToUtf16({ start: 2, end: 3 });
  assert.equal(text.slice(na.start, na.end), "나");
  const da = map.rangeToUtf16({ start: 4, end: 5 });
  assert.equal(text.slice(da.start, da.end), "다");
  assert.deepEqual(map.rangeToCodePoint(da), { start: 4, end: 5 });
  for (let i = 0; i <= 5; i++) assert.equal(map.toCodePoint(map.toUtf16(i)), i);
  assert.equal(codePointLength(text), 5);
});

test("BMP 글자만 있으면 위치가 그대로다", () => {
  const map = new OffsetMap("보증금");
  assert.equal(map.toUtf16(2), 2);
  assert.equal(map.toUtf16(99), 3);
});

const span = (start: number, end: number, kind: PiiSpan["kind"] = "인물"): PiiSpan => ({ start, end, kind });

test("겹치는 구간은 새 구간으로 바뀐다", () => {
  assert.deepEqual(addSpan([span(0, 3), span(5, 8)], span(2, 6, "주소")), [span(2, 6, "주소")]);
  assert.deepEqual(addSpan([span(5, 8)], span(3, 5)), [span(3, 5), span(5, 8)]);
});

test("같은 표현을 모두 가리되 이미 가린 곳은 건드리지 않는다", () => {
  const text = "홍길동과 홍길동산업, 홍길동";
  const existing = [span(5, 10, "주소")];
  assert.deepEqual(addEverywhere(text, existing, span(0, 3)), [span(0, 3), span(5, 10, "주소"), span(12, 15)]);
  assert.equal(groupSpans(text, addEverywhere(text, [], span(0, 3)))[0]?.spans.length, 3);
});

test("선택 앞뒤 공백을 뺀다", () => {
  assert.deepEqual(trimRange(" 가 나 ", { start: 0, end: 5 }), { start: 1, end: 4 });
  assert.equal(trimRange("   ", { start: 0, end: 3 }), null);
});

test("구간 경계로 자른 조각을 이으면 원문이 된다", () => {
  const text = "0123456789";
  const pieces = cut(text, [span(2, 5), span(4, 7), span(20, 30)]);
  assert.equal(pieces.map((p) => p.text).join(""), text);
  assert.deepEqual(pieces.map((p) => p.text), ["01", "234", "56", "789"]);
  assert.equal(cut(text, [span(0, 10)], 3, 6)[0]?.text, "345");
});

test("인용 표기와 목차", () => {
  assert.equal(unitLabel("statute:kr-housing-lease-act:2026-01-02:제7조:제2항"), "제7조 제2항");
  assert.equal(articleTitle("제3조의2(보증금의 회수) ① …"), "보증금의 회수");
  assert.equal(articleTitle("• 주택을 인도받은"), "");
  const unit = (article_no: string, paragraph_no: string | null, item_no: string | null, s: number, e: number) => ({
    canonical_citation_id: "",
    article_no,
    paragraph_no,
    item_no,
    char_start: s,
    char_end: e,
  });
  const toc = buildToc([
    unit("제1조", null, null, 0, 50),
    unit("제1조", "제1항", null, 5, 20),
    unit("제1조", "제1항", "제1호", 10, 20),
    unit("제2조", null, null, 50, 60),
  ]);
  assert.deepEqual(toc.map((t) => [t.unit.article_no, t.children.length]), [["제1조", 1], ["제2조", 0]]);
});

test("예산 게이지는 예약분을 포함하고 더 많이 찬 쪽을 쓴다", () => {
  const base = {
    scope: "daily",
    calibration_status: "calibrated",
    max_tokens: 1000,
    max_cost_usd: "1.00",
    hard_stop_locked: false,
    locked_reason: null,
    consumed_tokens: 500,
    reserved_tokens: 300,
    consumed_cost_usd: "0.10",
    reserved_cost_usd: 0,
  } as const;
  assert.equal(toGauge(base).level, "warning");
  assert.equal(toGauge({ ...base, consumed_cost_usd: "0.95" }).ratio, 0.95);
  assert.equal(toGauge({ ...base, max_tokens: null, max_cost_usd: null }).level, "unset");
  assert.equal(toGauge({ ...base, hard_stop_locked: true }).level, "stopped");
});

test("다른 출처와 Origin 없는 변경 요청을 거부한다", () => {
  const check = (origin: string | null) =>
    isSameOrigin(new Headers({ host: "127.0.0.1:3000", ...(origin ? { origin } : {}) }));
  assert.equal(check("http://127.0.0.1:3000"), true);
  assert.equal(check("http://127.0.0.1:4000"), false);
  assert.equal(check("http://evil.example"), false);
  assert.equal(check("null"), false);
  assert.equal(check(null), false);
});
