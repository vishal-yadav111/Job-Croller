"use client";

// Live events from the backend's /ws/events (Redis pub/sub). Events only say "something changed":
// pages refetch from the API, so a missed event never loses data.

import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { wsUrl } from "./api";
import type { LiveEvent } from "./types";

type Listener = (e: LiveEvent) => void;
type ConnState = "connecting" | "live" | "offline";

interface EventsCtx {
  state: ConnState;
  recent: LiveEvent[];
  subscribe: (fn: Listener) => () => void;
}

const Ctx = createContext<EventsCtx>({ state: "offline", recent: [], subscribe: () => () => {} });

export function EventsProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<ConnState>("connecting");
  const [recent, setRecent] = useState<LiveEvent[]>([]);
  const listeners = useRef(new Set<Listener>());

  useEffect(() => {
    let ws: WebSocket | null = null;
    let retry = 1000;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let closed = false;

    const connect = () => {
      setState("connecting");
      try {
        ws = new WebSocket(wsUrl());
      } catch {
        schedule();
        return;
      }
      ws.onopen = () => {
        retry = 1000;
        setState("live");
      };
      ws.onmessage = (msg) => {
        try {
          const event = JSON.parse(msg.data) as LiveEvent;
          setRecent((prev) => [event, ...prev].slice(0, 60));
          listeners.current.forEach((fn) => fn(event));
        } catch {
          /* ignore malformed */
        }
      };
      ws.onclose = () => {
        setState("offline");
        schedule();
      };
      ws.onerror = () => ws?.close();
    };

    const schedule = () => {
      if (closed) return;
      timer = setTimeout(connect, retry);
      retry = Math.min(retry * 2, 30_000);
    };

    const reconnect = () => {
      ws?.close();
      clearTimeout(timer);
      retry = 1000;
      connect();
    };

    connect();
    window.addEventListener("jobpilot:connection", reconnect);
    return () => {
      closed = true;
      clearTimeout(timer);
      window.removeEventListener("jobpilot:connection", reconnect);
      ws?.close();
    };
  }, []);

  const subscribe = (fn: Listener) => {
    listeners.current.add(fn);
    return () => {
      listeners.current.delete(fn);
    };
  };

  return <Ctx.Provider value={{ state, recent, subscribe }}>{children}</Ctx.Provider>;
}

export const useEvents = () => useContext(Ctx);

/** Call `fn` whenever an event whose type starts with one of `prefixes` arrives. */
export function useEventRefresh(prefixes: string[], fn: () => void) {
  const { subscribe } = useEvents();
  const fnRef = useRef(fn);
  fnRef.current = fn;
  const key = prefixes.join("|");
  useEffect(() => {
    const list = key.split("|");
    return subscribe((e) => {
      if (list.some((p) => e.type.startsWith(p))) fnRef.current();
    });
  }, [key, subscribe]);
}
