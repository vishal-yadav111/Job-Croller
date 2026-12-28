"use client";

import Link from "next/link";
import { Badge, Banner } from "@/components/ui";
import type { Readiness } from "@/lib/types";
import { useApi } from "@/lib/useApi";

/** Answers "I approved it, why was nothing sent?" with the exact blockers and how to clear each one. */
export function SendReadiness({ compact = false }: { compact?: boolean }) {
  const { data } = useApi<Readiness>("/api/outbound/readiness", { refreshOn: ["approval_", "outreach_", "pipeline_", "outbound_"] });
  if (!data) return null;
  const chips = (
    <span className="row" style={{ gap: 6, flexWrap: "wrap" }}>
      <Badge tone={data.dry_run ? "warning" : "good"}>{data.dry_run ? "Dry run (no real sends)" : "Live sending"}</Badge>
      <Badge tone={data.gmail_connected ? "good" : "critical"}>{data.gmail_connected ? "Gmail connected" : "Gmail not connected"}</Badge>
      <Badge tone={data.contacts_with_email ? "good" : "warning"}>{data.contacts_with_email} contacts with email</Badge>
      {data.sent_today != null && <Badge tone="neutral">{data.sent_today}/{data.daily_cap} sent today</Badge>}
      {data.paused && <Badge tone="critical">Paused</Badge>}
    </span>
  );
  if (data.blockers.length === 0) {
    return compact ? chips : <Banner tone="good" title="Ready to send">Approved emails go out in the send window, within the daily cap. {chips}</Banner>;
  }
  return (
    <Banner tone="warning" title="Why approved emails are not being sent">
      <div className="stack-sm">
        {chips}
        <ol className="small" style={{ margin: "6px 0 0", paddingLeft: 18 }}>
          {data.blockers.map((b) => (
            <li key={b.key} style={{ marginBottom: 4 }}>
              <span className="strong">{b.text}</span> <span className="muted">{b.fix}</span>
            </li>
          ))}
        </ol>
        {!compact && (
          <span className="small muted">
            Approving a <em>fit review</em> only confirms the job fits. An email is written once a person is found, and then needs its own approval.
            See <Link href="/people">People found</Link>.
          </span>
        )}
      </div>
    </Banner>
  );
}
