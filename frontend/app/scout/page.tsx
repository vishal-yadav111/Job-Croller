"use client";

import Link from "next/link";
import { useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, CopyButton, Empty, ErrorState, Loading, PageHead, Tabs } from "@/components/ui";
import { post } from "@/lib/api";
import { fmtDate, timeAgo } from "@/lib/format";
import type { ScoutRun, ScoutStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const RUN_TONE = { ok: "good", failed: "critical", skipped: "neutral", running: "info" } as const;
const AGENT_NAME: Record<string, string> = { claude: "Claude", codex: "Codex (ChatGPT)", gemini: "Gemini" };
type SnippetKey = "claude_code" | "claude_desktop" | "codex" | "gemini";

function duration(a: string, b: string | null) {
  if (!b) return "";
  const s = Math.round((new Date(b).getTime() - new Date(a).getTime()) / 1000);
  return s >= 60 ? `${Math.floor(s / 60)}m ${s % 60}s` : `${s}s`;
}

function RunCard({ r }: { r: ScoutRun }) {
  const [open, setOpen] = useState(false);
  const hint = [r.trigger, r.finished_at ? duration(r.started_at, r.finished_at) : "", r.cost_usd != null ? `$${r.cost_usd.toFixed(2)}` : ""]
    .filter(Boolean)
    .join(" · ");
  return (
    <Card
      title={`${AGENT_NAME[r.agent] ?? r.agent} · ${fmtDate(r.started_at)}`}
      hint={hint}
      actions={<Badge tone={RUN_TONE[r.status]}>{r.status === "ok" ? `${r.jobs_added} added` : r.status}</Badge>}
    >
      <div className="stack-sm">
        {r.error && <div className="small" style={{ color: "var(--critical, #a40e26)", whiteSpace: "pre-wrap" }}>{r.error.slice(0, 600)}</div>}
        {r.jobs.length > 0 && (
          <div className="chips">
            {r.jobs.map((j) => (
              <Link key={j.job_id} className="chip" href={`/jobs/${j.job_id}`}>{j.title} · {j.company}</Link>
            ))}
          </div>
        )}
        {r.summary && (
          <>
            <button className="btn btn-sm btn-ghost" style={{ justifySelf: "start" }} onClick={() => setOpen(!open)}>
              <Icon name="doc" /> {open ? "Hide report" : "Read report"}
            </button>
            {open && <div className="small" style={{ whiteSpace: "pre-wrap", lineHeight: 1.6 }}>{r.summary}</div>}
          </>
        )}
        {r.jobs_rejected > 0 && (
          <div className="small faint">{r.jobs_rejected} suggestion(s) refused by JobPilot&apos;s checks (rules, posting age or dead link).</div>
        )}
      </div>
    </Card>
  );
}

function Connect({ s }: { s: ScoutStatus }) {
  const [tab, setTab] = useState<SnippetKey>("claude_code");
  const help: Record<SnippetKey, string> = {
    claude_code: "Run this once in a terminal. Then ask Claude Code: “Show my best-fit jobs and draft LinkedIn notes for the top 3.”",
    claude_desktop: "Claude Desktop → Settings → Developer → Edit config. Merge this into claude_desktop_config.json and restart Claude.",
    codex: "Add to ~/.codex/config.toml (Codex CLI signed in with your ChatGPT plan).",
    gemini: "Add to ~/.gemini/settings.json (Gemini CLI signed in with your Google account).",
  };
  return (
    <Card title="Chat with your jobs" hint="Use the JobPilot connector yourself from Claude, Codex (ChatGPT) or Gemini">
      <Tabs<SnippetKey>
        tabs={[
          { id: "claude_code", label: "Claude Code" },
          { id: "claude_desktop", label: "Claude Desktop" },
          { id: "codex", label: "Codex (ChatGPT)" },
          { id: "gemini", label: "Gemini CLI" },
        ]}
        value={tab}
        onChange={setTab}
      />
      <p className="small muted" style={{ margin: "10px 0 6px" }}>{help[tab]}</p>
      <pre className="small" style={{ whiteSpace: "pre-wrap", wordBreak: "break-all", padding: 10, borderRadius: 8, background: "var(--surface-2, rgba(127,127,127,.08))" }}>
        {s.snippets[tab]}
      </pre>
      <CopyButton text={s.snippets[tab]} />
      <p className="small faint" style={{ marginTop: 8 }}>
        The ChatGPT website and the Gemini app can&apos;t reach programs on your laptop, so ChatGPT works through Codex and Gemini through Gemini CLI.
      </p>
    </Card>
  );
}

export default function ScoutPage() {
  const status = useApi<ScoutStatus>("/api/scout/status", { refreshOn: ["scout_"] });
  const runs = useApi<{ runs: ScoutRun[] }>("/api/scout/runs", { refreshOn: ["scout_"] });
  const { busy, run } = useAction();
  const s = status.data;
  const installed = s?.agents.filter((a) => a.path && a.enabled) ?? [];

  const start = (agent?: string) =>
    void run(agent ?? "all", () => post("/api/scout/run", agent ? { agent } : {}), "AI scout started. Results appear here in a few minutes.").then(() => {
      void status.reload();
      setTimeout(() => void runs.reload(), 4000);
    });

  return (
    <>
      <PageHead
        title="AI scout"
        sub="Every morning Claude, Codex or Gemini searches the web for jobs that fit you, checks them through JobPilot, and adds the good ones to Apply."
        actions={
          <>
            <button className="btn" onClick={() => { void status.reload(); void runs.reload(); }}><Icon name="refresh" /> Refresh</button>
            <button className="btn btn-primary" disabled={busy !== null || !installed.length || Boolean(s?.running)} onClick={() => start()}>
              {busy === "all" || s?.running ? <span className="spinner" /> : <Icon name="play" />} {s?.running ? "Running…" : "Run now"}
            </button>
          </>
        }
      />
      <Banner tone="info" title="Read and draft only">
        The assistants can read your criteria, a profile summary (no contact details) and your jobs, check fit, add jobs and draft LinkedIn notes.
        They cannot send email, submit applications or open LinkedIn/Naukri pages. JobPilot re-checks every job they add (your rules, posting age, live link).
      </Banner>
      {status.error && <ErrorState error={status.error} onRetry={status.reload} />}
      {!s && status.loading && <Card><Loading rows={3} /></Card>}
      {s && (
        <Card
          title="Assistants"
          hint={s.enabled ? `Runs daily at ${String(s.hour).padStart(2, "0")}:05 (${s.timezone}) · up to ${s.max_new_jobs} new jobs each` : "Disabled (AI_SCOUT_ENABLED=false)"}
        >
          <div className="stack-sm">
            {s.agents.map((a) => (
              <div key={a.agent} style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
                <b style={{ minWidth: 220 }}>{a.label}</b>
                {a.path ? <Badge tone="good" icon="check">installed</Badge> : <Badge tone="neutral">not installed</Badge>}
                {!a.enabled && <Badge tone="neutral">not in AI_SCOUT_AGENTS</Badge>}
                {a.path && a.enabled && (
                  <button className="btn btn-sm" disabled={busy !== null || s.running} onClick={() => start(a.agent)}>
                    <Icon name="play" /> Run
                  </button>
                )}
                {!a.path && <span className="small faint">{a.install}</span>}
              </div>
            ))}
          </div>
        </Card>
      )}
      <div className="stack-sm" style={{ marginTop: 12 }}>
        <h3 style={{ margin: "8px 0" }}>Runs</h3>
        {runs.error && <ErrorState error={runs.error} onRetry={runs.reload} />}
        {runs.data && runs.data.runs.length === 0 && (
          <Card><Empty icon="sparkle" title="No runs yet">Click Run now, or wait for the daily run.</Empty></Card>
        )}
        {runs.data?.runs.map((r) => <RunCard key={r.id} r={r} />)}
        {runs.data?.runs[0] && <div className="small faint">Last run {timeAgo(runs.data.runs[0].started_at)}.</div>}
      </div>
      {s && <div style={{ marginTop: 12 }}><Connect s={s} /></div>}
    </>
  );
}
