"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, Empty, ErrorState, Loading, PageHead, Tabs } from "@/components/ui";
import { post } from "@/lib/api";
import { humanize, pct, timeAgo } from "@/lib/format";
import type { ApplicationList, ApplicationRow, FitVerdict } from "@/lib/types";
import { useApi } from "@/lib/useApi";

type View = "todo" | "applied" | "skipped";

const FIT_TONE: Record<FitVerdict["tone"], "good" | "info" | "warning" | "critical" | "neutral"> = {
  good: "good",
  info: "info",
  warn: "warning",
  bad: "critical",
  neutral: "neutral",
};

const STATUS: Record<string, { tone: "neutral" | "info" | "warning" | "good"; label: string }> = {
  ready: { tone: "neutral", label: "Not opened" },
  opened: { tone: "info", label: "Opened" },
  filled: { tone: "warning", label: "Filled, awaiting your Submit" },
  submitted: { tone: "good", label: "Applied" },
  skipped: { tone: "neutral", label: "Skipped" },
};

function Setup({ resume }: { resume: boolean }) {
  const [open, setOpen] = useState(false);
  return (
    <Banner
      tone="info"
      title="How it works: JobPilot fills, you submit"
      action={<button className="btn btn-sm" onClick={() => setOpen(!open)}>{open ? "Hide setup" : "Setup steps"}</button>}
    >
      Click <b>Open &amp; fill</b>: the application opens in your browser, the JobPilot extension fills your details, attaches
      your resume and drafts answers while you watch. Salary, visa, notice-period, diversity and consent questions are left for
      you (highlighted). You review everything and click <b>Submit</b> yourself; JobPilot then records it as applied.
      {open && (
        <ol className="small" style={{ marginTop: 8 }}>
          <li>Chrome or Edge → <code>chrome://extensions</code> → turn on <b>Developer mode</b> → <b>Load unpacked</b> → choose the <code>extension</code> folder in this project.</li>
          <li>Open the extension&apos;s <b>Settings</b>: API URL <code>http://localhost:8000</code>, and your <code>API_TOKEN</code> if you set one.</li>
          <li>
            Put your resume at <code>data/resume.pdf</code>{" "}
            {resume ? <Badge tone="good" icon="check">found</Badge> : <Badge tone="warning" icon="alert">missing</Badge>}
          </li>
          <li>Works on company application pages only: Greenhouse, Lever, Ashby, Workable. Never on LinkedIn, Indeed or Naukri.</li>
        </ol>
      )}
    </Banner>
  );
}

