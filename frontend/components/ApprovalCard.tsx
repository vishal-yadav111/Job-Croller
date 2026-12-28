"use client";

// One card per pending approval. Each approval type gets the controls its decision needs:
//   send_email / send_followup -> read, edit, approve or reject the email
//   fit_review                 -> pursue or drop a job the decision layer was unsure about
//   contact_needed             -> supply a contact, mark as applied via the form, or skip

import Link from "next/link";
import { useState } from "react";
import { Icon } from "./Icon";
import { useAction } from "./Toast";
import { Badge, CopyButton } from "./ui";
import { post } from "@/lib/api";
import { countWords, fmtDate, humanize, num, pct, STEP_LABEL, timeAgo, TIER_LABEL } from "@/lib/format";
import type { Approval, ContactList, ContactNeededPayload, EmailApprovalPayload, FitDecision, FitReviewPayload, QASummary } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const FLAG: Record<string, { tone: "warning" | "serious" | "critical"; label: string; help: string }> = {
  qa_exhausted: { tone: "serious", label: "QA not passed", help: "The writer used all retries without passing QA. Read carefully." },
  qa_failed_unretryable: { tone: "critical", label: "QA failed", help: "Hard rule failure (word count, banned phrase or unverified number)." },
  jev_unavailable: { tone: "warning", label: "Judge unavailable", help: "The decision layer could not score this draft." },
  low_confidence: { tone: "warning", label: "Low confidence", help: "The judge's confidence was below the threshold." },
};

function JobHeader({ job, created }: { job: { id: number; company: string; title: string; url: string }; created: string | null }) {
  return (
    <div className="row-between">
      <div>
        <div className="strong" style={{ fontSize: 15 }}>
          {job.title} <span className="muted" style={{ fontWeight: 500 }}>at {job.company}</span>
        </div>
        <div className="row small faint" style={{ marginTop: 2 }}>
          <Link href={`/jobs/${job.id}`}>Job #{job.id}</Link>
          <span>·</span>
          <a href={job.url} target="_blank" rel="noreferrer">Posting <Icon name="external" className="" /></a>
          <span>·</span>
          <span title={fmtDate(created)}>waiting {timeAgo(created).replace(" ago", "")}</span>
        </div>
      </div>
    </div>
  );
}

function Score({ label, value, good, format = (v: number) => num(v) }: { label: string; value: number | null | undefined; good: (v: number) => boolean; format?: (v: number) => string }) {
  const ok = value === null || value === undefined ? null : good(value);
  return (
    <div className="score">
      <div className="label">{label}</div>
      <div className="value">
        {value === null || value === undefined ? <span className="faint">—</span> : format(value)}
        {ok !== null && <Icon name={ok ? "check" : "alert"} className={ok ? "ok" : "bad"} title={ok ? "Within threshold" : "Outside threshold"} />}
      </div>
    </div>
  );
}

function QAPanel({ qa }: { qa: QASummary }) {
  return (
    <div className="stack-sm">
      <div className="row-between">
        <h3>Quality checks</h3>
        {qa.passed === null ? null : qa.passed ? (
          <Badge tone="good" icon="check">Passed{qa.attempt ? ` · attempt ${qa.attempt}` : ""}</Badge>
        ) : (
          <Badge tone="serious" icon="alert">Not passed</Badge>
        )}
      </div>
      <div className="score-grid">
        <Score label="Fulfils the job's needs" value={qa.fulfillment_score} good={(v) => v >= 0.8} />
        <Score label="Language & tone" value={qa.language_score} good={(v) => v >= 0.8} />
        <Score label="Hallucination risk" value={qa.hallucination_risk} good={(v) => v <= 0.2} format={(v) => pct(v)} />
        <Score label="Spam risk" value={qa.spam_risk} good={(v) => v <= 0.2} format={(v) => pct(v)} />
      </div>
      {qa.critique_text && (
        <details className="collapse">
          <summary className="small">Reviewer critique</summary>
          <div className="pre small" style={{ marginTop: 6 }}>{qa.critique_text}</div>
        </details>
      )}
    </div>
  );
}

function FitPanel({ fit }: { fit: FitDecision | null | undefined }) {
  if (!fit) return null;
  return (
    <div className="stack-sm">
      <h3>Fit decision</h3>
      <dl className="kv small">
        <dt>Tier</dt>
        <dd>{fit.tier ? TIER_LABEL[fit.tier] ?? fit.tier : "—"}</dd>
        <dt>Match probability</dt>
        <dd>{pct(fit.match_probability)}</dd>
        {fit.reason && (
          <>
            <dt>Reason</dt>
            <dd>{fit.reason}</dd>
          </>
        )}
      </dl>
    </div>
  );
}

