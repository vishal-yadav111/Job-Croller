"use client";

import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Card, ErrorState, Loading } from "@/components/ui";
import { post } from "@/lib/api";
import { timeAgo } from "@/lib/format";
import type { AlertsStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";

/** Job-alert emails from LinkedIn / Naukri / Wellfound in your inbox become jobs (read-only, every 3 hours). */
export function JobAlertsCard() {
  const { data, error, loading, reload } = useApi<AlertsStatus>("/api/alerts/status", { refreshOn: ["hunt_alerts"] });
  const { busy, run } = useAction();
  const last = data?.last_run;
  return (
    <Card
      title="Job-alert emails"
      hint="LinkedIn, Naukri, Wellfound, Indeed alerts in your Gmail → jobs. Checked every 3 hours."
      actions={
        <button className="btn btn-sm" disabled={busy !== null || !data?.gmail_connected}
          onClick={() => void run("sync", () => post("/api/alerts/sync"), "Reading your alert emails…").then(() => setTimeout(reload, 8000))}>
          {busy ? <span className="spinner" /> : <Icon name="refresh" />} Check now
        </button>
      }
    >
      {error && <ErrorState error={error} onRetry={reload} />}
      {loading && !data && <Loading rows={3} />}
      {data && (
        <div className="stack-sm small">
          <div>
            Gmail:{" "}
            {data.gmail_connected ? <Badge tone="good" icon="check">connected</Badge> : <Badge tone="warning" icon="alert">not connected</Badge>}
            {!data.enabled && <> · <Badge tone="neutral">disabled (JOB_ALERTS_ENABLED=false)</Badge></>}
          </div>
          {!data.gmail_connected && <div className="muted">Connect Gmail (SETUP.md → Gmail) to turn this on.</div>}
          {last && (
            <div className="kv">
              <span className="muted">Last check</span><span>{last.ran_at ? timeAgo(last.ran_at) : "—"}{last.skipped ? ` · ${last.skipped}` : ""}</span>
              <span className="muted">Emails read</span><span>{last.emails ?? 0}</span>
              <span className="muted">Jobs in them</span><span>{last.jobs_found ?? 0}{last.by_site ? ` (${Object.entries(last.by_site).map(([k, v]) => `${k} ${v}`).join(", ")})` : ""}</span>
              <span className="muted">New jobs saved</span><span>{last.new_jobs ?? 0}</span>
              <span className="muted">Filtered out</span><span>{(last.not_target_role ?? 0) + (last.too_old ?? 0)} (other roles, senior, or older than 7 days)</span>
            </div>
          )}
          <div className="muted">
            Turn on job alerts in LinkedIn, Naukri and Wellfound for your roles (Full Stack, Backend, Frontend, AI Engineer · Delhi NCR / Remote India).
            JobPilot only reads those emails; it never visits or logs in to the sites.
          </div>
        </div>
      )}
    </Card>
  );
}
