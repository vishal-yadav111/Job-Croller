"use client";

import Link from "next/link";
import { useState } from "react";
import { Badge, Card, Empty, ErrorState, Loading, PageHead, Tabs } from "@/components/ui";
import { fmtDate } from "@/lib/format";
import type { CaptureList, CaptureRow } from "@/lib/types";
import { useApi } from "@/lib/useApi";

function Capture({ c }: { c: CaptureRow }) {
  const [open, setOpen] = useState(false);
  const team = c.data.hiring_team ?? [];
  const facts = [c.location, c.data.posted, c.data.applicants].filter(Boolean).join(" · ");
  return (
    <Card
      title={c.title || c.title_raw || "(no title found)"}
      hint={`${c.company_name || "company not found"}${c.company_domain ? ` · ${c.company_domain}` : ""} · ${fmtDate(c.captured_at)}`}
      actions={
        <span className="row" style={{ gap: 6 }}>
          <Badge tone="info">{c.site}</Badge>
          {c.job_id ? <Link className="btn btn-sm" href={`/jobs/${c.job_id}`}>Saved job</Link> : <Badge tone="neutral">not saved</Badge>}
          <a className="btn btn-sm" href={c.url} target="_blank" rel="noreferrer">Open page</a>
        </span>
      }
    >
      <div className="stack-sm small">
        {c.title_raw && c.title_raw !== c.title && <div className="muted">Page said: “{c.title_raw}”</div>}
        {facts && <div className="muted">{facts}</div>}
        {team.length > 0 && (
          <div>
            <span className="muted">Hiring team on the page: </span>
            {team.map((t, i) => (
              <span key={t.profile_url || t.name}>{i > 0 && ", "}{t.profile_url ? <a href={t.profile_url} target="_blank" rel="noreferrer">{t.name}</a> : t.name}{t.title && <span className="faint"> ({t.title})</span>}</span>
            ))}
          </div>
        )}
        <div>
          <button className="btn btn-sm" onClick={() => setOpen(!open)}>{open ? "Hide" : "Show"} description ({c.jd_chars.toLocaleString()} chars)</button>
          {Array.isArray(c.data.extracted_by) && <span className="faint"> read by: {c.data.extracted_by.join(", ")}</span>}
        </div>
        {open && <pre className="preview" style={{ whiteSpace: "pre-wrap", maxHeight: 360, overflow: "auto" }}>{c.jd_text}</pre>}
      </div>
    </Card>
  );
}

export default function CapturesPage() {
  const [site, setSite] = useState("all");
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const params = new URLSearchParams({ limit: "100" });
  if (site !== "all") params.set("site", site);
  if (query) params.set("q", query);
  const { data, error, loading, reload } = useApi<CaptureList>(`/api/captures?${params.toString()}`);
  const sites = Object.entries(data?.by_site ?? {}).sort((a, b) => b[1] - a[1]);

  return (
    <>
      <PageHead
        title="Captured pages"
        sub="Every job page you scanned with the browser extension, with everything it read: kept even if you didn't save the job."
        actions={
          <form className="row" style={{ gap: 6 }} onSubmit={(e) => { e.preventDefault(); setQuery(q.trim()); }}>
            <input className="input" style={{ width: 220 }} placeholder="Search title or company" value={q} onChange={(e) => setQ(e.target.value)} />
            <button className="btn btn-sm" type="submit">Search</button>
          </form>
        }
      />
      <Tabs
        tabs={[{ id: "all", label: "All", count: Object.values(data?.by_site ?? {}).reduce((a, b) => a + b, 0) }, ...sites.map(([id, n]) => ({ id, label: id, count: n }))]}
        value={site}
        onChange={setSite}
      />
      <div className="stack" style={{ marginTop: 12 }}>
        {error ? (
          <ErrorState error={error} onRetry={reload} />
        ) : loading && !data ? (
          <Loading rows={4} height={60} />
        ) : !data || data.items.length === 0 ? (
          <Empty icon="inbox" title="Nothing captured yet">Open a job page and click the JobPilot extension: each scan is saved here.</Empty>
        ) : (
          data.items.map((c) => <Capture key={c.id} c={c} />)
        )}
      </div>
    </>
  );
}
