import assert from "node:assert/strict";
import { test } from "node:test";
import { toGauge } from "./budget.ts";
import { articleTitle, buildToc, unitLabel } from "./citation.ts";
import { codePointLength, OffsetMap } from "./offsets.ts";
import { isSameOrigin } from "./origin.ts";
import { backendUrl, BodyTooLargeError, readBody } from "./proxy.ts";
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
  assert.deepEqual(addEverywhere(text, existing, "홍길동", "인물"), [span(0, 3), span(5, 10, "주소"), span(12, 15)]);
  assert.equal(groupSpans(text, addEverywhere(text, [], "홍길동", "인물"))[0]?.spans.length, 3);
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

test("가린 범위는 줄어들지 않는다", () => {
  const text = "홍길동(임대인)과 홍길동 서울";
  const wide = span(0, 8);
  assert.deepEqual(addEverywhere(text, [wide], "홍길동", "인물"), [wide, span(10, 13)]);
  assert.deepEqual(addEverywhere(text, [span(10, 13)], "길동 서울", "주소"), [span(10, 16, "주소")]);
  assert.deepEqual(addEverywhere(text, [wide], "", "인물"), [wide]);
});

test("음수 위치는 0으로 본다", () => {
  for (const text of ["가나", "😀나"]) {
    assert.equal(new OffsetMap(text).toUtf16(-1), 0);
    assert.equal(new OffsetMap(text).toCodePoint(-1), 0);
  }
});

test("다른 출처와 Origin 없는 변경 요청을 거부한다", () => {
  const check = (origin: string | null, protocol = "http:", publicOrigin?: string) =>
    isSameOrigin(new Headers({ host: "app.example:3000", ...(origin ? { origin } : {}) }), protocol, publicOrigin);
  assert.equal(check("http://app.example:3000"), true);
  assert.equal(check("https://app.example:3000", "https:"), true);
  for (const bad of ["http://app.example:4000", "http://evil.example", "https://app.example:3000", "ftp://app.example:3000", "null", null]) {
    assert.equal(check(bad), false, String(bad));
  }
  assert.equal(check("http://app.example:3000", "https:"), false);
  // 앞단 프록시 뒤: 안쪽 접속 주소와 무관하게 공개 주소만 받는다.
  assert.equal(check("https://law.example", "http:", "https://law.example/"), true);
  assert.equal(check("http://law.example", "http:", "https://law.example/"), false);
  assert.equal(check("http://app.example:3000", "http:", "https://law.example"), false);
});

test("백엔드 주소 끝의 빗금과 무관하게 /api 로만 보낸다", () => {
  for (const backend of ["http://127.0.0.1:8000", "http://127.0.0.1:8000/"]) {
    assert.equal(backendUrl("http://app/api/documents?x=1", backend)?.href, "http://127.0.0.1:8000/api/documents?x=1");
    assert.equal(backendUrl("http://app/openapi.json", backend), null);
    assert.equal(backendUrl("http://app//evil.example/api/x", backend), null);
  }
});

test("본문은 실제 크기로 제한한다", async () => {
  let sent = 0;
  const stream = (chunks: number) =>
    new ReadableStream<Uint8Array>({
      pull(controller) {
        if (sent++ < chunks) controller.enqueue(new Uint8Array(10).fill(sent));
        else controller.close();
      },
    });
  assert.deepEqual([...(await readBody(stream(2), 20))].slice(9, 11), [1, 2]);
  sent = 0;
  await assert.rejects(readBody(stream(1000), 25), BodyTooLargeError);
  assert.ok(sent < 10); // 끝까지 읽지 않고 멈춘다
  assert.equal((await readBody(null, 10)).byteLength, 0);
});
