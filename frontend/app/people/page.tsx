"use client";

import Link from "next/link";
import { useState } from "react";
import { SendReadiness } from "@/components/SendReadiness";
import { Badge, Card, CopyButton, Empty, ErrorState, Loading, PageHead } from "@/components/ui";
import { humanize, timeAgo } from "@/lib/format";
import type { ContactList } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const VERIFY_TONE: Record<string, "good" | "warning" | "critical" | "neutral"> = {
  verified: "good",
  accept_all: "warning",
  invalid: "critical",
};

export default function PeoplePage() {
  const [q, setQ] = useState("");
  const [query, setQuery] = useState("");
  const { data, error, loading, reload } = useApi<ContactList>(`/api/contacts?limit=300${query ? `&q=${encodeURIComponent(query)}` : ""}`, {
    refreshOn: ["pipeline_", "approval_"],
  });

  return (
    <>
      <PageHead
        title="People found"
        sub="Everyone JobPilot found at the companies you're applying to: from job posts, the hiring team shown on the page, GetProspect, Hunter and Apollo. Nothing is sent from here."
      />
      <div style={{ marginBottom: 12 }}><SendReadiness compact /></div>
      <Card
        title={data ? `${data.items.length} shown · ${data.with_email} with email` : "Contacts"}
        actions={
          <form className="row" style={{ gap: 6 }} onSubmit={(e) => { e.preventDefault(); setQuery(q.trim()); }}>
            <input className="input" style={{ width: 240 }} placeholder="Search name, email, company, role" value={q} onChange={(e) => setQ(e.target.value)} />
            <button className="btn btn-sm" type="submit">Search</button>
          </form>
        }
        pad={false}
      >
        {error ? (
          <div style={{ padding: 16 }}><ErrorState error={error} onRetry={reload} /></div>
        ) : loading && !data ? (
          <div style={{ padding: 16 }}><Loading rows={5} /></div>
        ) : !data || data.items.length === 0 ? (
          <div style={{ padding: 16 }}>
            <Empty icon="user" title="No people found yet">
              Open a job and click <strong>Find people now</strong>. If the company website is missing, add it on the job page.
              Add <code>GETPROSPECT_API_KEY</code> (free plan) or <code>HUNTER_API_KEY</code> to <code>.env</code> to look people up.
            </Empty>
          </div>
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr><th>Person</th><th>Role</th><th>Email</th><th>Status</th><th>Company</th><th>Jobs</th><th>Source</th><th>Found</th></tr>
              </thead>
              <tbody>
                {data.items.map((p) => (
                  <tr key={p.id} style={p.do_not_contact ? { opacity: 0.5 } : undefined}>
                    <td className="small strong">
                      {p.linkedin_url ? <a href={p.linkedin_url} target="_blank" rel="noreferrer">{p.full_name || "—"}</a> : p.full_name || "—"}
                      {p.do_not_contact && <> <Badge tone="critical">do not contact</Badge></>}
                    </td>
                    <td className="small muted">{p.role_title || humanize(p.contact_type || "")}</td>
                    <td className="small">
                      <span className="row" style={{ gap: 6 }}>
                        <span className="mono">{p.email}</span>
                        <CopyButton text={p.email} label="" />
                      </span>
                    </td>
                    <td><Badge tone={VERIFY_TONE[p.verification_status || ""] ?? "neutral"}>{humanize(p.verification_status || "unverified")}</Badge></td>
                    <td className="small">{p.company}{p.company_domain && <div className="faint mono">{p.company_domain}</div>}</td>
                    <td className="small">
                      {p.jobs.slice(0, 3).map((j) => (
                        <div key={j.job_id}><Link href={`/jobs/${j.job_id}`}>{j.title}</Link></div>
                      ))}
                    </td>
                    <td className="small muted">{humanize(p.source || "")}</td>
                    <td className="small faint">{p.found_at ? timeAgo(p.found_at) : ""}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Card>
    </>
  );
}
