"use client";

// Profile & resume: upload a resume, review what was read, edit, save. Everything saved here is treated as
// true: outreach emails and tailored resumes may only claim what is on this page.

import { useEffect, useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, ErrorState, Loading, PageHead } from "@/components/ui";
import { api } from "@/lib/api";
import { timeAgo } from "@/lib/format";
import type { CandidateProfileDoc, EducationEntry, EvidenceEntry, ProfileResponse, ResumeUploadResult, WorkEntry } from "@/lib/types";
import { useApi } from "@/lib/useApi";

const splitList = (text: string, sep: "lines" | "comma") =>
  (sep === "lines" ? text.split("\n") : text.split(/[,\n]/)).map((s) => s.trim()).filter(Boolean);
const joinList = (items: string[] | undefined, sep: "lines" | "comma") => (items ?? []).join(sep === "lines" ? "\n" : ", ");
const slugify = (s: string) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "").slice(0, 60) || "project";

/** A list edited as text; committed on blur so typing commas / new lines isn't fought. */
function ListField({ label, value, onChange, sep = "comma", rows = 2, placeholder, hint }: {
  label: string; value: string[] | undefined; onChange: (v: string[]) => void; sep?: "lines" | "comma"; rows?: number; placeholder?: string; hint?: string;
}) {
  const [text, setText] = useState(joinList(value, sep));
  return (
    <label className="field">
      <span>{label}{hint && <span className="faint" style={{ fontWeight: 400 }}> · {hint}</span>}</span>
      <textarea className="input" rows={rows} placeholder={placeholder} value={text}
        onChange={(e) => setText(e.target.value)} onBlur={() => onChange(splitList(text, sep))} />
    </label>
  );
}

function TextField({ label, value, onChange, placeholder, type = "text" }: {
  label: string; value: string | number | undefined; onChange: (v: string) => void; placeholder?: string; type?: string;
}) {
  return (
    <label className="field">
      <span>{label}</span>
      <input className="input" type={type} placeholder={placeholder} value={value ?? ""} onChange={(e) => onChange(e.target.value)} />
    </label>
  );
}

const EMPTY_JOB: WorkEntry = { company: "", title: "", location: "", start: "", end: "", bullets: [], tech_stack: [] };
const EMPTY_EDU: EducationEntry = { school: "", degree: "", field: "", start: "", end: "", score: "" };

