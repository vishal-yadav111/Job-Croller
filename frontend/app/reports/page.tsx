"use client";

import { useState } from "react";
import { BarChart, type BarDatum } from "@/components/BarChart";
import { Banner, Card, ErrorState, Loading, PageHead, Stat } from "@/components/ui";
import { humanize, pct, slugName, STEP_LABEL, TIER_LABEL } from "@/lib/format";
import type { Breakdown, WeeklyReport } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const ANECDOTAL = 20;

function rates(rows: Breakdown[], label: (k: string) => string = (k) => k): BarDatum[] {
  return rows.map((r) => ({
    label: label(r.key),
    value: r.reply_rate ?? 0,
    n: r.sent,
    dim: r.sent < ANECDOTAL,
    extra: [
      { label: "Replies", value: String(r.replied) },
      { label: "Interviews/tasks", value: `${r.positive} (${pct(r.positive_rate)})` },
    ],
  }));
}

export default function ReportsPage() {
  const [days, setDays] = useState(7);
  const { data, error, loading, reload } = useApi<WeeklyReport>(`/api/reports/weekly?days=${days}`, { refreshOn: ["outreach_sent", "reply"] });
  const f = data?.platform.funnel;
  const fmt = (v: number) => pct(v);

  return (
    <>
      <PageHead
        title="Reports"
        sub="How the pipeline converts, and which choices get replies."
        actions={
          <div className="seg" role="group" aria-label="Period">
            {[7, 30, 90].map((d) => (
              <button key={d} className={days === d ? "on" : ""} onClick={() => setDays(d)}>{d} days</button>
            ))}
          </div>
        }
      />
      {error && <ErrorState error={error} onRetry={reload} />}
      {loading && !data && <Loading rows={4} height={60} />}
      {data && f && (
        <div className="stack">
          <div className="grid-4">
            <Stat label="Emails sent" value={f.emails_sent} foot={`${f.threads_started} threads started`} />
            <Stat label="Reply rate" value={pct(f.reply_rate)} foot={`${f.threads_with_human_reply} human replies (OOO excluded)`} />
            <Stat label="Interview / assignment rate" value={pct(f.interview_rate)} foot={`${f.threads_with_interview_or_assignment} threads`} />
            <Stat label="Low-confidence escalations" value={data.jev_escalations} foot="Decisions sent to your queue" />
          </div>

          <div className="grid-2">
            <Card title="Funnel" hint={`Last ${days} days`}>
              <BarChart
                valueLabel="Count"
                data={[
                  { label: "Jobs discovered", value: f.jobs_discovered },
                  { label: "Passed rule filter", value: f.passed_deterministic_filter },
                  { label: "Tier 1 (must apply)", value: f.fit_tier_1 },
                  { label: "Tier 2 (backup)", value: f.fit_tier_2 },
                  { label: "Emails sent", value: f.emails_sent },
                  { label: "Human replies", value: f.threads_with_human_reply },
                  { label: "Interviews / tasks", value: f.threads_with_interview_or_assignment },
                ]}
              />
            </Card>
            <Card title="Which email got the reply" hint="Step that was last sent before each human reply">
              <BarChart
                valueLabel="Replies"
                data={["initial", "followup_day4", "final_day10"].map((s) => ({ label: STEP_LABEL[s], value: data.platform.reply_after_step[s] ?? 0 }))}
              />
            </Card>
          </div>

          <Banner tone="info" title="Small samples">
            Reply rates are per thread. Faded bars have fewer than {ANECDOTAL} emails behind them; treat those as anecdotes, not trends.
          </Banner>

          <div className="grid-2">
            <Card title="Reply rate by project highlighted">
              <BarChart valueLabel="Reply rate" format={fmt} max={1} data={rates(data.platform.by_project_highlighted, slugName)} dimNote={`Fewer than ${ANECDOTAL} emails`} empty="No emails sent in this period." />
            </Card>
            <Card title="Reply rate by email length">
              <BarChart valueLabel="Reply rate" format={fmt} max={1} data={rates(data.platform.by_email_length_words, (k) => `${k} words`)} dimNote={`Fewer than ${ANECDOTAL} emails`} empty="No emails sent in this period." />
            </Card>
            <Card title="Reply rate by send hour (local)">
              <BarChart
                valueLabel="Reply rate"
                format={fmt}
                max={1}
                data={rates([...data.platform.by_send_hour_local].sort((a, b) => a.key.localeCompare(b.key)))}
                dimNote={`Fewer than ${ANECDOTAL} emails`}
                empty="No emails sent in this period."
              />
            </Card>
            <Card title="Reply rate by fit tier">
              <BarChart valueLabel="Reply rate" format={fmt} max={1} data={rates(data.platform.by_fit_tier, (k) => TIER_LABEL[k] ?? humanize(k))} dimNote={`Fewer than ${ANECDOTAL} emails`} empty="No emails sent in this period." />
            </Card>
          </div>

          <Card title="QA reviewers" hint="How often each reviewer passed a draft" pad={false}>
            <div className="table-wrap">
              <table className="table">
                <thead><tr><th>Reviewer</th><th className="num">Audits</th><th className="num">Passed</th><th className="num">Pass rate</th></tr></thead>
                <tbody>
                  {data.qa.length === 0 && <tr><td colSpan={4} className="small faint">No QA audits in this period.</td></tr>}
                  {data.qa.map((q) => (
                    <tr key={q.reviewer}>
                      <td>{q.reviewer === "jev" ? "Decision layer (Jev / judge)" : q.reviewer === "adk" ? "ADK reviewer agent" : "You (edits)"}</td>
                      <td className="num">{q.audits}</td>
                      <td className="num">{q.passed}</td>
                      <td className="num">{pct(q.audits ? q.passed / q.audits : null)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </Card>
        </div>
      )}
    </>
  );
}
