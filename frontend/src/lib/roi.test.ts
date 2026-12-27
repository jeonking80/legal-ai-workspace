import assert from "node:assert/strict";
import { test } from "node:test";
import type { RoiType } from "./api.ts";
import { duration, saving, verdict } from "./roi.ts";

test("걸린 시간을 읽기 쉽게 적는다", () => {
  for (const [seconds, shown] of [
    [0, "0초"],
    [59.5, "1분"],
    [61, "1분 1초"],
    [3600, "1시간"],
    [5445, "1시간 30분"],
    [null, "없음"],
  ] as const) {
    assert.equal(duration(seconds), shown);
  }
});

test("시간이 늘었으면 줄었다고 하지 않는다", () => {
  assert.equal(saving(0.354), "35.4% 줄어듦");
  assert.equal(saving(-0.2), "20.0% 늘어남");
  assert.equal(saving(null), "아직 비교할 수 없음");
});

test("표본이 적으면 참고값이라고 알린다", () => {
  const type = { passed: 5, manual_count: 5, elapsed_saving: 0.35 } as RoiType;
  assert.equal(verdict(type, 0.35), "목표 도달");
  assert.equal(verdict({ ...type, elapsed_saving: 0.3499 }, 0.35), "목표 미달");
  assert.equal(verdict({ ...type, manual_count: 4 }, 0.35), "목표 도달, 표본이 적어 참고값입니다");
  const none = { ...type, passed: 0, manual_count: 0, elapsed_saving: null };
  assert.equal(verdict(none, 0.35), "도구로 한 과업과 손으로 한 시간이 필요합니다");
});