type Done = (approvalId: number, message: string) => void;

function EmailApproval({ approval, onDone }: { approval: Approval; onDone: Done }) {
  const p = approval.payload as EmailApprovalPayload;
  const [subject, setSubject] = useState(p.draft.subject);
  const [body, setBody] = useState(p.draft.body);
  const [note, setNote] = useState("");
  const [rejecting, setRejecting] = useState(false);
  const { busy, run } = useAction();
  const edited = subject.trim() !== p.draft.subject.trim() || body.trim() !== p.draft.body.trim();
  const words = countWords(body);
  const followup = p.type === "send_followup";

  const submit = async (decision: "approve" | "edit" | "reject") => {
    const payload =
      decision === "edit" ? { decision, subject: subject.trim(), body: body.trim(), note: note || undefined } : { decision, note: note || undefined };
    const res = await run(decision, () => post<{ status: string }>(`/api/approvals/${approval.id}/decision`, payload));
    if (res) {
      const what =
        decision === "reject"
          ? "Rejected. The email will not be sent."
          : p.dry_run
            ? "Approved. A Gmail draft is being created (dry run)."
            : "Approved. The email is scheduled inside the send window.";
      onDone(approval.id, what);
    }
  };

  return (
    <>
      <div className="approval">
        <div className="left">
          <JobHeader job={p.job} created={approval.created_at} />
          <div className="row">
            <Badge tone="info" icon={followup ? "reply" : "mail"}>{STEP_LABEL[p.step ?? "initial"] ?? "Email"}</Badge>
            {p.dry_run && <Badge icon="shield">Dry run: becomes a draft</Badge>}
            {p.flags.map((f) => (
              <Badge key={f} tone={FLAG[f]?.tone ?? "warning"} icon="alert" title={FLAG[f]?.help}>
                {FLAG[f]?.label ?? humanize(f)}
              </Badge>
            ))}
          </div>

          <div className="row small">
            <Icon name="user" className="" />
            <span className="strong">{p.contact.full_name || "Unknown name"}</span>
            {p.contact.role_title && <span className="muted">· {p.contact.role_title}</span>}
            <span className="mono muted">&lt;{p.contact.email}&gt;</span>
            {p.contact.verification_status && (
              <Badge tone={p.contact.verification_status === "verified" ? "good" : "neutral"} icon={p.contact.verification_status === "verified" ? "check" : undefined}>
                {humanize(p.contact.verification_status)}
              </Badge>
            )}
          </div>

          {followup && p.previous_email && (
            <details className="collapse">
              <summary className="small">Previous email · sent {fmtDate(p.previous_email.sent_at)}</summary>
              <div className="pre small" style={{ marginTop: 6 }}>
                <strong>{p.previous_email.subject}</strong>
                {"\n\n"}
                {p.previous_email.body}
              </div>
            </details>
          )}

          <label className="field">
            <span>Subject</span>
            <input className="input" value={subject} onChange={(e) => setSubject(e.target.value)} maxLength={300} disabled={followup} title={followup ? "Follow-ups reply in the same thread, so the subject stays the same" : undefined} />
          </label>
          <label className="field">
            <span className="row-between">
              Body
              <span className={`wordcount ${!followup && (words < 80 || words > 140) ? "bad" : "faint"}`}>
                {words} words{!followup ? " (target 80–120 + signature)" : ""}
              </span>
            </span>
            <textarea className="textarea email" value={body} onChange={(e) => setBody(e.target.value)} spellCheck />
          </label>
          {edited && (
            <div className="row small">
              <Badge tone="info" icon="wand">Edited</Badge>
              <span className="muted">Your edits are sent instead of the draft and logged as a human QA review.</span>
              <button className="btn btn-sm btn-ghost" onClick={() => { setSubject(p.draft.subject); setBody(p.draft.body); }}>Undo edits</button>
            </div>
          )}
        </div>

        <div className="right">
          <QAPanel qa={p.qa} />
          {p.evidence && p.evidence.length > 0 && (
            <div className="stack-sm">
              <h3>Projects highlighted</h3>
              {p.evidence.map((e) => (
                <div key={e.slug} className="small">
                  <div className="row-between">
                    <span className="strong">{e.name}</span>
                    <span className="faint">relevance {num(e.relevance)}</span>
                  </div>
                  {e.matched_on?.length > 0 && (
                    <div className="chips" style={{ marginTop: 4 }}>
                      {e.matched_on.slice(0, 8).map((m) => <span key={m} className="chip">{m}</span>)}
                    </div>
                  )}
                </div>
              ))}
            </div>
          )}
          <FitPanel fit={p.jev_fit_decision} />
        </div>
      </div>

      <div className="approval-actions">
        {rejecting ? (
          <>
            <input className="input" style={{ flex: 1, minWidth: 220 }} placeholder="Why reject? (optional, helps the weekly audit)" value={note} onChange={(e) => setNote(e.target.value)} autoFocus />
            <button className="btn btn-danger-solid" disabled={busy !== null} onClick={() => void submit("reject")}>
              {busy === "reject" ? <span className="spinner" /> : <Icon name="x" />} Confirm reject
            </button>
            <button className="btn btn-ghost" onClick={() => setRejecting(false)}>Cancel</button>
          </>
        ) : (
          <>
            <button className="btn btn-good" disabled={busy !== null || !body.trim() || !subject.trim()} onClick={() => void submit(edited ? "edit" : "approve")}>
              {busy === "approve" || busy === "edit" ? <span className="spinner" /> : <Icon name="check" />}
              {edited ? "Approve with my edits" : p.dry_run ? "Approve (create draft)" : "Approve & schedule"}
            </button>
            <button className="btn btn-danger" disabled={busy !== null} onClick={() => setRejecting(true)}>
              <Icon name="x" /> Reject
            </button>
            <span className="small faint" style={{ marginLeft: "auto" }}>
              {p.dry_run ? "Dry run: nothing leaves Gmail drafts." : "Sends only inside the window, under the daily cap, and stops if they reply."}
            </span>
          </>
        )}
      </div>
    </>
  );
}

