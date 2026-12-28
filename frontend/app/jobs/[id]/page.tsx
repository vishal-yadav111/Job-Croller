"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, CopyButton, Empty, ErrorState, Loading, PageHead, StatusBadge, Tabs, TierBadge } from "@/components/ui";
import { api, getApiUrl, getToken, post } from "@/lib/api";
import { fmtDate, humanize, num, pct, STEP_LABEL } from "@/lib/format";
import type { Autofill, FindPeopleResult, JobDetail, JobResume, KeywordMatch, OutreachRow, PipelineView } from "@/lib/types";
import { useApi } from "@/lib/useApi";

type Tab = "overview" | "pipeline" | "emails" | "decisions" | "autofill" | "resume";

const NODE_LABEL: Record<string, string> = {
  hunter: "Load job",
  deterministic_filter: "Rule-based filter",
  jev_tech_fit: "Tech-fit decision",
  fit_review: "Your fit review",
  enrich_contact: "Contact search",
  manual_contact: "Your contact input",
  rag_select_projects: "Project selection",
  outreach_writer: "Email writer",
  qa_language_guard: "QA & language guard",
  prepare_approval: "Prepare approval",
  human_approval: "Your approval",
  gmail_sender: "Gmail send / draft",
  await_delivery: "Waiting for delivery",
  schedule_followups: "Schedule follow-ups",
};

function Pipeline({ jobId, hasPipeline }: { jobId: number; hasPipeline: boolean }) {
  const { data, error, loading, reload } = useApi<PipelineView>(hasPipeline ? `/api/jobs/${jobId}/pipeline` : null, {
    refreshOn: ["pipeline_", "approval_", "outreach_"],
  });
  if (!hasPipeline) return <Empty icon="layers" title="No pipeline yet">Start it from the button above.</Empty>;
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (loading && !data) return <Loading rows={4} />;
  if (!data) return null;
  const waiting = data.interrupts[0]?.value as Record<string, unknown> | undefined;
  return (
    <div className="stack">
      <div className="grid-3">
        <Card title="State">
          <dl className="kv small">
            <dt>Status</dt><dd><StatusBadge status={data.status} /></dd>
            <dt>Next step</dt><dd>{data.next.length ? data.next.map((n) => NODE_LABEL[n] ?? n).join(", ") : "Finished"}</dd>
            <dt>Waiting</dt>
            <dd>
              {waiting ? (
                waiting.type === "awaiting_delivery" ? (
                  <Badge tone="info" icon="clock">Delivery by the outbound worker</Badge>
                ) : (
                  <Link href="/queue"><Badge tone="warning" icon="inbox">{humanize(String(waiting.type))} in your queue</Badge></Link>
                )
              ) : "No"}
            </dd>
            {data.reject_reason && (<><dt>Stopped because</dt><dd>{data.reject_reason}</dd></>)}
          </dl>
        </Card>
        <div className="span-2">
          <Card title="Projects selected for this job" hint="Evidence bank retrieval (semantic + keyword)">
            {!data.selected_projects?.length ? (
              <span className="small faint">Not selected yet.</span>
            ) : (
              <div className="stack-sm">
                {data.selected_projects.map((p) => (
                  <div key={p.slug}>
                    <div className="row-between small"><span className="strong">{p.name}</span><span className="faint">relevance {num(p.relevance)}</span></div>
                    <div className="chips" style={{ marginTop: 4 }}>{p.matched_on.map((m) => <span key={m} className="chip">{m}</span>)}</div>
                  </div>
                ))}
              </div>
            )}
          </Card>
        </div>
      </div>
      {data.errors.length > 0 && (
        <Card title="Errors and notes" hint="Recorded by pipeline steps; Retry continues from the failed step">
          <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>
            {data.errors.map((e, i) => <li key={i} className="muted">{e}</li>)}
          </ul>
        </Card>
      )}
      <Card title="QA attempts" hint="Writer → QA loop; at most 2 rewrites with the reviewer's critique">
        {data.qa_history.length === 0 ? (
          <span className="small faint">No drafts yet.</span>
        ) : (
          <div className="stack-sm">
            {data.qa_history.map((r, i) => {
              const d = (r.deterministic ?? {}) as Record<string, unknown>;
              const list = (k: string) => (Array.isArray(d[k]) ? (d[k] as string[]) : []);
              const det = {
                word_count: d.word_count as number | undefined,
                issues: [
                  ...(d.word_count_ok === false ? [`Word count ${d.word_count} outside ${d.min_words}–${d.max_words}`] : []),
                  ...list("banned_phrases").map((x) => `Banned phrase: "${x}"`),
                  ...list("spam_terms").map((x) => `Spam term: "${x}"`),
                  ...list("unsupported_numbers").map((x) => `Number not in verified claims: ${x}`),
                  ...list("unknown_evidence_slugs").map((x) => `Unknown project: ${x}`),
                  ...(d.too_many_projects ? ["Too many projects mentioned"] : []),
                  ...list("subject_issues").map((x) => `Subject: ${x}`),
                ],
              };
              const scores: Record<string, number | null> = {
                fulfillment: (r.fulfillment_score as number | null) ?? null,
                language: (r.language_score as number | null) ?? null,
                hallucination_risk: (r.hallucination_risk as number | null) ?? null,
                spam_risk: (r.spam_risk as number | null) ?? null,
              };
              return (
                <div key={i} className="card card-pad" style={{ boxShadow: "none" }}>
                  <div className="row-between">
                    <span className="strong">Attempt {String(r.attempt ?? i + 1)}</span>
                    {r.passed ? <Badge tone="good" icon="check">Passed</Badge> : <Badge tone="serious" icon="alert">Failed</Badge>}
                  </div>
                  <div className="row small muted" style={{ marginTop: 6 }}>
                    {det.word_count !== undefined && <span className="chip">{det.word_count} words</span>}
                    {Object.entries(scores).map(([k, v]) => <span key={k} className="chip">{humanize(k)}: {v === null ? "—" : num(v)}</span>)}
                  </div>
                  {det.issues && det.issues.length > 0 && (
                    <ul className="small" style={{ margin: "8px 0 0", paddingLeft: 18 }}>{det.issues.map((x, j) => <li key={j}>{x}</li>)}</ul>
                  )}
                  {typeof r.critique_text === "string" && r.critique_text && <div className="pre small" style={{ marginTop: 8 }}>{r.critique_text}</div>}
                </div>
              );
            })}
          </div>
        )}
      </Card>
    </div>
  );
}

