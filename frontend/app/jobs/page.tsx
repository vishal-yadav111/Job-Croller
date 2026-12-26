"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Card, Empty, ErrorState, Loading, Modal, PageHead, StatusBadge, TierBadge } from "@/components/ui";
import { post } from "@/lib/api";
import { fmtDate, humanize, pct } from "@/lib/format";
import type { JobRow, PipelineStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const STATUSES: PipelineStatus[] = ["discovered", "awaiting_approval", "drafted", "qa_failed", "sent", "followup_scheduled", "replied", "closed", "rejected"];
const PAGE = 50;

function AddJob({ onClose, onCreated }: { onClose: () => void; onCreated: (id: number) => void }) {
  const [f, setF] = useState({ company_name: "", company_domain: "", title: "", source_url: "", apply_url: "", location: "", remote_type: "unknown", outreach_mode: "referral", jd_text: "", start_pipeline: true });
  const { busy, run } = useAction();
  const set = (k: keyof typeof f) => (e: { target: { value: string } }) => setF({ ...f, [k]: e.target.value });
  const valid = f.company_name && f.title.length > 1 && /^https?:\/\//.test(f.source_url) && f.jd_text.length >= 50;
  const submit = async () => {
    const res = await run(
      "add",
      () =>
        post<{ job_id: number; created: boolean }>("/api/jobs/manual", {
          ...f,
          company_domain: f.company_domain || null,
          apply_url: f.apply_url || null,
          location: f.location || null,
        }),
      (r) => (r.created ? (f.start_pipeline ? "Job added; its pipeline is starting" : "Job added") : "This job already exists"),
    );
    if (res?.job_id) onCreated(res.job_id);
  };
  return (
    <Modal
      title="Add a job you found"
      onClose={onClose}
      footer={
        <>
          <button className="btn btn-ghost" onClick={onClose}>Cancel</button>
          <button className="btn btn-primary" disabled={!valid || busy !== null} onClick={() => void submit()}>
            {busy ? <span className="spinner" /> : <Icon name="plus" />} Add job
          </button>
        </>
      }
    >
      <p className="small muted">Paste a posting you read yourself (LinkedIn, a referral, a careers page). Nothing is scraped.</p>
      <div className="grid-2">
        <label className="field"><span>Company *</span><input className="input" value={f.company_name} onChange={set("company_name")} /></label>
        <label className="field"><span>Company domain</span><input className="input" placeholder="acme.com (helps contact search)" value={f.company_domain} onChange={set("company_domain")} /></label>
        <label className="field"><span>Job title *</span><input className="input" value={f.title} onChange={set("title")} /></label>
        <label className="field"><span>Location</span><input className="input" placeholder="Gurugram / Remote India" value={f.location} onChange={set("location")} /></label>
        <label className="field"><span>Posting URL *</span><input className="input" placeholder="https://…" value={f.source_url} onChange={set("source_url")} /></label>
        <label className="field"><span>Apply URL</span><input className="input" placeholder="https://…" value={f.apply_url} onChange={set("apply_url")} /></label>
        <label className="field">
          <span>Work mode</span>
          <select className="select" value={f.remote_type} onChange={set("remote_type")}>
            {["unknown", "remote", "hybrid", "onsite"].map((r) => <option key={r} value={r}>{humanize(r)}</option>)}
          </select>
        </label>
        <label className="field">
          <span>Outreach goal</span>
          <select className="select" value={f.outreach_mode} onChange={set("outreach_mode")}>
            <option value="referral">Referral email / DM</option>
            <option value="direct">Direct hiring email</option>
          </select>
        </label>
      </div>
      <label className="field">
        <span>Job description * <span className="faint">({f.jd_text.length} chars, min 50)</span></span>
        <textarea className="textarea" style={{ minHeight: 180 }} value={f.jd_text} onChange={set("jd_text")} />
      </label>
      <label className="check small">
        <input type="checkbox" checked={f.start_pipeline} onChange={(e) => setF({ ...f, start_pipeline: e.target.checked })} />
        Start the pipeline now (fit check, contact search, draft, QA, then your approval)
      </label>
    </Modal>
  );
}

export default function JobsPage() {
  const router = useRouter();
  const [status, setStatus] = useState("");
  const [tier, setTier] = useState("");
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [adding, setAdding] = useState(false);

  useEffect(() => {
    const t = setTimeout(() => { setQuery(q.trim()); setPage(0); }, 300);
    return () => clearTimeout(t);
  }, [q]);

  const params = new URLSearchParams({ limit: String(PAGE), offset: String(page * PAGE) });
  if (status) params.set("status", status);
  if (tier) params.set("tier", tier);
  if (query) params.set("q", query);
  const { data, error, loading, reload } = useApi<{ total: number; items: JobRow[] }>(`/api/jobs?${params}`, {
    refreshOn: ["hunt_", "pipeline_"],
  });
  const pages = data ? Math.max(1, Math.ceil(data.total / PAGE)) : 1;

  return (
    <>
      <PageHead
        title="Jobs"
        sub="Every job found on public ATS boards, RSS feeds, or added by you."
        actions={
          <>
            <button className="btn" onClick={() => void reload()} disabled={loading}><Icon name="refresh" /> Refresh</button>
            <button className="btn btn-primary" onClick={() => setAdding(true)}><Icon name="plus" /> Add job</button>
          </>
        }
      />
      <div className="toolbar">
        <input className="input" placeholder="Search title or company" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search" />
        <select className="select" value={status} onChange={(e) => { setStatus(e.target.value); setPage(0); }} aria-label="Status">
          <option value="">All stages</option>
          {STATUSES.map((s) => <option key={s} value={s}>{humanize(s)}</option>)}
        </select>
        <select className="select" value={tier} onChange={(e) => { setTier(e.target.value); setPage(0); }} aria-label="Tier">
          <option value="">All tiers</option>
          <option value="TIER_1_MUST_APPLY">Tier 1: must apply</option>
          <option value="TIER_2_BACKUP">Tier 2: backup</option>
          <option value="REJECT">Rejected by fit</option>
        </select>
        {data && <span className="small faint">{data.total} jobs</span>}
      </div>

      {error && <ErrorState error={error} onRetry={reload} />}
      <Card pad={false}>
        {loading && !data && <div className="card-body"><Loading rows={6} /></div>}
        {data && data.items.length === 0 && (
          <Empty icon="briefcase" title="No jobs match">Run a hunt from the dashboard, add boards in .env, or add a job yourself.</Empty>
        )}
        {data && data.items.length > 0 && (
          <>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th>Role</th>
                    <th>Location</th>
                    <th>Stage</th>
                    <th>Fit</th>
                    <th className="num">Match</th>
                    <th>Source</th>
                    <th>Found</th>
                  </tr>
                </thead>
                <tbody>
                  {data.items.map((j) => (
                    <tr key={j.id} className="clickable" onClick={() => router.push(`/jobs/${j.id}`)}>
                      <td>
                        <div className="title-cell">{j.title}</div>
                        <div className="small muted">{j.company}</div>
                        {j.deterministic_reject_reason && <div className="tiny faint">Filtered: {j.deterministic_reject_reason}</div>}
                      </td>
                      <td className="small">
                        {j.location || "—"}
                        {j.remote_type !== "unknown" && <div className="tiny faint">{humanize(j.remote_type)}</div>}
                      </td>
                      <td><StatusBadge status={j.status} /></td>
                      <td><TierBadge tier={j.fit_tier} /></td>
                      <td className="num small">{pct(j.fit_probability)}</td>
                      <td className="small muted">{humanize(j.source)}</td>
                      <td className="small muted">{fmtDate(j.posted_at || j.created_at, false)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <div className="pager">
              <span className="small faint">Page {page + 1} of {pages}</span>
              <div className="row">
                <button className="btn btn-sm" disabled={page === 0} onClick={() => setPage(page - 1)}>Previous</button>
                <button className="btn btn-sm" disabled={page + 1 >= pages} onClick={() => setPage(page + 1)}>Next</button>
              </div>
            </div>
          </>
        )}
      </Card>
      {adding && <AddJob onClose={() => setAdding(false)} onCreated={(id) => router.push(`/jobs/${id}`)} />}
    </>
  );
}
