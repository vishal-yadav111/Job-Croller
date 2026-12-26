"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";
import { Icon } from "@/components/Icon";
import { Badge, Card, Empty, ErrorState, Loading, PageHead, ReplyBadge, StatusBadge } from "@/components/ui";
import { fmtDate, STEP_LABEL, timeAgo } from "@/lib/format";
import type { ThreadRow } from "@/lib/types";
import { useApi } from "@/lib/useApi";

export default function ThreadsPage() {
  const router = useRouter();
  const [status, setStatus] = useState("");
  const { data, error, loading, reload } = useApi<ThreadRow[]>(`/api/threads?limit=200${status ? `&status=${status}` : ""}`, {
    refreshOn: ["reply", "outreach_sent"],
    pollMs: 120_000,
  });
  return (
    <>
      <PageHead
        title="Threads & replies"
        sub="Every email conversation. Replies are checked every 2 minutes and stop the sequence instantly."
        actions={<button className="btn" onClick={() => void reload()} disabled={loading}><Icon name="refresh" /> Refresh</button>}
      />
      <div className="toolbar">
        <div className="seg" role="group" aria-label="Status">
          {[["", "All"], ["active", "Active"], ["replied", "Replied"], ["closed", "Closed"]].map(([v, l]) => (
            <button key={v} className={status === v ? "on" : ""} onClick={() => setStatus(v)}>{l}</button>
          ))}
        </div>
      </div>
      {error && <ErrorState error={error} onRetry={reload} />}
      <Card pad={false}>
        {loading && !data && <div className="card-body"><Loading rows={5} /></div>}
        {data && data.length === 0 && <Empty icon="mail" title="No threads yet">Threads start when the first email is sent.</Empty>}
        {data && data.length > 0 && (
          <div className="table-wrap">
            <table className="table">
              <thead><tr><th>Job</th><th>Status</th><th>Reply</th><th>Next follow-up</th><th>Sequence stopped</th></tr></thead>
              <tbody>
                {data.map((t) => (
                  <tr key={t.id} className="clickable" onClick={() => router.push(`/threads/${t.id}`)}>
                    <td><div className="title-cell">{t.job_title ?? "—"}</div><div className="small muted">{t.company ?? ""}</div></td>
                    <td><StatusBadge status={t.status} /></td>
                    <td><ReplyBadge value={t.reply_classification} />{t.reply_received_at && <div className="tiny faint">{timeAgo(t.reply_received_at)}</div>}</td>
                    <td className="small">
                      {t.next_followup_due_at ? (<><Badge tone="info" icon="clock">{STEP_LABEL[t.next_followup_step ?? ""] ?? t.next_followup_step}</Badge><div className="tiny faint">due {fmtDate(t.next_followup_due_at)}</div></>) : <span className="faint">—</span>}
                    </td>
                    <td className="small">{t.kill_switch_triggered_at ? <Badge icon="stop">{fmtDate(t.kill_switch_triggered_at)}</Badge> : <span className="faint">—</span>}</td>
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