function Email({ o }: { o: OutreachRow }) {
  return (
    <div className="card">
      <div className="card-head">
        <div>
          <div className="row"><h3>{STEP_LABEL[o.step] ?? o.step}</h3><StatusBadge status={o.status} />{o.dry_run && <Badge icon="shield">Dry run</Badge>}</div>
          <div className="small faint" style={{ marginTop: 2 }}>
            {o.contact ? `To ${o.contact.full_name ?? ""} <${o.contact.email}>` : ""}
            {o.sent_at ? ` · sent ${fmtDate(o.sent_at)}` : o.scheduled_for ? ` · scheduled ${fmtDate(o.scheduled_for)}` : ""}
          </div>
        </div>
        <CopyButton text={`${o.subject}\n\n${o.body}`} label="Email" />
      </div>
      <div className="card-body stack-sm">
        <div className="strong">{o.subject}</div>
        <div className="prose small">{o.body}</div>
        {(o.cancelled_reason || o.error) && <Banner tone={o.error ? "critical" : "info"}>{o.error || o.cancelled_reason}</Banner>}
        {o.qa.length > 0 && (
          <details className="collapse">
            <summary className="small">QA audit trail ({o.qa.length})</summary>
            <div className="table-wrap" style={{ marginTop: 8 }}>
              <table className="table">
                <thead><tr><th>Attempt</th><th>Reviewer</th><th>Result</th><th className="num">Fulfil</th><th className="num">Language</th><th className="num">Halluc.</th><th className="num">Spam</th><th>Critique</th></tr></thead>
                <tbody>
                  {o.qa.map((a, i) => (
                    <tr key={i}>
                      <td>{a.attempt === 99 ? "Human" : a.attempt}</td>
                      <td>{humanize(a.reviewer)}</td>
                      <td>{a.passed ? <Badge tone="good" icon="check">Pass</Badge> : <Badge tone="serious" icon="alert">Fail</Badge>}</td>
                      <td className="num">{num(a.fulfillment)}</td>
                      <td className="num">{num(a.language)}</td>
                      <td className="num">{pct(a.hallucination_risk)}</td>
                      <td className="num">{pct(a.spam_risk)}</td>
                      <td className="small muted" style={{ maxWidth: 360 }}>{a.critique || "—"}{a.unsupported_claims.length ? ` · Unsupported: ${a.unsupported_claims.join("; ")}` : ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        )}
      </div>
    </div>
  );
}

function safeHostname(url: string): string {
  try {
    return new URL(url).hostname;
  } catch {
    return "the application form";
  }
}

function AutofillView({ jobId }: { jobId: number }) {
  const { data, error, loading, reload } = useApi<Autofill>(`/api/extension/autofill/${jobId}`);
  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (loading && !data) return <Loading rows={5} />;
  if (!data) return null;
  return (
    <div className="stack">
      <Banner tone="info" title="Autofill only. You submit.">
        The Chrome extension fills these values into the application form at {safeHostname(data.job.apply_url)}. It never clicks submit. You can also copy values from here.
      </Banner>
      {data.dm_message && (
        <Card title="Short referral DM" actions={<CopyButton text={data.dm_message} label="DM" />}>
          <div className="pre small">{data.dm_message}</div>
        </Card>
      )}
      <div className="grid-2">
        <Card title="Form fields">
          <dl className="kv small">
            {Object.entries(data.fields).map(([k, v]) => (
              <div key={k} style={{ display: "contents" }}>
                <dt>{humanize(k)}</dt>
                <dd className="row-between">{v || <span className="faint">Not set in candidate_profile.json</span>}{v && <CopyButton text={v} label="" />}</dd>
              </div>
            ))}
          </dl>
        </Card>
        <Card title="Suggested answers">
          <div className="stack-sm small">
            <div className="row-between"><span className="strong">Why this role?</span><CopyButton text={data.answers.why_this_role} label="" /></div>
            <p className="muted">{data.answers.why_this_role}</p>
            <hr className="divider" />
            {data.answers.relevant_projects.map((p) => (
              <div key={p.name}>
                <div className="strong">{p.name}</div>
                <p className="muted">{p.summary}</p>
                <ul style={{ margin: "4px 0 0", paddingLeft: 18 }}>{p.claims.map((c) => <li key={c}>{c}</li>)}</ul>
              </div>
            ))}
          </div>
        </Card>
      </div>
      <div><a className="btn btn-primary" href={data.job.apply_url} target="_blank" rel="noreferrer"><Icon name="external" /> Open application form</a></div>
    </div>
  );
}

function DomainRow({ job, onSaved }: { job: JobDetail; onSaved: () => void }) {
  const found = job.fit_rationale?.domain_found ?? null;
  const [value, setValue] = useState(job.company_domain ?? "");
  const { busy, run } = useAction();
  const guessed = found && found.domain === job.company_domain && found.source !== "you" && found.source !== "page";
  return (
    <div className="row" style={{ gap: 8, flexWrap: "wrap", marginBottom: 10 }}>
      <span className="small muted">Company website</span>
      <input className="input" style={{ maxWidth: 220 }} value={value} placeholder="acme.com" onChange={(e) => setValue(e.target.value)} />
      <button
        className="btn btn-sm"
        disabled={busy !== null || !value.trim() || value.trim() === job.company_domain || !job.company_id}
        onClick={() => void run("domain", () => post(`/api/companies/${job.company_id}/domain`, { domain: value.trim() }), "Website saved").then(onSaved)}
      >
        Save
      </button>
      {guessed && <Badge tone="warning" title={`found by ${found.source}`}>found automatically ({found.source}): check it</Badge>}
      {!job.company_domain && <span className="small faint">Without the website no one can be looked up.</span>}
    </div>
  );
}

function PeopleCard({ job, onChange }: { job: JobDetail; onChange: () => void }) {
  const people = job.people_found ?? [];
  const errors = job.enrichment_errors ?? [];
  const team = job.fit_rationale?.hiring_team ?? [];
  const { busy, run } = useAction();
  const findNow = () =>
    void run<FindPeopleResult>("find", () => post(`/api/jobs/${job.id}/find-people`), (r) =>
      r.people.length ? `Found ${r.people.length} people at ${r.company_domain}` : r.notes[0] || "No one found",
    ).then(onChange);
  return (
    <Card
      title={`People & emails found (${people.length})`}
      hint="From the job post, the hiring team on the page, GetProspect, Hunter.io, Apollo.io, or added by you"
      actions={
        <button className="btn btn-sm" disabled={busy !== null} onClick={findNow}>
          {busy === "find" ? <span className="spinner" /> : <Icon name="refresh" />} Find people now
        </button>
      }
    >
      <DomainRow job={job} onSaved={onChange} />
      {team.length > 0 && (
        <div className="small" style={{ marginBottom: 10 }}>
          <span className="muted">Hiring team shown on the job page: </span>
          {team.map((t, i) => (
            <span key={t.profile_url || t.name}>
              {i > 0 && ", "}
              {t.profile_url ? <a href={t.profile_url} target="_blank" rel="noreferrer">{t.name}</a> : t.name}
              {t.title ? <span className="faint"> ({t.title})</span> : null}
            </span>
          ))}
        </div>
      )}
      {people.length === 0 ? (
        <span className="small faint">No contacts found yet.</span>
      ) : (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr><th>Person</th><th>Role</th><th>Email</th><th>Status</th><th>Source</th></tr>
            </thead>
            <tbody>
              {people.map((p) => (
                <tr key={p.email}>
                  <td className="small strong">
                    {p.linkedin_url ? (
                      <a href={p.linkedin_url} target="_blank" rel="noreferrer">{p.full_name || "—"}</a>
                    ) : (
                      p.full_name || "—"
                    )}
                  </td>
                  <td className="small muted">{p.role_title || humanize(p.contact_type)}</td>
                  <td className="small">
                    <span className="row" style={{ gap: 6 }}>
                      <span className="mono">{p.email}</span>
                      <CopyButton text={p.email} label="" />
                    </span>
                  </td>
                  <td>
                    <Badge tone={p.verification_status === "verified" ? "good" : p.verification_status === "invalid" ? "critical" : "neutral"}>
                      {humanize(p.verification_status || "unverified")}
                    </Badge>
                  </td>
                  <td className="small muted">{humanize(p.source)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {errors.length > 0 && (
        <ul className="small muted" style={{ margin: "8px 0 0", paddingLeft: 18 }}>
          {errors.map((e, i) => <li key={i}>{e}</li>)}
        </ul>
      )}
    </Card>
  );
}

function Chips({ items, tone }: { items: string[]; tone?: "add" | "miss" }) {
  const style = tone === "miss" ? { background: "var(--warning-soft)", color: "var(--warning-text)" }
    : tone === "add" ? { background: "var(--accent-soft)", color: "var(--accent)" } : undefined;
  return <div className="chips">{items.map((t) => <span key={t} className="chip" style={style}>{t}</span>)}</div>;
}

function MatchSummary({ m, label }: { m: KeywordMatch; label: string }) {
  if (m.score == null) {
    return (
      <span className="small faint">
        {(m.jd_chars ?? 0) < 600
          ? "This job's description is only a short teaser, so there's nothing to match yet. Open the posting and click the JobPilot extension: it saves the full description."
          : "No skills or tools are named in this job description."}
      </span>
    );
  }
  return (
    <div className="stack-sm">
      <div className="row-between"><strong className="small">{label}</strong><Badge tone={m.score >= 70 ? "good" : m.score >= 45 ? "warning" : "critical"}>{m.score}%</Badge></div>
      <div className={`meter ${m.score < 45 ? "crit" : m.score < 70 ? "warn" : ""}`}><span style={{ width: `${m.score}%` }} /></div>
      {m.matched.length > 0 && <><span className="tiny faint">On the resume</span><Chips items={m.matched} /></>}
      {m.addable.length > 0 && <><span className="tiny faint">In your profile but not on this resume (tailoring can surface them)</span><Chips items={m.addable} tone="add" /></>}
      {m.missing.length > 0 && <><span className="tiny faint">You don&apos;t list these. Add them to your profile only if they&apos;re true; JobPilot never adds them for you.</span><Chips items={m.missing} tone="miss" /></>}
    </div>
  );
}

function ResumeTab({ jobId }: { jobId: number }) {
  const { data, error, loading, reload } = useApi<JobResume>(`/api/jobs/${jobId}/resume`);
  const [html, setHtml] = useState<string | null>(null);
  const [previewVer, setPreviewVer] = useState(0);
  const { busy, run } = useAction();

  useEffect(() => {
    let live = true;
    api<string>(`/api/jobs/${jobId}/resume.html`).then((h) => { if (live) setHtml(typeof h === "string" ? h : null); }).catch(() => { if (live) setHtml(null); });
    return () => { live = false; };
  }, [jobId, previewVer]);

  const tailor = async (useAi: boolean) => {
    const res = await run(useAi ? "ai" : "rules", () => post<JobResume>(`/api/jobs/${jobId}/resume`, { use_ai: useAi }), "Tailored resume ready: read it before you use it.");
    if (res) { reload(); setPreviewVer((v) => v + 1); }
  };

  const download = async () => {
    await run("pdf", async () => {
      const headers: Record<string, string> = {};
      const token = getToken();
      if (token) headers.Authorization = `Bearer ${token}`;
      const res = await fetch(`${getApiUrl()}/api/jobs/${jobId}/resume.pdf`, { headers, cache: "no-store" });
      if (!res.ok) throw new Error(`Download failed (${res.status})`);
      const name = (res.headers.get("content-disposition")?.match(/filename="?([^";]+)"?/) || [])[1] || "resume.pdf";
      const url = URL.createObjectURL(await res.blob());
      const a = document.createElement("a");
      a.href = url;
      a.download = name;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 5000);
    });
  };

  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (loading && !data) return <Loading rows={4} />;
  if (!data) return null;
  const t = data.tailored;

  return (
    <div className="grid-3">
      <div className="stack">
        <Card title="Keyword match" hint="Skills and tools this job asks for vs. what your resume shows">
          <div className="stack">
            <MatchSummary m={data.base_match} label="Your full profile" />
            {data.tailored_match && <MatchSummary m={data.tailored_match} label="Tailored resume" />}
          </div>
        </Card>
        <Card title={t ? "Tailored resume" : "Tailor your resume for this job"}
          hint={t ? `${t.content.tailored_by === "ai" ? "Re-worded by AI, fact-checked" : "Re-ordered without AI"}${t.created_at ? ` · ${fmtDate(t.created_at)}` : ""}` : "Uses only facts from your profile"}>
          <div className="stack-sm">
            <div className="row" style={{ gap: 6, flexWrap: "wrap" }}>
              <button className="btn btn-primary btn-sm" disabled={busy !== null} onClick={() => void tailor(true)}>
                {busy === "ai" ? <span className="spinner" /> : <Icon name="sparkle" />} {t ? "Re-tailor with AI" : "Tailor with AI"}
              </button>
              <button className="btn btn-sm" disabled={busy !== null} onClick={() => void tailor(false)}>
                {busy === "rules" ? <span className="spinner" /> : <Icon name="layers" />} Re-order only (no AI)
              </button>
              <button className="btn btn-sm" disabled={busy !== null} onClick={() => void download()}>
                {busy === "pdf" ? <span className="spinner" /> : <Icon name="doc" />} Download PDF
              </button>
            </div>
            {t && t.content.changes.length > 0 && (
              <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>{t.content.changes.map((c, i) => <li key={i}>{c}</li>)}</ul>
            )}
            {t && t.content.removed.length > 0 && (
              <details className="collapse">
                <summary className="small">Lines the fact check removed ({t.content.removed.length})</summary>
                <ul className="small muted" style={{ margin: "6px 0 0", paddingLeft: 18 }}>{t.content.removed.map((r, i) => <li key={i}>{r}</li>)}</ul>
              </details>
            )}
            <span className="tiny faint">
              The extension attaches {t ? "this tailored PDF" : "your base resume PDF"} when it fills this job&apos;s application form.
              To change a fact, edit your <Link href="/profile">profile</Link> and re-tailor.
            </span>
          </div>
        </Card>
      </div>
      <div className="span-2">
        <Card title={t ? "Preview: tailored resume" : "Preview: your resume from your profile"} pad={false}>
          {html ? (
            <iframe title="Resume preview" srcDoc={html} sandbox="" style={{ width: "100%", height: 900, border: 0, background: "#fff", borderRadius: 8 }} />
          ) : (
            <div style={{ padding: 16 }}><Loading rows={6} /></div>
          )}
        </Card>
      </div>
    </div>
  );
}

export default function JobDetailPage() {
  const { id } = useParams<{ id: string }>();
  const jobId = Number(id);
  const [tab, setTab] = useState<Tab>("overview");
  const { data: job, error, loading, reload } = useApi<JobDetail>(`/api/jobs/${jobId}`, { refreshOn: ["pipeline_", "approval_", "outreach_", "reply"] });
  const { busy, run } = useAction();
  useEffect(() => {
    if (window.location.hash === "#resume") setTab("resume");
  }, []);

  if (error) return <><PageHead title="Job" /><ErrorState error={error} onRetry={reload} /></>;
  if (loading && !job) return <Loading rows={6} height={28} />;
  if (!job) return null;

  const fit = job.fit_rationale?.jev_fit ?? null;

  return (
    <>
      <div style={{ marginBottom: 8 }}><Link href="/jobs" className="small"><Icon name="arrowLeft" className="" /> All jobs</Link></div>
      <PageHead
        title={job.title}
        sub={
          <span className="row">
            <span>{job.company}</span>
            {job.location && <span className="faint">· {job.location}</span>}
            <StatusBadge status={job.status} />
            <TierBadge tier={job.fit_tier} />
          </span>
        }
        actions={
          <>
            <a className="btn" href={job.source_url} target="_blank" rel="noreferrer"><Icon name="external" /> Posting</a>
            {!job.has_pipeline ? (
              <button className="btn btn-primary" disabled={busy !== null} onClick={() => void run("start", () => post(`/api/jobs/${jobId}/start`), "Pipeline started").then(() => setTimeout(reload, 800))}>
                {busy === "start" ? <span className="spinner" /> : <Icon name="play" />} Start pipeline
              </button>
            ) : (
              <button className="btn" title="Continue a pipeline that stopped on an error" disabled={busy !== null} onClick={() => void run("retry", () => post(`/api/jobs/${jobId}/retry`), "Retry queued")}>
                {busy === "retry" ? <span className="spinner" /> : <Icon name="refresh" />} Retry failed step
              </button>
            )}
          </>
        }
      />

      <Tabs
        tabs={[
          { id: "overview", label: "Overview" },
          { id: "pipeline", label: "Pipeline" },
          { id: "emails", label: "Emails", count: job.outreach.length },
          { id: "decisions", label: "Decisions", count: job.decisions.length },
          { id: "resume", label: "Resume" },
          { id: "autofill", label: "Apply (autofill)" },
        ]}
        value={tab}
        onChange={setTab}
      />

      {tab === "overview" && (
        <div className="grid-3">
          <div className="span-2">
            <Card title="Job description">
              <div className="pre" style={{ maxHeight: 560 }}>{job.jd_text}</div>
            </Card>
          </div>
          <div className="stack">
            <Card title="Details">
              <dl className="kv small">
                <dt>Source</dt><dd>{humanize(job.source)}</dd>
                <dt>Work mode</dt><dd>{humanize(job.remote_type)}</dd>
                <dt>Years asked</dt><dd>{job.min_years_required ?? "Not stated"}</dd>
                <dt>Posted</dt><dd>{fmtDate(job.posted_at, false)}</dd>
                <dt>Found</dt><dd>{fmtDate(job.created_at)}</dd>
                {job.company_domain && (<><dt>Domain</dt><dd>{job.company_domain}</dd></>)}
                {job.deterministic_reject_reason && (<><dt>Filtered</dt><dd>{job.deterministic_reject_reason}</dd></>)}
              </dl>
            </Card>
            <Card title="Tech stack detected">
              {job.tech_stack.length ? <div className="chips">{job.tech_stack.map((t) => <span key={t} className="chip">{t}</span>)}</div> : <span className="small faint">None detected</span>}
            </Card>
            {fit && (
              <Card title="Fit decision">
                <dl className="kv small">
                  <dt>Tier</dt><dd><TierBadge tier={fit.tier} /></dd>
                  <dt>Match</dt><dd>{pct(fit.match_probability)}</dd>
                  <dt>Escalated</dt><dd>{fit.escalate ? "Yes, low confidence" : "No"}</dd>
                  {fit.reason && (<><dt>Reason</dt><dd>{fit.reason}</dd></>)}
                </dl>
              </Card>
            )}
          </div>
          <div style={{ gridColumn: "1 / -1" }}>
            <PeopleCard job={job} onChange={reload} />
          </div>
        </div>
      )}

      {tab === "pipeline" && <Pipeline jobId={jobId} hasPipeline={job.has_pipeline} />}

      {tab === "resume" && <ResumeTab jobId={jobId} />}

      {tab === "emails" && (
        <div className="stack">
          <PeopleCard job={job} onChange={reload} />
          {job.outreach.length === 0 && job.draft_preview && (
            <Card
              title="Referral draft (awaiting recipient email)"
              hint="Drafted from the JD — add a contact email in the Queue to send or save as a Gmail draft"
              actions={<CopyButton text={`Subject: ${job.draft_preview.subject}\n\n${job.draft_preview.body}`} label="Draft" />}
            >
              <div className="stack-sm">
                <div className="strong">{job.draft_preview.subject}</div>
                <div className="prose small">{job.draft_preview.body}</div>
              </div>
            </Card>
          )}
          {job.outreach.length === 0 && !job.draft_preview ? <div className="card"><Empty icon="mail" title="No emails drafted yet" /></div> : job.outreach.map((o) => <Email key={o.id} o={o} />)}
          {job.approvals.length > 0 && (
            <Card title="Approvals for this job" pad={false}>
              <div className="table-wrap">
                <table className="table">
                  <thead><tr><th>Type</th><th>Status</th><th>Reason</th><th>Created</th><th>Decided</th></tr></thead>
                  <tbody>
                    {job.approvals.map((a) => (
                      <tr key={a.id}>
                        <td>{humanize(a.type)}</td>
                        <td><StatusBadge status={a.status} /></td>
                        <td className="small muted">{a.reason}</td>
                        <td className="small">{fmtDate(a.created_at)}</td>
                        <td className="small">{fmtDate(a.decided_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}
        </div>
      )}

      {tab === "decisions" && (
        <Card title="Decision log" hint="Every Jev / judge call: result, confidence vs threshold, model, latency" pad={false}>
          {job.decisions.length === 0 ? (
            <Empty icon="bolt" title="No decisions logged yet" />
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead><tr><th>Gate</th><th>Question</th><th>Result</th><th className="num">Confidence</th><th className="num">Threshold</th><th>Escalated</th><th>Model</th><th className="num">Latency</th></tr></thead>
                <tbody>
                  {job.decisions.map((d, i) => (
                    <tr key={i}>
                      <td>{humanize(d.gate)}</td>
                      <td className="small">{humanize(d.question)}</td>
                      <td className="small mono">{JSON.stringify(d.result)}</td>
                      <td className="num">{pct(d.confidence)}</td>
                      <td className="num faint">{pct(d.threshold)}</td>
                      <td>{d.escalated ? <Badge tone="warning" icon="alert">Yes</Badge> : <span className="faint">No</span>}</td>
                      <td className="small muted">{d.model_version}</td>
                      <td className="num small">{Math.round(d.latency_ms)} ms</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
      )}

      {tab === "autofill" && <AutofillView jobId={jobId} />}
    </>
  );
}
