"use client";

import Link from "next/link";
import { useMemo, useState } from "react";
import { ApprovalCard } from "@/components/ApprovalCard";
import { SendReadiness } from "@/components/SendReadiness";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";
import { Badge, Card, Empty, ErrorState, Loading, PageHead, StatusBadge, Tabs } from "@/components/ui";
import { fmtDate, humanize } from "@/lib/format";
import type { Approval, ApprovalStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";

type Filter = "all" | "email" | "fit" | "contact";
type View = "pending" | "history";

const MATCH: Record<Filter, (a: Approval) => boolean> = {
  all: () => true,
  email: (a) => a.type === "send_email" || a.type === "send_followup",
  fit: (a) => a.type === "fit_review",
  contact: (a) => a.type === "contact_needed",
};

const HISTORY: ApprovalStatus[] = ["approved", "edited_and_approved", "rejected", "expired"];

function History() {
  const [status, setStatus] = useState<ApprovalStatus>("approved");
  const { data, error, loading, reload } = useApi<Approval[]>(`/api/approvals?status=${status}&limit=100`, { refreshOn: ["approval_"] });
  return (
    <Card
      title="Decided approvals"
      actions={
        <select className="select" value={status} onChange={(e) => setStatus(e.target.value as ApprovalStatus)} aria-label="Status">
          {HISTORY.map((s) => <option key={s} value={s}>{humanize(s)}</option>)}
        </select>
      }
      pad={false}
    >
      {error && <div className="card-body"><ErrorState error={error} onRetry={reload} /></div>}
      {loading && !data && <div className="card-body"><Loading /></div>}
      {data && data.length === 0 && <Empty title={`No ${humanize(status).toLowerCase()} approvals`} />}
      {data && data.length > 0 && (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr><th>Job</th><th>Type</th><th>Status</th><th>Decided</th><th>Note</th></tr>
            </thead>
            <tbody>
              {data.map((a) => (
                <tr key={a.id}>
                  <td className="title-cell">
                    {a.job_id ? <Link href={`/jobs/${a.job_id}`}>{a.payload?.job ? `${a.payload.job.title} · ${a.payload.job.company}` : `Job #${a.job_id}`}</Link> : "—"}
                    {a.edited_payload && <div className="tiny faint">Subject sent: {a.edited_payload.subject}</div>}
                  </td>
                  <td>{humanize(a.type)}</td>
                  <td><StatusBadge status={a.status} /></td>
                  <td className="small">{fmtDate(a.decided_at)}{a.decided_by ? <span className="faint"> · {a.decided_by}</span> : null}</td>
                  <td className="small muted">{a.note || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Card>
  );
}

export default function QueuePage() {
  const [view, setView] = useState<View>("pending");
  const [filter, setFilter] = useState<Filter>("all");
  const [handled, setHandled] = useState<Set<number>>(new Set());
  const toast = useToast();
  const { data, error, loading, reload } = useApi<Approval[]>("/api/approvals?status=pending&limit=200", {
    refreshOn: ["approval_"],
    pollMs: 30_000,
  });

  const pending = useMemo(() => (data ?? []).filter((a) => !handled.has(a.id)), [data, handled]);
  const shown = pending.filter(MATCH[filter]);
  const count = (f: Filter) => pending.filter(MATCH[f]).length;

  const onDone = (id: number, message: string) => {
    setHandled((prev) => new Set(prev).add(id));
    toast("good", message);
  };

  return (
    <>
      <PageHead
        title="Approval queue"
        sub="Nothing is sent, and no job is pursued past a doubt, without your decision here."
        actions={
          <button className="btn" onClick={() => { setHandled(new Set()); void reload(); }} disabled={loading}>
            <Icon name="refresh" /> Refresh
          </button>
        }
      />
      <div style={{ marginBottom: 12 }}><SendReadiness /></div>
      <Tabs
        tabs={[
          { id: "pending", label: "Pending", count: pending.length },
          { id: "history", label: "History" },
        ]}
        value={view}
        onChange={setView}
      />

      {view === "history" ? (
        <History />
      ) : (
        <div className="stack">
          <div className="toolbar" style={{ marginBottom: 0 }}>
            <div className="seg" role="group" aria-label="Filter by type">
              {(
                [
                  ["all", "All"],
                  ["email", "Emails"],
                  ["fit", "Fit reviews"],
                  ["contact", "Contacts needed"],
                ] as [Filter, string][]
              ).map(([id, label]) => (
                <button key={id} className={filter === id ? "on" : ""} onClick={() => setFilter(id)}>
                  {label} ({count(id)})
                </button>
              ))}
            </div>
            {handled.size > 0 && <Badge tone="good" icon="check">{handled.size} handled this session</Badge>}
          </div>

          {error && <ErrorState error={error} onRetry={reload} />}
          {loading && !data && <Loading rows={3} height={120} />}
          {data && shown.length === 0 && (
            <div className="card">
              <Empty icon="check" title="You're all caught up">
                New drafts, fit reviews and contact requests appear here as the pipeline produces them.
              </Empty>
            </div>
          )}
          {shown.map((a) => <ApprovalCard key={a.id} approval={a} onDone={onDone} />)}
        </div>
      )}
    </>
  );
}
