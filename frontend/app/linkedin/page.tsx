"use client";

import { useSearchParams } from "next/navigation";
import { Suspense, useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, Empty, ErrorState, Loading, PageHead, Stat, Tabs } from "@/components/ui";
import { post } from "@/lib/api";
import { fmtDate, timeAgo } from "@/lib/format";
import type { LinkedInTask, LinkedInTaskList } from "@/lib/types";
import { useApi } from "@/lib/useApi";

type View = "todo" | "waiting" | "done" | "all";

const STATUS_LABEL: Record<string, { tone: "neutral" | "info" | "warning" | "good"; label: string }> = {
  suggested: { tone: "neutral", label: "Not contacted" },
  note_sent: { tone: "info", label: "Note sent" },
  connected: { tone: "warning", label: "Connected: message them" },
  messaged: { tone: "info", label: "Messaged" },
  replied: { tone: "good", label: "Replied" },
  skipped: { tone: "neutral", label: "Skipped" },
};

const firstName = (name: string | null) => (name || "").trim().split(/\s+/)[0] || "there";
const fill = (text: string, name: string | null) => text.split("{first_name}").join(firstName(name));

function CopyText({ label, text, max }: { label: string; text: string; max?: number }) {
  const [done, setDone] = useState(false);
  const over = max !== undefined && text.length > max;
  return (
    <div className="stack-sm">
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <b className="small">{label}</b>
        <span className={`small ${over ? "" : "faint"}`} style={over ? { color: "var(--critical, #a40e26)" } : undefined}>
          {text.length}{max ? ` / ${max}` : ""} chars
        </span>
        <button
          className="btn btn-sm"
          style={{ marginLeft: "auto" }}
          onClick={async () => {
            await navigator.clipboard.writeText(text);
            setDone(true);
            setTimeout(() => setDone(false), 1200);
          }}
        >
          <Icon name={done ? "check" : "copy"} /> {done ? "Copied" : "Copy"}
        </button>
      </div>
      <div className="small" style={{ whiteSpace: "pre-wrap", padding: "8px 10px", borderRadius: 8, background: "var(--surface-2, rgba(127,127,127,.08))" }}>
        {text}
      </div>
    </div>
  );
}