function Row({ r, onChange }: { r: ApplicationRow; onChange: () => void }) {
  const { busy, run } = useAction();
  const router = useRouter();
  const linkedIn = () =>
    void run("linkedin", () => post(`/api/linkedin/jobs/${r.job_id}/draft`), "People to contact and messages are ready").then((res) => {
      if (res) router.push(`/linkedin?job=${r.job_id}`);
    });
  const status = r.application?.status ?? "ready";
  const openIt = () => {
    // Open synchronously (inside the click) so the browser does not block the new tab.
    window.open(r.open_url, "_blank", "noopener,noreferrer");
    void run("open", () => post(`/api/applications/${r.job_id}/open`)).then(onChange);
  };
  const setStatus = (s: "submitted" | "skipped" | "ready", msg: string) =>
    void run(s, () => post(`/api/applications/${r.job_id}/status`, { status: s }), msg).then(onChange);

  return (
    <tr>
      <td>
        <div className="title-cell">{r.title}</div>
        <div className="small muted">
          {r.company}
          {r.location ? ` · ${r.location}` : ""}
          {r.remote_type && r.remote_type !== "unknown" ? ` · ${humanize(r.remote_type)}` : ""}
        </div>
      </td>
      <td>
        <Badge tone={FIT_TONE[r.fit.tone]}>{r.fit.label}</Badge>
        {r.fit.probability != null && <span className="small faint"> {pct(r.fit.probability)}</span>}
        {r.fit.reason && <div className="small muted">{r.fit.reason}</div>}
      </td>
      <td>
        <Badge tone={STATUS[status].tone}>{STATUS[status].label}</Badge>
        {r.application?.submitted_at && <div className="small faint">{timeAgo(r.application.submitted_at)}</div>}
        {status === "filled" && r.application && r.application.left_for_user.length > 0 && (
          <div className="small muted" title={r.application.left_for_user.join("\n")}>
            {r.application.left_for_user.length} left for you
          </div>
        )}
      </td>
      <td className="small">{r.can_autofill ? humanize(r.ats) : <span className="faint">{humanize(r.source)} (no autofill)</span>}</td>
      <td>
        <div className="row-actions" style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
          {status !== "submitted" && (
            <button className={`btn btn-sm ${r.can_autofill ? "btn-primary" : ""}`} onClick={openIt} disabled={busy !== null}
              title={r.can_autofill ? "Opens the form in a new tab; the extension fills it" : "This site has no autofill; apply on the page yourself"}>
              <Icon name={r.can_autofill ? "wand" : "external"} /> {r.can_autofill ? "Open & fill" : "Open posting"}
            </button>
          )}
          {status !== "submitted" && (
            <button className="btn btn-sm" onClick={() => setStatus("submitted", "Marked as applied")} disabled={busy !== null}>
              <Icon name="check" /> Applied
            </button>
          )}
          {status !== "skipped" && status !== "submitted" && (
            <button className="btn btn-sm btn-ghost" onClick={() => setStatus("skipped", "Skipped")} disabled={busy !== null}>
              <Icon name="x" /> Skip
            </button>
          )}
          <button className="btn btn-sm" onClick={linkedIn} disabled={busy !== null} title="Who to contact at this company on LinkedIn, with drafted messages you send yourself">
            {busy === "linkedin" ? <span className="spinner" /> : <Icon name="user" />} LinkedIn
          </button>
          {(status === "skipped" || status === "submitted") && (
            <button className="btn btn-sm btn-ghost" onClick={() => setStatus("ready", "Moved back to your list")} disabled={busy !== null}>
              <Icon name="reply" /> Undo
            </button>
          )}
        </div>
      </td>
    </tr>
  );
}

export default function ApplyPage() {
  const [view, setView] = useState<View>("todo");
  const [unreviewed, setUnreviewed] = useState(false);
  const params = new URLSearchParams({ view, include_unreviewed: String(unreviewed) });
  const { data, error, loading, reload } = useApi<ApplicationList>(`/api/applications?${params}`, {
    refreshOn: ["application_", "pipeline_", "hunt_"],
  });
  const counts = data?.counts ?? {};
  const inProgress = (counts.opened ?? 0) + (counts.filled ?? 0);

  return (
    <>
      <PageHead
        title="Apply"
        sub="Jobs JobPilot thinks you can get, best first. It fills each application in your browser; you click Submit."
        actions={<button className="btn" onClick={() => void reload()} disabled={loading}><Icon name="refresh" /> Refresh</button>}
      />
      <Setup resume={Boolean(data?.resume_available)} />
      <div className="toolbar">
        <Tabs<View>
          tabs={[
            { id: "todo", label: "To apply", count: view === "todo" ? data?.items.length : inProgress || undefined },
            { id: "applied", label: "Applied", count: counts.submitted },
            { id: "skipped", label: "Skipped", count: counts.skipped },
          ]}
          value={view}
          onChange={setView}
        />
        {view === "todo" && (
          <label className="check small">
            <input type="checkbox" checked={unreviewed} onChange={(e) => setUnreviewed(e.target.checked)} />
            Include jobs the AI has not reviewed yet
          </label>
        )}
      </div>

      {error && <ErrorState error={error} onRetry={reload} />}
      <Card pad={false}>
        {loading && !data && <div className="card-body"><Loading rows={6} /></div>}
        {data && data.items.length === 0 && (
          <Empty icon="briefcase" title={view === "todo" ? "Nothing to apply to yet" : view === "applied" ? "No applications yet" : "Nothing skipped"}>
            {view === "todo"
              ? "Run a hunt from the dashboard. Jobs that pass your criteria and the AI fit check show up here."
              : "Applications you submit show up here."}
          </Empty>
        )}
        {data && data.items.length > 0 && (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th>Role</th>
                  <th>Can you get it?</th>
                  <th>Application</th>
                  <th>Site</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {data.items.map((r) => <Row key={r.job_id} r={r} onChange={() => void reload()} />)}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </>
  );
}
