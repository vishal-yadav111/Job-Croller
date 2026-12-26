"use client";

import type { ReactNode } from "react";
import { EventsProvider } from "@/lib/events";
import { ToastProvider } from "@/components/Toast";

export function Providers({ children }: { children: ReactNode }) {
  return (
    <ToastProvider>
      <EventsProvider>{children}</EventsProvider>
    </ToastProvider>
  );
}
