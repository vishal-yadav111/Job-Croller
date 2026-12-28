"use client";

import Link from "next/link";
import { BarChart } from "@/components/BarChart";
import { HuntMonitor } from "@/components/HuntMonitor";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, Empty, ErrorState, Loading, PageHead, Stat } from "@/components/ui";
import { post } from "@/lib/api";
import { useEvents } from "@/lib/events";
import { humanize, pct, providerChain, timeAgo, TIER_LABEL } from "@/lib/format";
import type { Dashboard, LiveEvent, PipelineStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const STAGES: PipelineStatus[] = [
  "discovered",
  "awaiting_approval",
  "sent",
  "followup_scheduled",
  "replied",
  "closed",
  "rejected",
];

const EVENT_ICON: Record<string, string> = {
  hunt_finished: "search",
  pipeline_updated: "layers",
  pipeline_failed: "alert",
  approval_created: "inbox",
  approval_submitted: "check",
  approval_decided: "check",
  outreach_sent: "send",
  outreach_cancelled: "x",
  outreach_failed: "alert",
  outreach_rescheduled: "clock",
  outreach_held: "pause",
  reply_received: "reply",
  kill_switch: "stop",
  research_ready: "compass",
  outbound_paused: "pause",
  outbound_resumed: "play",
};

function describe(e: LiveEvent): string {
  const job = e.job_id ? ` · job #${e.job_id}` : "";
  switch (e.type) {
    case "hunt_finished":
      return `Job hunt finished: ${e.new_jobs} new jobs${e.errors ? `, ${e.errors} source errors` : ""}`;
    case "pipeline_updated":
      return `Pipeline ${e.waiting ? "waiting for you" : humanize(String(e.status ?? "updated"))}${job}`;
    case "pipeline_failed":
      return `Pipeline failed${job}: ${String(e.error ?? "").slice(0, 120)}`;
    case "approval_created":
      return `New approval: ${humanize(String(e.kind ?? ""))}${job}`;
    case "outreach_sent":
      return `Email sent${job}`;
    case "reply_received":
      return `Reply received: ${humanize(String(e.classification ?? "unclassified"))}${e.kill_switch ? " · sequence stopped" : ""}`;
    case "outbound_paused":
      return `Outbound paused${e.reason ? `: ${e.reason}` : ""}`;
    case "research_ready":
      return "Market research report ready";
    default:
      return `${humanize(e.type)}${job}${e.reason ? ` (${e.reason})` : ""}`;
  }
}

export default function DashboardPage() {
  const { data, error, loading, reload } = useApi<Dashboard>("/api/dashboard", {
    refreshOn: ["approval_", "pipeline_", "outreach_", "outbound_", "hunt_", "reply"],
    pollMs: 60_000,
  });
  const { recent, state } = useEvents();
  const { busy, run } = useAction();

  const actions = [
    { key: "hunt", label: "Hunt jobs now", icon: "search", path: "/api/hunt/run", ok: "Job hunt started" },
    { key: "pending", label: "Start pending pipelines", icon: "play", path: "/api/pipelines/start-pending", ok: "Pipelines queued" },
    { key: "research", label: "Run market research", icon: "compass", path: "/api/research/run", ok: "Research started (takes a few minutes)" },
    { key: "evidence", label: "Re-sync evidence bank", icon: "refresh", path: "/api/evidence/sync", ok: "Evidence sync started" },
  ];

  return (
    <>
      <PageHead
        title="Dashboard"
        sub="Everything the agents did, and what is waiting for you."
        actions={
          <button className="btn" onClick={() => void reload()} disabled={loading}>
            <Icon name="refresh" /> Refresh
          </button>
        }
      />

      {error && <ErrorState error={error} onRetry={reload} />}
      {!data && !error && <Loading rows={4} height={60} />}

      {data && (
        <div className="stack">
          <div className="stack-sm">
            {data.outbound_paused && (
              <Banner tone="critical" title="Outbound is paused" action={<Link className="btn btn-sm" href="/outbound">Manage</Link>}>
                No email or follow-up will be sent until you resume.
              </Banner>
            )}
            {data.dry_run ? (
              <Banner tone="info" title="Dry-run mode is on">
                Approved emails become Gmail drafts. Nothing is sent until DRY_RUN_MODE=false in .env.
              </Banner>
            ) : (
              <Banner tone="warning" title="Live sending is on">
                Approved emails are sent inside {data.send_window}, capped at {data.daily_cap} per day.
              </Banner>
            )}
            {data.decision_backend === "none" && (
              <Banner tone="critical" title="No decision backend configured">
                Set GOOGLE_API_KEY, GROQ_API_KEY or OLLAMA_MODEL (free LLM judge), or TYPESAFE_API_KEY. Pipelines cannot score jobs or emails without one.
              </Banner>
            )}
          </div>

          <div className="grid-4">
            <Stat label="Waiting for your approval" value={data.pending_approvals} href="/queue" foot="Open the approval queue →" />
            <Stat
              label="Sent today"
              value={data.sends_today}
              of={data.daily_cap}
              meter={data.daily_cap ? data.sends_today / data.daily_cap : 0}
              foot={data.send_window}
            />
            <Stat label="Reply rate (30 days)" value={pct(data.reply_rate_30d)} foot={`${data.sent_last_30d} emails sent in 30 days`} />
            <Stat label="Scheduled to send" value={data.scheduled_emails} href="/outbound" foot="Queued with random spacing" />
          </div>

          <HuntMonitor />

          <div className="grid-3">
            <div className="span-2">
              <Card title="Jobs by pipeline stage" hint="All jobs the hunter has stored">
                <BarChart
                  valueLabel="Jobs"
                  data={STAGES.map((s) => ({ label: humanize(s), value: data.funnel[s] ?? 0 }))}
                  empty="No jobs yet. Run a hunt."
                />
              </Card>
            </div>
            <Card title="System">
              <dl className="kv">
                <dt>Decisions</dt>
                <dd>
                  <Badge tone={data.decision_backend === "none" ? "critical" : "info"} icon={data.decision_backend === "none" ? "alert" : "bolt"}>
                    {data.decision_backend === "typesafe" ? "TypeSafe Jev" : data.decision_backend === "llm" ? "LLM judge (free)" : "Not configured"}
                  </Badge>
                </dd>
                <dt>LLM chain</dt>
                <dd>{providerChain(data.llm_providers)}</dd>
                <dt>Reply check</dt>
                <dd>{data.reply_detection === "poll" ? "Polling Gmail (free)" : "Gmail push (Pub/Sub)"}</dd>
                <dt>Send window</dt>
                <dd>{data.send_window}</dd>
                <dt>Fit tiers</dt>
                <dd className="row">
                  {Object.entries(data.fit_tiers).length === 0 && <span className="faint">None scored yet</span>}
                  {Object.entries(data.fit_tiers).map(([tier, n]) => (
                    <span key={tier} className="chip">{TIER_LABEL[tier] ?? tier}: {n}</span>
                  ))}
                </dd>
              </dl>
            </Card>
          </div>

          <div className="grid-3">
            <Card title="Quick actions" hint="Each one runs in the background worker">
              <div className="stack-sm">
                {actions.map((a) => (
                  <button
                    key={a.key}
                    className="btn"
                    style={{ justifyContent: "flex-start" }}
                    disabled={busy !== null}
                    onClick={() => void run(a.key, () => post(a.path), a.ok)}
                  >
                    {busy === a.key ? <span className="spinner" /> : <Icon name={a.icon} />} {a.label}
                  </button>
                ))}
              </div>
            </Card>
            <div className="span-2">
              <Card
                title="Live activity"
                hint={state === "live" ? "Streaming from the workers" : "Live updates are offline; the page refreshes every minute"}
              >
                {recent.length === 0 ? (
                  <Empty icon="layers" title="No activity yet">Events appear here as the workers hunt, draft, send and read replies.</Empty>
                ) : (
                  <div className="feed" style={{ maxHeight: 340, overflow: "auto" }}>
                    {recent.map((e, i) => (
                      <div key={i} className="feed-item">
                        <Icon name={EVENT_ICON[e.type] ?? "info"} className="icon" />
                        <div className="small">
                          {e.job_id ? <Link href={`/jobs/${e.job_id}`}>{describe(e)}</Link> : describe(e)}
                        </div>
                        <span className="when">{timeAgo(e.at)}</span>
                      </div>
                    ))}
                  </div>
                )}
              </Card>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
