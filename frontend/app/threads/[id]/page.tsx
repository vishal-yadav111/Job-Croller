"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { Icon } from "@/components/Icon";
import { Badge, Banner, ErrorState, Loading, PageHead, ReplyBadge, StatusBadge } from "@/components/ui";
import { fmtDate, pct } from "@/lib/format";
import type { ThreadDetail } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const NEXT_STEP: Record<string, string> = {
  INTERVIEW_INVITE: "Reply personally and book the slot. The sequence is stopped.",
  TECHNICAL_ASSIGNMENT: "Read the assignment brief and confirm a deadline.",
  REQUEST_FOR_INFO: "Answer their questions; attach your resume if asked.",
  REJECTION: "Thank them briefly. No further emails will be sent.",
  AUTO_REPLY_OOO: "Out-of-office reply: the follow-up sequence continues on its normal schedule.",
  OTHER: "Read and reply personally.",
};

export default function ThreadPage() {
  const { id } = useParams<{ id: string }>();
  const { data, error, loading, reload } = useApi<ThreadDetail>(`/api/threads/${id}`, { refreshOn: ["reply"] });
  if (error) return <><PageHead title="Thread" /><ErrorState error={error} onRetry={reload} /></>;
  if (loading && !data) return <Loading rows={6} height={40} />;
  if (!data) return null;
  return (
    <>
      <div style={{ marginBottom: 8 }}><Link href="/threads" className="small"><Icon name="arrowLeft" className="" /> All threads</Link></div>
      <PageHead
        title={data.messages[0]?.subject || `Thread #${data.id}`}
        sub={<span className="row"><StatusBadge status={data.status} /><ReplyBadge value={data.reply_classification} />{data.job_id && <Link href={`/jobs/${data.job_id}`}>Job #{data.job_id}</Link>}</span>}
      />
      {data.reply_classification && (
        <div style={{ marginBottom: 16 }}>
          <Banner tone={data.reply_classification === "INTERVIEW_INVITE" || data.reply_classification === "TECHNICAL_ASSIGNMENT" ? "good" : "info"} title="Suggested next step">
            {NEXT_STEP[data.reply_classification]}
          </Banner>
        </div>
      )}
      <div className="stack">
        {data.messages.map((m, i) => (
          <article key={i} className={`msg ${m.direction}`}>
            <div className="msg-head">
              <div className="small">
                <span className="strong">{m.direction === "inbound" ? m.from : "You"}</span>
                <span className="faint"> → {m.direction === "inbound" ? "you" : m.to}</span>
              </div>
              <div className="row small">
                {m.classification && <ReplyBadge value={m.classification} />}
                {m.confidence !== null && m.direction === "inbound" && <Badge>conf. {pct(m.confidence)}</Badge>}
                <span className="faint">{fmtDate(m.at)}</span>
              </div>
            </div>
            <div className="msg-body small">{m.body || <span className="faint">(no text)</span>}</div>
          </article>
        ))}
      </div>
    </>
  );
}
