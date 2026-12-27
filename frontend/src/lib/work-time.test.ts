import assert from "node:assert/strict";
import { test } from "node:test";
import { IDLE_MS, WorkTimer, type Sent } from "./work-time.ts";

function setup(answers: Sent[] = []) {
  const clock = { now: 0 };
  const sent: [string, number][] = [];
  const timer = new WorkTimer(
    async (task, seconds) => {
      sent.push([task, seconds]);
      return answers.shift() ?? "ok";
    },
    () => clock.now,
  );
  timer.task = "t";
  return { clock, sent, timer };
}

test("숨은 동안과 5분 넘게 멈춘 시간은 세지 않는다", async () => {
  const { clock, sent, timer } = setup();
  timer.touch(); // 시작하기 전의 움직임
  clock.now = 10_000;
  timer.resume();
  clock.now += 60_000;
  timer.touch();
  clock.now += IDLE_MS + 1;
  timer.touch(); // 멈춘 시간은 통째로 버린다
  clock.now += IDLE_MS;
  timer.pause(); // 딱 5분은 센다
  clock.now += 1_000_000;
  timer.touch();
  timer.resume();
  clock.now += 1_500;
  timer.touch();
  await timer.flush();
  assert.deepEqual(sent, [["t", 60 + 300 + 1]]);
  clock.now += 500; // 남겨 둔 0.5초와 합쳐 1초가 된다
  timer.touch();
  await timer.flush();
  assert.deepEqual(sent[1], ["t", 1]);
});

test("과업이 정해질 때까지 모아 두고, 끊기면 다시 보낸다", async () => {
  const { clock, sent, timer } = setup(["retry", "ok", "closed"]);
  timer.task = null;
  timer.resume();
  clock.now = 5_000;
  timer.touch();
  await timer.flush();
  assert.deepEqual(sent, []);
  timer.task = "t";
  await timer.flush();
  await timer.flush();
  await timer.flush(); // 이미 보냈다
  assert.deepEqual(sent, [["t", 5], ["t", 5]]);
  clock.now = 9_000;
  timer.touch();
  await timer.flush();
  clock.now = 20_000;
  timer.touch();
  await timer.flush(); // 서버가 끝난 과업이라고 하면 더 보내지 않는다
  assert.equal(sent.length, 3);
});