function TaskCard({ t, onChange }: { t: LinkedInTask; onChange: () => void }) {
  const { busy, run } = useAction();
  const [name, setName] = useState(t.person_name ?? "");
  const [profile, setProfile] = useState(t.profile_url ?? "");
  const update = (body: Record<string, unknown>, msg?: string) =>
    void run(String(body.status ?? "save"), () => post(`/api/linkedin/tasks/${t.id}`, body), msg).then(onChange);
  const save = () => update({ person_name: name, profile_url: profile }, "Saved");
  const s = STATUS_LABEL[t.status];
  const show = t.next.copy;

  return (
    <div className="card" style={{ padding: 14 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <b>{t.target_role}</b>
        <Badge tone={s.tone}>{s.label}</Badge>
        {t.due && <Badge tone="warning" icon="clock">Due</Badge>}
        <span className="small faint" style={{ marginLeft: "auto" }}>{t.next.action}</span>
      </div>
      {t.why && <div className="small muted" style={{ marginTop: 4 }}>{t.why}</div>}

      <div className="grid-2" style={{ marginTop: 10 }}>
        <label className="field">
          <span>Person&apos;s name</span>
          <input className="input" placeholder="After you pick someone" value={name} onChange={(e) => setName(e.target.value)} onBlur={() => name !== (t.person_name ?? "") && save()} />
        </label>
        <label className="field">
          <span>Profile URL (optional)</span>
          <input className="input" placeholder="https://www.linkedin.com/in/…" value={profile} onChange={(e) => setProfile(e.target.value)} onBlur={() => profile !== (t.profile_url ?? "") && save()} />
        </label>
      </div>

      <div className="stack-sm" style={{ marginTop: 10 }}>
        {(show === "connection_note" || t.status === "suggested") && (
          <CopyText label="Connection note" text={fill(t.connection_note, name)} max={t.note_max_chars} />
        )}
        {show === "message_after_accept" && <CopyText label="Message (after they accept)" text={fill(t.message_after_accept, name)} />}
        {show === "followup_message" && <CopyText label="Follow-up" text={fill(t.followup_message, name)} />}
      </div>

      <div style={{ display: "flex", gap: 6, flexWrap: "wrap", marginTop: 10 }}>
        {t.status === "suggested" && (
          <>
            <a className="btn btn-sm btn-primary" href={t.search_url} target="_blank" rel="noopener noreferrer">
              <Icon name="search" /> Find people on LinkedIn
            </a>
            {t.profile_url && (
              <a className="btn btn-sm" href={t.profile_url} target="_blank" rel="noopener noreferrer"><Icon name="external" /> Open profile</a>
            )}
            <button className="btn btn-sm" disabled={busy !== null} onClick={() => update({ status: "note_sent", person_name: name, profile_url: profile }, "Recorded. JobPilot will remind you in 7 days.")}>
              <Icon name="check" /> I sent the note
            </button>
          </>
        )}
        {t.status === "note_sent" && (
          <button className="btn btn-sm btn-primary" disabled={busy !== null} onClick={() => update({ status: "connected" })}>
            <Icon name="check" /> They accepted
          </button>
        )}
        {t.status === "connected" && (
          <button className="btn btn-sm btn-primary" disabled={busy !== null} onClick={() => update({ status: "messaged" }, "Recorded. Follow-up reminder set.")}>
            <Icon name="send" /> I sent the message
          </button>
        )}
        {t.status === "messaged" && !t.followup_sent_at && t.due && (
          <button className="btn btn-sm btn-primary" disabled={busy !== null} onClick={() => update({ status: "followup_sent" })}>
            <Icon name="send" /> I sent the follow-up
          </button>
        )}
        {["note_sent", "connected", "messaged"].includes(t.status) && (
          <button className="btn btn-sm" disabled={busy !== null} onClick={() => update({ status: "replied" }, "Nice! Marked as replied.")}>
            <Icon name="reply" /> They replied
          </button>
        )}
        {t.status !== "skipped" && t.status !== "replied" && (
          <button className="btn btn-sm btn-ghost" disabled={busy !== null} onClick={() => update({ status: "skipped" })}><Icon name="x" /> Skip</button>
        )}
        {(t.status === "skipped" || t.status === "replied") && (
          <button className="btn btn-sm btn-ghost" disabled={busy !== null} onClick={() => update({ status: "suggested" })}><Icon name="reply" /> Reset</button>
        )}
        <span className="small faint" style={{ marginLeft: "auto", alignSelf: "center" }}>
          {t.note_sent_at && `Note ${timeAgo(t.note_sent_at)}`}
          {t.messaged_at && ` · Message ${timeAgo(t.messaged_at)}`}
          {t.remind_at && !t.due && ` · Reminder ${fmtDate(t.remind_at, false)}`}
        </span>
      </div>
    </div>
  );
}

function LinkedInInner() {
  const params = useSearchParams();
  const jobFilter = params.get("job");
  const [view, setView] = useState<View>(jobFilter ? "all" : "todo");
  const qs = new URLSearchParams({ view });
  if (jobFilter) qs.set("job_id", jobFilter);
  const { data, error, loading, reload } = useApi<LinkedInTaskList>(`/api/linkedin/tasks?${qs}`, { refreshOn: ["linkedin_"] });
  const { busy, run } = useAction();
  const { data: today } = useApi<{ limit: number; used: number; left: number; resets_at: string }>("/api/linkedin/today", { refreshOn: ["linkedin_"] });

  const groups = new Map<number, { job: LinkedInTask["job"]; tasks: LinkedInTask[] }>();
  for (const t of data?.items ?? []) {
    if (!groups.has(t.job.id)) groups.set(t.job.id, { job: t.job, tasks: [] });
    groups.get(t.job.id)!.tasks.push(t);
  }

  return (
    <>
      <PageHead
        title="LinkedIn outreach"
        sub="JobPilot picks who to contact and writes the note; you open LinkedIn, paste and send."
        actions={<button className="btn" onClick={() => void reload()} disabled={loading}><Icon name="refresh" /> Refresh</button>}
      />
      <Banner tone="info" title="You send every message">
        JobPilot never logs in to or automates LinkedIn (that gets accounts restricted). Open the person&apos;s profile, click Message
        (or Connect → Add a note), then click <b>Fill</b> in the extension&apos;s LinkedIn tab: it types the draft and you press Send.
        Or copy the text here and paste it. Free accounts can send only a few invitation notes per month, so start with the engineering manager.
      </Banner>
      {data && (
        <div className="grid-4" style={{ margin: "12px 0" }}>
          <Stat label="Sent today" value={today ? today.used : "—"} of={today ? today.limit : undefined}
            meter={today ? Math.min(1, today.used / Math.max(1, today.limit)) : undefined}
            foot={today ? (today.left > 0 ? `${today.left} left today (LINKEDIN_DAILY_LIMIT); resets at midnight` : "Today's limit is used; resets at midnight") : undefined} />
          <Stat label="Notes sent (7 days)" value={data.stats.notes_sent_7d} foot="LinkedIn caps weekly invitations; keep it modest" />
          <Stat label="Notes sent (30 days)" value={data.stats.notes_sent_30d} />
          <Stat label="Replies" value={data.stats.replies} />
        </div>
      )}
      <div className="toolbar">
        <Tabs<View>
          tabs={[
            { id: "todo", label: "To do" },
            { id: "waiting", label: "Waiting" },
            { id: "done", label: "Done" },
            { id: "all", label: "All" },
          ]}
          value={view}
          onChange={setView}
        />
        {jobFilter && (
          <button className="btn btn-sm" disabled={busy !== null}
            onClick={() => void run("regen", () => post(`/api/linkedin/jobs/${jobFilter}/draft`, { regenerate: true }), "Drafts rewritten").then(() => reload())}>
            {busy === "regen" ? <span className="spinner" /> : <Icon name="wand" />} Rewrite unsent drafts
          </button>
        )}
      </div>
      {error && <ErrorState error={error} onRetry={reload} />}
      {loading && !data && <Card><Loading rows={5} /></Card>}
      {data && groups.size === 0 && (
        <Card>
          <Empty icon="user" title={view === "todo" ? "Nothing to send right now" : "Nothing here"}>
            Open <b>Apply</b> and click <b>LinkedIn</b> on a job to get people to contact and drafted messages.
          </Empty>
        </Card>
      )}
      <div className="stack-sm">
        {[...groups.values()].map(({ job, tasks }) => (
          <Card key={job.id} title={`${job.title} · ${job.company}`} hint={job.location ?? undefined}>
            <div className="stack-sm">
              {tasks.map((t) => <TaskCard key={t.id} t={t} onChange={() => void reload()} />)}
            </div>
          </Card>
        ))}
      </div>
    </>
  );
}

export default function LinkedInPage() {
  return (
    <Suspense fallback={<Loading rows={4} />}>
      <LinkedInInner />
    </Suspense>
  );
}