function FitReview({ approval, onDone }: { approval: Approval; onDone: Done }) {
  const p = approval.payload as FitReviewPayload;
  const [note, setNote] = useState("");
  const { busy, run } = useAction();
  const submit = async (decision: "approve" | "reject") => {
    const res = await run(decision, () => post(`/api/approvals/${approval.id}/decision`, { decision, note: note || undefined }));
    if (res) onDone(approval.id, decision === "approve" ? "Pursuing this job. The pipeline continues to contact search." : "Job dropped.");
  };
  return (
    <>
      <div className="card-body stack-sm">
        <JobHeader job={p.job} created={approval.created_at} />
        <div className="row"><Badge tone="warning" icon="alert">Unsure about fit</Badge></div>
        <p className="muted small">{p.question}</p>
        <FitPanel fit={p.jev_fit_decision} />
        <input className="input" placeholder="Note (optional)" value={note} onChange={(e) => setNote(e.target.value)} />
      </div>
      <div className="approval-actions">
        <button className="btn btn-good" disabled={busy !== null} onClick={() => void submit("approve")}>
          {busy === "approve" ? <span className="spinner" /> : <Icon name="check" />} Pursue this job
        </button>
        <button className="btn btn-danger" disabled={busy !== null} onClick={() => void submit("reject")}>
          {busy === "reject" ? <span className="spinner" /> : <Icon name="x" />} Not a fit
        </button>
      </div>
    </>
  );
}