export default function ProfilePage() {
  const { data, error, loading, reload } = useApi<ProfileResponse>("/api/profile");
  const [draft, setDraft] = useState<CandidateProfileDoc | null>(null);
  const [ver, setVer] = useState(0); // bumps to re-initialise text fields after load / upload
  const [dirty, setDirty] = useState(false);
  const [upload, setUpload] = useState<ResumeUploadResult | null>(null);
  const [file, setFile] = useState<File | null>(null);
  const [useForApps, setUseForApps] = useState(true);
  const { busy, run } = useAction();

  useEffect(() => {
    if (data && !dirty) {
      setDraft(structuredClone(data.profile));
      setVer((v) => v + 1);
    }
  }, [data, dirty]);

  const edit = (fn: (p: CandidateProfileDoc) => void) => {
    setDraft((cur) => {
      if (!cur) return cur;
      const next = structuredClone(cur);
      fn(next);
      return next;
    });
    setDirty(true);
  };

  const readResume = async () => {
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    form.append("use_for_applications", String(useForApps));
    const res = await run("upload", () => api<ResumeUploadResult>("/api/profile/resume", { method: "POST", body: form }));
    if (res) {
      setUpload(res);
      setDraft(structuredClone(res.proposed));
      setVer((v) => v + 1);
      setDirty(true);
    }
  };

  const save = async () => {
    if (!draft) return;
    const res = await run("save", () => api<ProfileResponse>("/api/profile", { method: "PUT", json: { profile: draft } }), "Profile saved. The old version was backed up.");
    if (res) {
      setDirty(false);
      setUpload(null);
      reload();
    }
  };

  const discard = () => {
    setDirty(false);
    setUpload(null);
    if (data) {
      setDraft(structuredClone(data.profile));
      setVer((v) => v + 1);
    }
  };

  if (error) return <ErrorState error={error} onRetry={reload} />;
  if (loading && !data) return <Loading rows={8} />;
  if (!data || !draft) return null;

  const p = draft;
  const saveBar = (
    <div className="row" style={{ gap: 8 }}>
      {dirty && <Badge tone="warning" icon="alert">Unsaved changes</Badge>}
      <button className="btn btn-ghost" disabled={!dirty || busy !== null} onClick={discard}>Discard</button>
      <button className="btn btn-primary" disabled={!dirty || busy !== null} onClick={() => void save()}>
        {busy === "save" ? <span className="spinner" /> : <Icon name="check" />} Save profile
      </button>
    </div>
  );

  return (
    <>
      <PageHead
        title="Profile & resume"
        sub="Upload your resume and JobPilot fills this in. Everything saved here is treated as true: emails and tailored resumes may only claim what's on this page."
        actions={saveBar}
      />

      <div className="grid-2" style={{ marginBottom: 16 }}>
        <Card title={`Profile ${data.complete_pct}% complete`} hint="What JobPilot needs to write emails and resumes for you">
          <div className="meter" style={{ marginBottom: 10 }}><span style={{ width: `${data.complete_pct}%` }} /></div>
          <ul className="stack-sm" style={{ listStyle: "none", padding: 0, margin: 0 }}>
            {data.checklist.map((c) => (
              <li key={c.key} className="row small" style={{ gap: 8, alignItems: "flex-start" }}>
                <Icon name={c.done ? "check" : "alert"} />
                <span><strong>{c.label}</strong>{!c.done && <span className="muted"> · {c.hint}</span>}</span>
              </li>
            ))}
          </ul>
        </Card>

        <Card title="Upload your resume" hint="PDF, Word (.docx) or text. Read by AI, then shown below for you to check.">
          <div className="stack-sm">
            <input className="input" type="file" accept=".pdf,.docx,.txt,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document,text/plain"
              onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
            <label className="row small" style={{ gap: 6 }}>
              <input type="checkbox" checked={useForApps} onChange={(e) => setUseForApps(e.target.checked)} />
              Also use this PDF when the extension fills application forms
            </label>
            <div className="row" style={{ gap: 8 }}>
              <button className="btn btn-primary" disabled={!file || busy !== null} onClick={() => void readResume()}>
                {busy === "upload" ? <span className="spinner" /> : <Icon name="sparkle" />} Read resume
              </button>
              <span className="small faint">
                {data.resume_file.exists
                  ? <>Resume for forms: <strong>{data.resume_file.name}</strong>{data.resume_file.updated_at && ` · updated ${timeAgo(data.resume_file.updated_at)}`}</>
                  : "No resume PDF for application forms yet."}
              </span>
            </div>
            <span className="tiny faint">Reading takes up to a minute. Nothing is saved to your profile until you press Save profile.</span>
          </div>
        </Card>
      </div>

      {upload && (
        <div style={{ marginBottom: 16 }}>
          <Banner tone={upload.warnings.length ? "warning" : "info"} title={`Resume read ${upload.parsed_by === "ai" ? "by AI" : "with simple rules"}: review below, then Save profile`}>
            <ul className="small" style={{ margin: "4px 0 0", paddingLeft: 18 }}>
              {[...upload.warnings, ...upload.notes].map((n, i) => <li key={i}>{n}</li>)}
              {upload.file.used_for_applications && <li>This PDF is now the resume the extension attaches to application forms.</li>}
            </ul>
          </Banner>
        </div>
      )}

      <div className="stack" key={ver}>
        <Card title="About you">
          <div className="grid-3">
            <TextField label="Full name" value={p.identity.full_name} onChange={(v) => edit((d) => { d.identity.full_name = v; d.identity.first_name = v.split(" ")[0] || ""; })} />
            <TextField label="Email" type="email" value={p.identity.email} onChange={(v) => edit((d) => { d.identity.email = v; })} />
            <TextField label="Phone" value={p.identity.phone} onChange={(v) => edit((d) => { d.identity.phone = v; })} />
            <TextField label="LinkedIn URL" value={p.identity.linkedin_url} onChange={(v) => edit((d) => { d.identity.linkedin_url = v; })} />
            <TextField label="GitHub URL" value={p.identity.github_url} onChange={(v) => edit((d) => { d.identity.github_url = v; })} />
            <TextField label="Portfolio URL" value={p.identity.portfolio_url} onChange={(v) => edit((d) => { d.identity.portfolio_url = v; })} />
            <TextField label="Headline" placeholder="Full Stack & AI Developer" value={p.headline} onChange={(v) => edit((d) => { d.headline = v; })} />
            <TextField label="Current location" value={p.location?.current as string | undefined} onChange={(v) => edit((d) => { d.location = { ...d.location, current: v }; })} />
            <label className="field">
              <span>Years of experience</span>
              <input className="input" type="number" min={0} max={50} value={data.years_from_config ?? p.years_experience}
                disabled={data.years_from_config != null}
                onChange={(e) => edit((d) => { d.years_experience = Math.max(0, Number(e.target.value) || 0); })} />
              {data.years_from_config != null && <span className="tiny faint">Counted from CAREER_START_DATE in .env (adds a year each year).</span>}
            </label>
          </div>
          <div style={{ marginTop: 12 }}>
            <label className="field">
              <span>Summary <span className="faint" style={{ fontWeight: 400 }}>· 2-3 sentences, shown at the top of your resume</span></span>
              <textarea className="input" rows={3} value={p.summary ?? ""} onChange={(e) => edit((d) => { d.summary = e.target.value; })} />
            </label>
          </div>
          <div style={{ marginTop: 12 }}>
            <ListField label="Roles you're targeting" sep="lines" rows={3} hint="one per line" value={p.target_roles}
              onChange={(v) => edit((d) => { d.target_roles = v; })} />
          </div>
        </Card>

        <Card title="Skills" hint="Grouped as on your resume. Comma-separated. These drive the match score."
          actions={<button className="btn btn-sm" onClick={() => edit((d) => { d.skills = { ...d.skills, [`group_${Object.keys(d.skills).length + 1}`]: [] }; })}><Icon name="plus" /> Group</button>}>
          <div className="grid-2">
            {Object.entries(p.skills).map(([key, items]) => (
              <div key={key} className="row" style={{ gap: 6, alignItems: "flex-end" }}>
                <div style={{ flex: 1 }}>
                  <ListField label={key.replace(/_/g, " ")} value={items} onChange={(v) => edit((d) => { d.skills[key] = v; })} />
                </div>
                <button className="btn btn-sm btn-ghost" title="Remove group" onClick={() => edit((d) => { delete d.skills[key]; })}><Icon name="x" /></button>
              </div>
            ))}
          </div>
        </Card>

        <Card title="Work experience" hint="Most recent first. Bullets are your own words: tailored resumes re-word them but never add facts."
          actions={<button className="btn btn-sm" onClick={() => edit((d) => { d.experience = [{ ...EMPTY_JOB }, ...(d.experience ?? [])]; })}><Icon name="plus" /> Role</button>}>
          {(p.experience ?? []).length === 0 && <p className="small muted">No work experience yet. Upload your resume or add a role.</p>}
          <div className="stack">
            {(p.experience ?? []).map((w, i) => (
              <div key={i} className="card card-pad stack-sm" style={{ boxShadow: "none" }}>
                <div className="grid-3">
                  <TextField label="Title" value={w.title} onChange={(v) => edit((d) => { d.experience![i].title = v; })} />
                  <TextField label="Company" value={w.company} onChange={(v) => edit((d) => { d.experience![i].company = v; })} />
                  <TextField label="Location" value={w.location} onChange={(v) => edit((d) => { d.experience![i].location = v; })} />
                  <TextField label="Start" placeholder="Jan 2024" value={w.start} onChange={(v) => edit((d) => { d.experience![i].start = v; })} />
                  <TextField label="End" placeholder="Present" value={w.end} onChange={(v) => edit((d) => { d.experience![i].end = v; })} />
                  <ListField label="Tools used" value={w.tech_stack} onChange={(v) => edit((d) => { d.experience![i].tech_stack = v; })} />
                </div>
                <ListField label="What you did" sep="lines" rows={4} hint="one bullet per line, with real numbers only" value={w.bullets}
                  onChange={(v) => edit((d) => { d.experience![i].bullets = v; })} />
                <div><button className="btn btn-sm btn-ghost" onClick={() => edit((d) => { d.experience!.splice(i, 1); })}><Icon name="x" /> Remove role</button></div>
              </div>
            ))}
          </div>
        </Card>

        <Card title="Projects" hint="The facts listed here are the only claims emails and resumes may make about each project."
          actions={<button className="btn btn-sm" onClick={() => edit((d) => { d.evidence_bank = [...d.evidence_bank, { slug: `project-${d.evidence_bank.length + 1}`, name: "", summary: "", tech_stack: [], problem_domains: [], verified_claims: [] }]; })}><Icon name="plus" /> Project</button>}>
          <div className="stack">
            {p.evidence_bank.map((e: EvidenceEntry, i) => (
              <div key={e.slug + i} className="card card-pad stack-sm" style={{ boxShadow: "none" }}>
                <div className="grid-2">
                  <TextField label="Name" value={e.name} onChange={(v) => edit((d) => {
                    const item = d.evidence_bank[i];
                    if (/^project-\d+$/.test(item.slug)) item.slug = slugify(v);
                    item.name = v;
                  })} />
                  <ListField label="Tools" value={e.tech_stack} onChange={(v) => edit((d) => { d.evidence_bank[i].tech_stack = v; })} />
                </div>
                <TextField label="One-line summary" value={e.summary} onChange={(v) => edit((d) => { d.evidence_bank[i].summary = v; })} />
                <ListField label="Facts JobPilot may claim" sep="lines" rows={3} hint="one per line; only things you can back up" value={e.verified_claims}
                  onChange={(v) => edit((d) => { d.evidence_bank[i].verified_claims = v; })} />
                <ListField label="Problem areas" hint="e.g. RAG, payments, computer vision" value={e.problem_domains}
                  onChange={(v) => edit((d) => { d.evidence_bank[i].problem_domains = v; })} />
                <div><button className="btn btn-sm btn-ghost" disabled={p.evidence_bank.length <= 1} onClick={() => edit((d) => { d.evidence_bank.splice(i, 1); })}><Icon name="x" /> Remove project</button></div>
              </div>
            ))}
          </div>
        </Card>

        <div className="grid-2">
          <Card title="Education" actions={<button className="btn btn-sm" onClick={() => edit((d) => { d.education = [...(d.education ?? []), { ...EMPTY_EDU }]; })}><Icon name="plus" /> Add</button>}>
            {(p.education ?? []).length === 0 && <p className="small muted">No education yet.</p>}
            <div className="stack">
              {(p.education ?? []).map((ed, i) => (
                <div key={i} className="stack-sm">
                  <div className="grid-2">
                    <TextField label="School / university" value={ed.school} onChange={(v) => edit((d) => { d.education![i].school = v; })} />
                    <TextField label="Degree" placeholder="B.Tech" value={ed.degree} onChange={(v) => edit((d) => { d.education![i].degree = v; })} />
                    <TextField label="Field" placeholder="Computer Science" value={ed.field} onChange={(v) => edit((d) => { d.education![i].field = v; })} />
                    <TextField label="Score" placeholder="8.1 CGPA" value={ed.score} onChange={(v) => edit((d) => { d.education![i].score = v; })} />
                    <TextField label="Start" value={ed.start} onChange={(v) => edit((d) => { d.education![i].start = v; })} />
                    <TextField label="End" value={ed.end} onChange={(v) => edit((d) => { d.education![i].end = v; })} />
                  </div>
                  <div><button className="btn btn-sm btn-ghost" onClick={() => edit((d) => { d.education!.splice(i, 1); })}><Icon name="x" /> Remove</button></div>
                </div>
              ))}
            </div>
          </Card>
          <Card title="Certifications">
            <ListField label="One per line" sep="lines" rows={5} value={p.certifications} onChange={(v) => edit((d) => { d.certifications = v; })} />
          </Card>
        </div>

        <div className="row-between">
          <span className="small faint">Saving keeps a backup of the previous profile in data/profile_backups.</span>
          {saveBar}
        </div>
      </div>
    </>
  );
}
