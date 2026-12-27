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
    return e instanceof ApiError && e.status > 0 && e.status < 500 ? "closed" : "retry";
  }
}

/**
 * open: 과업을 하는 중. 닫히면 남은 시간을 보내고 새로 시작한다.
 * active: 그 과업의 화면이 앞에 있음. 다른 탭을 보는 동안은 세지 않는다.
 * 돌려주는 함수는 과업을 끝내기 직전에 남은 시간을 보낸다.
 */
export function useWorkTimer(task: string | null, open: boolean, active: boolean): () => Promise<void> {
  const current = useRef<WorkTimer | null>(null);

  useEffect(() => {
    if (!open) return;
    const timer = new WorkTimer(send, () => performance.now());
    current.current = timer;
    return () => {
      timer.pause();
      void timer.flush();
      current.current = null;
    };
  }, [open]);

  useEffect(() => {
    if (current.current) current.current.task = task;
  }, [task, open]);

  useEffect(() => {
    const timer = current.current;
    if (!open || !active || !timer) return;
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
      clearInterval(sending);
      document.removeEventListener("visibilitychange", look);
      for (const name of TOUCHES) window.removeEventListener(name, touch, { capture: true });
    };
  }, [open, active]);

  return useCallback(async () => {
    current.current?.touch();
    await current.current?.flush();
  }, []);
}