function ContactNeeded({ approval, onDone }: { approval: Approval; onDone: Done }) {
  const p = approval.payload as ContactNeededPayload;
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [role, setRole] = useState("");
  const { busy, run } = useAction();
  // People already found at this company (by "Find people now", the pipeline or the job post), best first.
  const found = useApi<ContactList>(`/api/contacts?job_id=${p.job.id}&limit=20`);
  const VERIFY_RANK: Record<string, number> = { verified: 0, accept_all: 1, unverified: 2 };
  const people = (found.data?.items ?? [])
    .filter((c) => c.email && !c.do_not_contact && c.verification_status !== "invalid")
    .sort((a, b) => (VERIFY_RANK[a.verification_status ?? ""] ?? 3) - (VERIFY_RANK[b.verification_status ?? ""] ?? 3));
  const pick = (c: (typeof people)[number]) => {
    setEmail(c.email);
    setName(c.full_name ?? "");
    setRole(c.role_title ?? "");
  };
  const submit = async (action: "provide_contact" | "skip" | "applied_manually") => {
    const body = action === "provide_contact" ? { action, email: email.trim(), full_name: name || undefined, role_title: role || undefined } : { action };
    const res = await run(action, () => post(`/api/approvals/${approval.id}/decision`, body));
    if (res) {
      onDone(
        approval.id,
        action === "provide_contact" ? "Contact saved. The writer is drafting the email." : action === "applied_manually" ? "Marked as applied via the form." : "Skipped.",
      );
    }
  };
  return (
    <>
      <div className="card-body stack-sm">
        <JobHeader job={p.job} created={approval.created_at} />
        <div className="row"><Badge tone="warning" icon="user">No contact found</Badge></div>
        <p className="muted small">{p.question}</p>
        {p.draft && (
          <div className="card card-pad stack-sm" style={{ boxShadow: "none" }}>
            <div className="row-between">
              <strong className="small">Referral email drafted from JD</strong>
              <CopyButton text={`Subject: ${p.draft.subject}\n\n${p.draft.body}`} label="Draft" />
            </div>
            <div className="tiny muted">Subject: {p.draft.subject}</div>
            <div className="pre small">{p.draft.body}</div>
          </div>
        )}
        {p.enrichment_errors.length > 0 && (
          <details className="collapse">
            <summary className="small">Why the search failed ({p.enrichment_errors.length})</summary>
            <ul className="small muted" style={{ margin: "6px 0 0", paddingLeft: 18 }}>
              {p.enrichment_errors.map((e, i) => <li key={i}>{e}</li>)}
            </ul>
          </details>
        )}
        {people.length > 0 && (
          <div className="stack-sm">
            <strong className="small">People found at {p.job.company} ({people.length})</strong>
            <ul className="small" style={{ margin: 0, paddingLeft: 0, listStyle: "none" }}>
              {people.map((c) => (
                <li key={c.id} className="row-between" style={{ padding: "4px 0", borderBottom: "1px solid var(--border)" }}>
                  <span>
                    <span className="strong">{c.full_name || c.email}</span>
                    {c.role_title && <span className="muted"> · {c.role_title}</span>}
                    <span className="faint"> · {c.email}</span>{" "}
                    <Badge tone={c.verification_status === "verified" ? "good" : "neutral"}>
                      {c.verification_status === "verified" ? "verified" : c.verification_status === "accept_all" ? "catch-all domain" : "not verified"}
                    </Badge>
                  </span>
                  <button className="btn btn-sm" disabled={busy !== null} onClick={() => pick(c)} aria-label={`Use ${c.full_name || c.email}`}>
                    Use
                  </button>
                </li>
              ))}
            </ul>
            <span className="tiny faint">“Use” fills the form below. Nothing is sent until you approve the email it drafts.</span>
          </div>
        )}
        <div className="grid-3">
          <label className="field"><span>Email *</span><input className="input" type="email" placeholder="name@company.com" value={email} onChange={(e) => setEmail(e.target.value)} /></label>
          <label className="field"><span>Full name</span><input className="input" value={name} onChange={(e) => setName(e.target.value)} /></label>
          <label className="field"><span>Role</span><input className="input" placeholder="Engineering Manager" value={role} onChange={(e) => setRole(e.target.value)} /></label>
        </div>
        <div className="row small">
          <a className="btn btn-sm" href={p.apply_url} target="_blank" rel="noreferrer"><Icon name="external" /> Open application form</a>
          <CopyButton text={p.apply_url} label="Link" />
          <span className="faint">The Chrome extension can fill the form for you; you review and submit.</span>
        </div>
      </div>
      <div className="approval-actions">
        <button className="btn btn-good" disabled={busy !== null || !/^\S+@\S+\.\S+$/.test(email.trim())} onClick={() => void submit("provide_contact")}>
          {busy === "provide_contact" ? <span className="spinner" /> : <Icon name="check" />} Use this contact
        </button>
        <button className="btn" disabled={busy !== null} onClick={() => void submit("applied_manually")}>
          <Icon name="doc" /> I applied via the form
        </button>
        <button className="btn btn-ghost" disabled={busy !== null} onClick={() => void submit("skip")}>Skip job</button>
      </div>
    </>
  );
}

export function ApprovalCard({ approval, onDone }: { approval: Approval; onDone: Done }) {
  const type = approval.payload?.type;
  return (
    <article className="card" aria-label={`Approval ${approval.id}`}>
      {type === "send_email" || type === "send_followup" ? (
        <EmailApproval approval={approval} onDone={onDone} />
      ) : type === "fit_review" ? (
        <FitReview approval={approval} onDone={onDone} />
      ) : type === "contact_needed" ? (
        <ContactNeeded approval={approval} onDone={onDone} />
      ) : (
        <div className="card-body small muted">Unknown approval type: {String(type)}</div>
      )}
    </article>
  );
}
