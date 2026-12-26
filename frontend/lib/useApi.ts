"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError } from "./api";
import { useEventRefresh } from "./events";

interface Options {
  /** Refetch when a live event type starts with one of these. */
  refreshOn?: string[];
  /** Also poll every N ms (fallback when the websocket is down). */
  pollMs?: number;
  skip?: boolean;
}

export function useApi<T>(path: string | null, opts: Options = {}) {
  const [data, setData] = useState<T | undefined>(undefined);
  const [error, setError] = useState<ApiError | null>(null);
  const [loading, setLoading] = useState(Boolean(path));
  const seq = useRef(0);

  const load = useCallback(async () => {
    if (!path || opts.skip) return;
    const mine = ++seq.current;
    setLoading(true);
    try {
      const result = await api<T>(path);
      if (mine === seq.current) {
        setData(result);
        setError(null);
      }
    } catch (e) {
      if (mine === seq.current) setError(e instanceof ApiError ? e : new ApiError(0, String(e)));
    } finally {
      if (mine === seq.current) setLoading(false);
    }
  }, [path, opts.skip]);

  useEffect(() => {
    void load();
    const reload = () => void load();
    window.addEventListener("jobpilot:connection", reload);
    return () => window.removeEventListener("jobpilot:connection", reload);
  }, [load]);

  useEffect(() => {
    if (!opts.pollMs) return;
    const id = setInterval(() => void load(), opts.pollMs);
    return () => clearInterval(id);
  }, [load, opts.pollMs]);

  useEventRefresh(opts.refreshOn ?? [], () => void load());

  return { data, error, loading, reload: load, setData };
}
