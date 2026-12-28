"use client";

import Link from "next/link";
import { usePathname } from "next/navigation";
import { useEffect, useState } from "react";
import { Icon } from "./Icon";
import { useEvents } from "@/lib/events";
import { useApi } from "@/lib/useApi";
import type { Dashboard } from "@/lib/types";

const NAV = [
  { section: "Overview" },
  { href: "/", label: "Dashboard", icon: "dashboard" },
  { href: "/queue", label: "Approval queue", icon: "inbox", badge: true },
  { section: "Pipeline" },
  { href: "/jobs", label: "Jobs", icon: "briefcase" },
  { href: "/apply", label: "Apply", icon: "wand" },
  { href: "/linkedin", label: "LinkedIn outreach", icon: "user" },
  { href: "/profile", label: "Profile & resume", icon: "doc" },
  { href: "/people", label: "People found", icon: "user" },
  { href: "/captures", label: "Captured pages", icon: "doc" },
  { href: "/outbound", label: "Outbound", icon: "send" },
  { href: "/threads", label: "Threads & replies", icon: "mail" },
  { section: "Insights" },
  { href: "/scout", label: "AI scout", icon: "sparkle" },
  { href: "/research", label: "Market research", icon: "compass" },
  { href: "/reports", label: "Reports", icon: "chart" },
  { section: "System" },
  { href: "/settings", label: "Settings", icon: "settings" },
] as const;

function ThemeToggle() {
  const [theme, setTheme] = useState<"light" | "dark" | null>(null);
  useEffect(() => {
    const saved = localStorage.getItem("jobpilot.theme") as "light" | "dark" | null;
    const initial = saved ?? (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
    setTheme(initial);
  }, []);
  if (!theme) return null;
  const next = theme === "dark" ? "light" : "dark";
  return (
    <button
      className="btn btn-sm btn-ghost"
      style={{ justifyContent: "flex-start", padding: 0 }}
      onClick={() => {
        document.documentElement.dataset.theme = next;
        localStorage.setItem("jobpilot.theme", next);
        setTheme(next);
      }}
    >
      <Icon name={next === "dark" ? "moon" : "sun"} /> {next === "dark" ? "Dark" : "Light"} mode
    </button>
  );
}

export function Sidebar() {
  const path = usePathname();
  const { state } = useEvents();
  const { data } = useApi<Dashboard>("/api/dashboard", {
    refreshOn: ["approval_", "pipeline_", "outreach_", "outbound_", "reply"],
    pollMs: 60_000,
  });

  return (
    <aside className="sidebar">
      <div className="brand">
        <div className="brand-mark">JP</div>
        <div>
          <div className="brand-name">JobPilot OS</div>
          <div className="brand-sub">Outreach copilot</div>
        </div>
      </div>
      <nav style={{ display: "contents" }} aria-label="Main">
        {NAV.map((item, i) =>
          "section" in item ? (
            <div key={i} className="nav-section">{item.section}</div>
          ) : (
            <Link
              key={item.href}
              href={item.href}
              className={`nav-link ${(item.href === "/" ? path === "/" : path.startsWith(item.href)) ? "active" : ""}`}
            >
              <Icon name={item.icon} />
              {item.label}
              {"badge" in item && data && data.pending_approvals > 0 && (
                <span className="nav-count" aria-label={`${data.pending_approvals} pending`}>{data.pending_approvals}</span>
              )}
            </Link>
          ),
        )}
      </nav>
      <div className="sidebar-foot">
        <div className="conn" title="Live updates from the backend">
          <span className={`dot ${state}`} />
          {state === "live" ? "Live updates on" : state === "connecting" ? "Connecting…" : "Live updates offline"}
        </div>
        {data && (
          <div className="conn">
            <Icon name={data.dry_run ? "shield" : "send"} className="" />
            <span style={{ display: "inline-flex", gap: 6, alignItems: "center" }}>
              {data.dry_run ? "Dry run: nothing is sent" : "Live sending"}
            </span>
          </div>
        )}
        <ThemeToggle />
      </div>
    </aside>
  );
}
