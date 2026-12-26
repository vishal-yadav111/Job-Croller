"use client";

import { useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, Empty, ErrorState, Loading, PageHead, Stat } from "@/components/ui";
import { post } from "@/lib/api";
import { fmtDate, STEP_LABEL, timeAgo } from "@/lib/format";
import type { Dashboard, OutreachRow } from "@/lib/types";
import { useApi } from "@/lib/useApi";

export default function OutboundPage() {
  const dash = useApi<Dashboard>("/api/dashboard", { refreshOn: ["outreach_", "outbound_", "approval_"] });
  const scheduled = useApi<OutreachRow[]>("/api/outreach/scheduled", { refreshOn: ["outreach_", "approval_", "reply"], pollMs: 60_000 });
  const [reason, setReason] = useState("");
  const { busy, run } = useAction();
  const d = dash.data;

  const toggle = async (paused: boolean) => {
    const res = await run("pause", () => post("/api/outbound/pause", { paused, reason }), paused ? "Outbound paused. Nothing will be sent." : "Outbound resumed");
    if (res !== undefined) {
      setReason("");
      void dash.reload();
    }
  };

  return (
    <>
      <PageHead title="Outbound" sub="Sending controls, limits and the send queue." />
      {dash.error && <ErrorState error={dash.error} onRetry={dash.reload} />}
      {!d && !dash.error && <Loading rows={3} height={50} />}
      {d && (
        <div className="stack">
          <Card title="Kill switch" hint="Stops every send and follow-up immediately. Checked again right before each email.">
            <div className="row-between">
              <div className="row">
                <label className="switch" title={d.outbound_paused ? "Resume sending" : "Pause all sending"}>
                  <input type="checkbox" checked={d.outbound_paused} disabled={busy !== null} onChange={(e) => void toggle(e.target.checked)} />
                  <span className="track" />
                  <span className="sr-only">Pause outbound</span>
                </label>
                <div>
                  <div className="strong">{d.outbound_paused ? "Outbound is paused" : "Outbound is running"}</div>
                  <div className="small muted">{d.outbound_paused ? "Scheduled emails wait until you resume." : "Approved emails go out inside the send window."}</div>
                </div>
              </div>
              {!d.outbound_paused && (
                <input className="input" style={{ maxWidth: 320 }} placeholder="Reason (optional), e.g. on holiday" value={reason} onChange={(e) => setReason(e.target.value)} />
              )}
            </div>
          </Card>

          {d.dry_run && (
            <Banner tone="info" title="Dry-run mode: nothing is scheduled for sending">
              Approved emails become Gmail drafts you can send yourself. Set DRY_RUN_MODE=false in .env (and restart) when your drafts look right.
            </Banner>
          )}

          <div className="grid-4">
            <Stat label="Sent today" value={d.sends_today} of={d.daily_cap} meter={d.daily_cap ? d.sends_today / d.daily_cap : 0} foot="Hard cap per inbox (max 25)" />
            <Stat label="Send window" value={<span style={{ fontSize: 18 }}>{d.send_window.split(" ")[0]}</span>} foot={d.send_window.split(" ").slice(1).join(" ")} />
            <Stat label="Scheduled" value={d.scheduled_emails} foot="Randomised spacing between sends" />
            <Stat label="Sequence" value={<span style={{ fontSize: 18 }}>1 + 2</span>} foot="Initial, Day 4, Day 10. Stops on any reply." />
          </div>

          <Card title="Send queue" hint="Approved emails waiting for their slot" pad={false}>
            {scheduled.error && <div className="card-body"><ErrorState error={scheduled.error} onRetry={scheduled.reload} /></div>}
            {scheduled.loading && !scheduled.data && <div className="card-body"><Loading /></div>}
            {scheduled.data && scheduled.data.length === 0 && <Empty icon="send" title="Nothing scheduled">Approve drafts in the queue to schedule them.</Empty>}
            {scheduled.data && scheduled.data.length > 0 && (
              <div className="table-wrap">
                <table className="table">
                  <thead><tr><th>Sends</th><th>To</th><th>Subject</th><th>Step</th><th>Note</th></tr></thead>
                  <tbody>
                    {scheduled.data.map((o) => (
                      <tr key={o.id}>
                        <td className="small"><div className="strong">{fmtDate(o.scheduled_for)}</div><div className="faint">{timeAgo(o.scheduled_for)}</div></td>
                        <td className="small">{o.contact?.full_name || "—"}<div className="faint mono">{o.contact?.email}</div></td>
                        <td className="small">{o.subject}</td>
                        <td><Badge tone="info" icon={o.step === "initial" ? "mail" : "reply"}>{STEP_LABEL[o.step]}</Badge></td>
                        <td className="small muted">{o.error || "—"}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>

          <Card title="Safety rules enforced by the backend">
            <ul className="small muted" style={{ margin: 0, paddingLeft: 18, display: "grid", gap: 4 }}>
              <li>No email is sent without your approval in the queue.</li>
              <li>A reply on a thread stops its follow-ups and cancels anything unsent for that contact.</li>
              <li>Daily cap, send window and pause flag are re-checked atomically just before each send.</li>
              <li>Jobs come only from public ATS APIs, RSS feeds and jobs you add. No LinkedIn/Indeed/Naukri automation.</li>
            </ul>
          </Card>
        </div>
      )}
    </>
  );
}
