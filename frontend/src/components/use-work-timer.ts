"use client";

import { useCallback, useEffect, useRef } from "react";
import { api, ApiError } from "@/lib/api";
import { WorkTimer, type Sent } from "@/lib/work-time";

const SEND_MS = 60_000;
const TOUCHES = ["pointerdown", "pointermove", "keydown", "wheel", "scroll"] as const;

/** 시간을 못 보내도 작업은 막지 않는다. */
async function send(task: string, seconds: number): Promise<Sent> {
  try {
    await api.addWorkTime(task, seconds);
    return "ok";
  } catch (e) {
    if (!(e instanceof ApiError) || e.status === 0 || e.status >= 500) return "retry";
    return e.status === 422 ? "dropped" : "closed";
  }
}

/**
 * run: 한 번 재는 동안 같은 값. 바뀌면 남은 시간을 앞 과업으로 보내고 0부터 다시 잰다. null 이면 재지 않는다.
 * task: 시간을 보낼 과업. 아직 없으면 모아만 둔다.
 * active: 그 과업의 화면이 앞에 있음. 다른 탭을 보는 동안은 세지 않는다.
 * 돌려주는 함수는 과업을 끝내기 직전에 남은 시간을 보낸다.
 */
export function useWorkTimer(run: string | null, task: string | null, active: boolean): () => Promise<void> {
  const current = useRef<WorkTimer | null>(null);

  useEffect(() => {
    if (run === null) return;
    const timer = new WorkTimer(send, () => performance.now());
    current.current = timer;
    return () => {
      timer.pause();
      void timer.flush();
      current.current = null;
    };
  }, [run]);

  useEffect(() => {
    if (current.current) current.current.task = task;
  }, [run, task]);

  useEffect(() => {
    const timer = current.current;
    if (run === null || !active || !timer) return;
    const touch = () => timer.touch();
    const look = () => {
      if (document.visibilityState === "visible") return timer.resume();
      timer.pause();
      void timer.flush();
    };
    look();
    document.addEventListener("visibilitychange", look);
    for (const name of TOUCHES) window.addEventListener(name, touch, { capture: true, passive: true });
    const sending = setInterval(() => void timer.flush(), SEND_MS);
    return () => {
      timer.pause();
      void timer.flush();
      clearInterval(sending);
      document.removeEventListener("visibilitychange", look);
      for (const name of TOUCHES) window.removeEventListener(name, touch, { capture: true });
    };
  }, [run, active]);

  return useCallback(async () => {
    current.current?.touch();
    await current.current?.flush();
  }, []);
}
