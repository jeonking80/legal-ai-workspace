"use client";

import { useCallback, useEffect, useState } from "react";
import { messageOf } from "@/lib/api";

/** 처음 열 때와 고친 뒤에 불러온다. */
export function useLoaded<T>(load: () => Promise<T>, onError: (e: unknown) => void) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState("");
  const fail = useCallback(
    (e: unknown) => {
      setError(messageOf(e));
      onError(e);
    },
    [onError],
  );
  useEffect(() => {
    load().then(setData, fail);
  }, [load, fail]);
  const reload = useCallback(async () => {
    try {
      setData(await load());
      setError("");
    } catch (e) {
      fail(e);
    }
  }, [load, fail]);
  return { data, error, reload };
}
