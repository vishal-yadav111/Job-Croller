const DEFAULT_CONFIG = {
  apiUrl: "http://localhost:8000",
  dashUrl: "http://localhost:3000",
  token: "",
};

let config = { ...DEFAULT_CONFIG };
let activeJobId = null;
let activeApplyUrl = "";
let activeVerdict = "APPLY";
let activeMeta = { hires_in: "", relocation: "", visa_sponsorship: "", salary: "", posted: "" };
let evalTimer = null;
let pollTimer = null;
let latestReferral = null;
let shortlistFilter = "awaiting";
let activeCapture = { id: null, company_linkedin_url: "", hiring_team: [] };
let resumeLoadedFor = null;

const $ = (id) => document.getElementById(id);

function showToast(kind, message) {
  const el = $("toast");
  el.className = `toast ${kind}`;
  el.textContent = message;
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.add("hidden"), 4500);
}

async function loadConfig() {
  const stored = await chrome.storage.local.get(["apiUrl", "dashUrl", "token"]);
  config = {
    apiUrl: (stored.apiUrl || DEFAULT_CONFIG.apiUrl).replace(/\/+$/, ""),
    dashUrl: (stored.dashUrl || DEFAULT_CONFIG.dashUrl).replace(/\/+$/, ""),
    token: stored.token || "",
  };
  $("s-api-url").value = config.apiUrl;
  $("s-dash-url").value = config.dashUrl;
  $("s-token").value = config.token;
}

async function api(path, init = {}) {
  const headers = new Headers(init.headers || {});
  if (config.token) headers.set("Authorization", `Bearer ${config.token}`);
  let body = init.body;
  if (init.json !== undefined) {
    headers.set("Content-Type", "application/json");
    body = JSON.stringify(init.json);
  }
  const resp = await fetch(`${config.apiUrl}${path}`, { ...init, headers, body, cache: "no-store" });
  const text = await resp.text();
  let parsed = null;
  try { parsed = text ? JSON.parse(text) : null; } catch { parsed = text; }
  if (!resp.ok) {
    const detail = (parsed && parsed.detail) || `${resp.status} ${resp.statusText}`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return parsed;
}

async function apiBlob(path) {
  const headers = new Headers();
  if (config.token) headers.set("Authorization", `Bearer ${config.token}`);
  const resp = await fetch(`${config.apiUrl}${path}`, { headers, cache: "no-store" });
  if (!resp.ok) {
    let detail = `${resp.status} ${resp.statusText}`;
    try { detail = (await resp.json()).detail || detail; } catch { /* not JSON */ }
    throw new Error(detail);
  }
  const disposition = resp.headers.get("content-disposition") || "";
  const name = (disposition.match(/filename="?([^";]+)"?/) || [])[1] || "resume.pdf";
  return { blob: await resp.blob(), name };
}

function blobToBase64(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(",")[1] || "");
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(blob);
  });
}

// ---- Resume match (any page, nothing saved) -------------------------------------------------
function chip(text, cls) {
  const el = document.createElement("span");
  el.className = `chip ${cls || ""}`;
  el.textContent = text;
  return el;
}

function renderMatch(m) {
  const box = $("dec-match");
  if (!m || m.score == null) {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const badge = $("match-score");
  badge.textContent = `${m.score}%`;
  badge.className = "badge " + (m.score >= 70 ? "good" : m.score >= 45 ? "warn" : "bad");
  $("match-bar").style.width = `${m.score}%`;
  const missing = $("match-missing");
  missing.innerHTML = "";
  if (m.addable?.length) {
    missing.append(document.createTextNode("In your profile, not on the resume: "));
    m.addable.slice(0, 6).forEach((t) => missing.append(chip(t, "add")));
    missing.append(document.createElement("br"));
  }
  if (m.missing?.length) {
    missing.append(document.createTextNode("You don't list: "));
    m.missing.slice(0, 8).forEach((t) => missing.append(chip(t, "miss")));
  } else {
    missing.append(document.createTextNode(`Covers ${m.matched.length} of ${m.wanted.length} keywords.`));
  }
}

async function loadMatch(title, jd) {
  if (jd.length < 50) return renderMatch(null);
  try {
    renderMatch(await api("/api/match", { method: "POST", json: { title, jd_text: jd } }));
  } catch {
    renderMatch(null);
  }
}

// ---- Tailored resume for the saved job --------------------------------------------------------
function renderResume(data) {
  const t = data?.tailored;
  const badge = $("resume-badge");
  const status = $("resume-status");
  const changes = $("resume-changes");
  changes.innerHTML = "";
  $("link-resume").href = `${config.dashUrl}/jobs/${activeJobId}#resume`;
  const before = data?.base_match?.score;
  if (!t) {
    badge.textContent = "not tailored";
    badge.className = "badge muted";
    $("btn-tailor").textContent = "Tailor resume";
    status.textContent = (before != null ? `Your profile covers ${before}% of this job's keywords. ` : "") +
      "Tailoring re-orders and re-words your own facts for this job; it never adds skills or numbers you don't have.";
    changes.classList.add("hidden");
    return;
  }
  const after = data.tailored_match?.score ?? t.match_after;
  badge.textContent = after != null ? `${after}% match` : "tailored";
  badge.className = "badge good";
  $("btn-tailor").textContent = "Re-tailor";
  status.textContent = `Tailored ${t.content.tailored_by === "ai" ? "by AI (fact-checked)" : "without AI (re-ordered only)"}` +
    (before != null && after != null ? ` · keywords ${before}% → ${after}%` : "") +
    " · autofill attaches this PDF.";
  for (const c of (t.content.changes || []).slice(0, 4)) {
    const li = document.createElement("li");
    li.textContent = c;
    changes.append(li);
  }
  changes.classList.toggle("hidden", !changes.children.length);
}

async function loadResume(jobId) {
  if (!jobId) return;
  try {
    renderResume(await api(`/api/jobs/${jobId}/resume`));
    resumeLoadedFor = jobId;
  } catch {
    /* resume box keeps its default text */
  }
}

async function tailorResume() {
  if (!activeJobId) return showToast("bad", "Save the job first.");
  const btn = $("btn-tailor");
  btn.disabled = true;
  btn.textContent = "Tailoring…";
  try {
    renderResume(await api(`/api/jobs/${activeJobId}/resume`, { method: "POST", json: { use_ai: true } }));
    showToast("good", "Tailored resume ready. Check it before you use it.");
  } catch (err) {
    showToast("bad", `Tailoring failed: ${err.message}`);
  } finally {
    btn.disabled = false;
    if (btn.textContent === "Tailoring…") btn.textContent = "Tailor resume";
  }
}

async function downloadResume() {
  if (!activeJobId) return showToast("bad", "Save the job first.");
  try {
    const { blob, name } = await apiBlob(`/api/jobs/${activeJobId}/resume.pdf`);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (err) {
    showToast("bad", `Download failed: ${err.message}`);
  }
}

// ---- LinkedIn assist: fill the box YOU opened; YOU press Send. Daily limit set on the server. ----
const LI_KIND = { connection_note: "Connection note", message_after_accept: "Message (after they accepted)", followup_message: "Follow-up" };

function renderLiToday(t) {
  const badge = $("li-count");
  badge.textContent = `${t.used} of ${t.limit} sent today`;
  badge.className = "badge " + (t.left === 0 ? "bad" : t.left <= 2 ? "warn" : "good");
  $("li-bar").style.width = `${Math.min(100, Math.round((100 * t.used) / Math.max(1, t.limit)))}%`;
}

async function loadLinkedIn() {
  $("link-li-dash").href = `${config.dashUrl}/linkedin`;
  const list = $("li-list");
  list.innerHTML = "";
  let data;
  try {
    data = await api("/api/linkedin/today");
  } catch (err) {
    list.textContent = `Couldn't load: ${err.message}`;
    return;
  }
  renderLiToday(data);
  if (data.left === 0) {
    const done = document.createElement("div");
    done.className = "subbox tiny";
    done.textContent = `Today's limit (${data.limit}) is used. It resets at midnight. Sending more makes LinkedIn more likely to restrict your account.`;
    list.append(done);
  }
  if (!data.items.length) {
    const empty = document.createElement("div");
    empty.className = "tiny muted";
    empty.textContent = "Nothing to send. Draft LinkedIn messages for a job on the dashboard (LinkedIn outreach) first.";
    list.append(empty);
    return;
  }
  for (const item of data.items) list.append(liItem(item, data.left));
}

function liItem(item, left) {
  const box = document.createElement("div");
  box.className = "job-item";
  const head = document.createElement("div");
  head.className = "small";
  head.innerHTML = "";
  const strong = document.createElement("strong");
  strong.textContent = item.person_name || item.target_role;
  head.append(strong, document.createTextNode(` · ${item.job.company}`));
  const meta = document.createElement("div");
  meta.className = "tiny muted";
  meta.textContent = `${LI_KIND[item.next.copy] || item.next.copy} · ${item.job.title}`;
  const name = document.createElement("input");
  name.className = "li-name";
  name.placeholder = "Their first name (read from the page if empty)";
  name.value = (item.person_name || "").split(" ")[0] || "";
  const preview = document.createElement("pre");
  preview.className = "preview";
  preview.textContent = item[item.next.copy] || "";
  const row = document.createElement("div");
  row.className = "btn-row wrap";
  const fill = document.createElement("button");
  fill.className = "btn btn-xs btn-primary";
  fill.textContent = "Fill";
  fill.disabled = left === 0;
  const sent = document.createElement("button");
  sent.className = "btn btn-xs hidden";
  sent.textContent = "I sent it";
  const notSent = document.createElement("button");
  notSent.className = "btn btn-xs hidden";
  notSent.textContent = "Didn't send";
  const search = document.createElement("a");
  search.className = "btn btn-xs";
  search.target = "_blank";
  search.rel = "noreferrer";
  search.textContent = item.profile_url ? "Open profile" : "Find person";
  search.href = item.profile_url || item.search_url;
  const skip = document.createElement("button");
  skip.className = "btn btn-xs";
  skip.textContent = "Skip";
  row.append(fill, sent, notSent, search, skip);
  box.append(head, meta, name, preview, row);

  let filled = null;
  fill.addEventListener("click", async () => {
    const tab = await activeTab();
    if (!tab?.id || !/^https:\/\/([a-z]+\.)?linkedin\.com\//i.test(tab.url || "")) {
      return showToast("bad", "Open the person's LinkedIn profile in this tab and click Message (or Connect → Add a note) first.");
    }
    try {
      const profileUrl = /linkedin\.com\/in\//i.test(tab.url) ? tab.url.split("?")[0] : null;
      filled = await api(`/api/linkedin/tasks/${item.id}/fill`, { method: "POST", json: { first_name: name.value.trim() || null, profile_url: profileUrl } });
      await chrome.scripting.executeScript({
        target: { tabId: tab.id },
        func: (data) => { window.__JOBPILOT_LI_FILL__ = data; },
        args: [{ text: filled.text, kind: filled.kind, firstName: name.value.trim(), maxChars: filled.max_chars }],
      });
      const [res] = await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: ["content/linkedin_fill.js"] });
      const out = res?.result || {};
      if (!out.ok) return showToast("bad", out.reason || "Couldn't fill the box.");
      if (out.usedName && !name.value) name.value = out.usedName;
      showToast("good", "Filled. Read it, press Send on LinkedIn, then click “I sent it”.");
      fill.classList.add("hidden");
      sent.classList.remove("hidden");
      notSent.classList.remove("hidden");
    } catch (err) {
      showToast("bad", err.message);
    }
  });
  sent.addEventListener("click", async () => {
    try {
      const fullName = name.value.trim() && !item.person_name ? name.value.trim() : undefined;
      const res = await api(`/api/linkedin/tasks/${item.id}`, { method: "POST", json: { status: filled?.status_when_sent, person_name: fullName } });
      if (res.today) renderLiToday(res.today);
      showToast("good", "Logged. JobPilot will remind you about the follow-up.");
      void loadLinkedIn();
    } catch (err) {
      showToast("bad", err.message);
    }
  });
  notSent.addEventListener("click", () => {
    fill.classList.remove("hidden");
    sent.classList.add("hidden");
    notSent.classList.add("hidden");
  });
  skip.addEventListener("click", async () => {
    try {
      await api(`/api/linkedin/tasks/${item.id}`, { method: "POST", json: { status: "skipped" } });
      void loadLinkedIn();
    } catch (err) {
      showToast("bad", err.message);
    }
  });
  return box;
}

// ---- Profile completeness (Settings tab) ------------------------------------------------------
async function loadProfileStatus() {
  $("link-profile").href = `${config.dashUrl}/profile`;
  try {
    const res = await api("/api/profile");
    const pct = $("profile-pct");
    pct.textContent = `${res.complete_pct}% complete`;
    pct.className = "badge " + (res.complete_pct >= 85 ? "good" : res.complete_pct >= 50 ? "warn" : "bad");
    const list = $("profile-todo");
    list.innerHTML = "";
    const todo = (res.checklist || []).filter((i) => !i.done);
    for (const item of todo.length ? todo : [{ label: "Everything is filled in.", hint: "" }]) {
      const li = document.createElement("li");
      li.textContent = item.hint ? `${item.label}: ${item.hint}` : item.label;
      list.append(li);
    }
  } catch {
    $("profile-pct").textContent = "offline";
  }
}

async function checkConnection() {
  try {
    await api("/health");
    $("conn-dot").className = "dot ok";
    return true;
  } catch {
    $("conn-dot").className = "dot bad";
    return false;
  }
}

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

async function extractFromCurrentTab() {
  const tab = await activeTab();
  if (!tab?.id || !/^https?:/i.test(tab.url || "")) {
    showToast("info", "Open a job posting page to scan it.");
    return;
  }
  try {
    const [result] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["content/extractor.js"],
    });
    const d = result?.result;
    if (!d) return;
    $("f-title").value = d.title || "";
    $("f-company").value = d.company_name || "";
    $("f-domain").value = d.company_domain || "";
    $("f-location").value = d.location || "";
    $("f-remote").value = d.remote_type || "unknown";
    $("f-apply-url").value = d.apply_url || d.source_url || tab.url;
    $("f-jd").value = d.jd_text || "";
    activeApplyUrl = d.apply_url || d.source_url || tab.url;
    activeMeta = {
      hires_in: d.hires_in || "",
      relocation: d.relocation || "",
      visa_sponsorship: d.visa_sponsorship || "",
      salary: d.salary || "",
      posted: d.posted || "",
    };
    activeCapture = { id: null, company_linkedin_url: d.company_linkedin_url || "", hiring_team: d.hiring_team || [] };
    $("title-raw").textContent = "";
    $("domain-src").textContent = d.company_domain ? "from the page" : "";
    updateJdCount();
    await saveCapture(d);
    void runEvaluate();
  } catch (err) {
    showToast("bad", `Could not read this page: ${err.message}`);
  }
}

// Every scan is saved in JobPilot (Captured pages), even if you never save the job.
async function saveCapture(d) {
  try {
    const { jd_text, ...rest } = d;
    const res = await api("/api/extension/capture", {
      method: "POST",
      json: {
        url: d.source_url || d.apply_url,
        title: d.title || "",
        company_name: d.company_name || "",
        company_domain: d.company_domain || "",
        company_linkedin_url: d.company_linkedin_url || "",
        location: d.location || "",
        jd_text: jd_text || "",
        data: rest,
      },
    });
    activeCapture.id = res.capture_id;
    if (res.title && res.title !== d.title) {
      $("f-title").value = res.title;
      $("title-raw").textContent = `Page said: ${d.title}`;
    }
    if (res.company_domain && !$("f-domain").value.trim()) {
      $("f-domain").value = res.company_domain;
      $("domain-src").textContent = `found from ${res.domain_source || "the page"}: check it`;
    }
  } catch (err) {
    showToast("info", `Scan not saved: ${err.message}`);
  }
}

function scheduleEvaluate() {
  clearTimeout(evalTimer);
  evalTimer = setTimeout(() => void runEvaluate(), 350);
}

async function runEvaluate() {
  const title = $("f-title").value.trim();
  const jd = $("f-jd").value.trim();
  const card = $("decision-card");
  if (!title && jd.length < 20) {
    card.classList.add("hidden");
    return;
  }
  void loadMatch(title, jd);
  try {
    const res = await api("/api/extension/evaluate", {
      method: "POST",
      json: {
        title,
        company_name: $("f-company").value.trim(),
        location: $("f-location").value.trim() || null,
        remote_type: $("f-remote").value,
        jd_text: jd,
        hires_in: activeMeta.hires_in || null,
        relocation: activeMeta.relocation || null,
        visa_sponsorship: activeMeta.visa_sponsorship || null,
      },
    });
    const verdict = (res.verdict || "REVIEW").toUpperCase();
    if (res.title && res.title !== title && !$("title-raw").textContent) {
      $("title-raw").textContent = `Checked as: ${res.title}`;
    }
    activeVerdict = verdict;
    card.classList.remove("hidden", "apply", "review", "skip");
    card.classList.add(verdict.toLowerCase());

    const badge = $("dec-badge");
    const titleEl = $("dec-title");
    if (verdict === "SKIP") {
      titleEl.textContent = "Skip — likely not a fit";
      badge.textContent = "SKIP";
      badge.className = "badge bad";
    } else if (verdict === "REVIEW") {
      titleEl.textContent = "Check before applying";
      badge.textContent = "REVIEW";
      badge.className = "badge warn";
    } else {
      titleEl.textContent = "Good match — worth a referral";
      badge.textContent = "APPLY";
      badge.className = "badge good";
    }

    const list = $("dec-reasons");
    list.innerHTML = "";
    const items = [...(res.reasons || []), ...(res.warnings || [])];
    if (res.min_years_required != null && verdict !== "SKIP") {
      items.push(`Experience asked: ${res.min_years_required}+ yrs (your limit: ${res.required_years_limit})`);
    }
    if (activeMeta.salary) items.push(`Salary: ${activeMeta.salary}`);
    if (activeMeta.posted) items.push(`Posted: ${activeMeta.posted}`);
    for (const text of items) {
      const li = document.createElement("li");
      li.textContent = text;
      list.append(li);
    }

    const skills = $("dec-skills");
    skills.innerHTML = "";
    for (const s of (res.matched_skills || []).slice(0, 8)) {
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.textContent = `✓ ${s}`;
      skills.append(chip);
    }
    if (!res.matched_skills?.length && (res.tech_stack || []).length) {
      for (const s of res.tech_stack.slice(0, 6)) {
        const chip = document.createElement("span");
        chip.className = "chip";
        chip.textContent = s;
        skills.append(chip);
      }
    }

    const isRef = $("f-outreach-mode").value === "referral";
    const saveBtn = $("btn-save");
    if (verdict === "SKIP") {
      saveBtn.classList.remove("btn-primary");
      saveBtn.classList.add("btn-muted");
      saveBtn.textContent = isRef ? "Save Anyway & Draft Referral" : "Save Anyway & Draft Email";
    } else {
      saveBtn.classList.add("btn-primary");
      saveBtn.classList.remove("btn-muted");
      saveBtn.textContent = isRef ? "Save & Draft Referral Email" : "Save & Draft Email";
    }
  } catch {
    card.classList.add("hidden");
  }
}

function updateJdCount() {
  $("jd-count").textContent = `${$("f-jd").value.trim().length} chars`;
}

function renderReferral(data) {
  latestReferral = data;
  activeJobId = data.job_id;
  if (resumeLoadedFor !== data.job_id) void loadResume(data.job_id);
  const card = $("referral-card");
  card.classList.remove("hidden");

  $("ref-title").textContent = `${data.title} — ${data.company}`;
  const statusEl = $("ref-status");
  statusEl.textContent = (data.status || "").replace(/_/g, " ");
  statusEl.className = "badge " + (
    data.status === "awaiting_approval" || data.status === "sent" || data.status === "replied"
      ? "good"
      : data.status === "rejected" || data.status === "qa_failed"
        ? "bad"
        : "warn"
  );

  const metaParts = [];
  if (data.fit_tier) metaParts.push(data.fit_tier.replace(/_/g, " "));
  if (data.fit_probability != null) metaParts.push(`match ${Math.round(data.fit_probability * 100)}%`);
  if (data.fit_reason) metaParts.push(data.fit_reason);
  if (data.applied_manually) metaParts.push("Applied manually");
  $("ref-meta").textContent = metaParts.join(" · ") || "Pipeline running — scoring fit & finding a referral contact…";

  const contactBox = $("ref-contact");
  const peopleBox = $("ref-people-box");
  const peopleList = $("ref-people-list");
  const people = Array.isArray(data.people_found) ? data.people_found : [];
  const enrichErrors = Array.isArray(data.enrichment_errors) ? data.enrichment_errors : [];

  contactBox.classList.add("hidden");
  peopleBox.classList.remove("hidden");
  $("ref-people-count").textContent = String(people.length);
  peopleList.innerHTML = "";
  if (people.length > 0) {
    for (const p of people) {
      const row = document.createElement("div");
      row.className = "person-row";
      const info = document.createElement("div");
      info.className = "person-info";
      const nameLine = document.createElement("div");
      nameLine.className = "small truncate";
      const strong = document.createElement("strong");
      strong.textContent = p.full_name || p.email || "Unknown person";
      nameLine.append(strong);
      if (p.role_title) {
        const role = document.createElement("span");
        role.className = "muted";
        role.textContent = ` · ${p.role_title}`;
        nameLine.append(role);
      }
      const metaLine = document.createElement("div");
      metaLine.className = "tiny muted truncate";
      metaLine.textContent = [
        p.email || "No email found",
        p.verification_status ? p.verification_status.replace(/_/g, " ") : "",
        p.source ? p.source.replace(/_/g, " ") : "",
      ].filter(Boolean).join(" · ");
      info.append(nameLine, metaLine);
      row.append(info);
      if (p.email) {
        const copyBtn = document.createElement("button");
        copyBtn.className = "btn btn-xs";
        copyBtn.textContent = "Copy";
        copyBtn.onclick = async () => {
          await navigator.clipboard.writeText(p.email);
          showToast("good", `Copied ${p.email}`);
        };
        row.append(copyBtn);
      }
      peopleList.append(row);
    }
  } else {
    const empty = document.createElement("div");
    empty.className = "tiny muted";
    empty.textContent = "No contacts found yet.";
    peopleList.append(empty);
  }
  const team = Array.isArray(data.hiring_team) ? data.hiring_team : [];
  const teamBox = $("ref-team-list");
  teamBox.innerHTML = "";
  teamBox.classList.toggle("hidden", team.length === 0);
  if (team.length) {
    const head = document.createElement("div");
    head.className = "tiny muted";
    head.textContent = "Hiring team shown on the job page:";
    teamBox.append(head);
    for (const t of team) {
      const row = document.createElement("div");
      row.className = "tiny truncate";
      row.textContent = `${t.name}${t.title ? ` · ${t.title}` : ""}${t.email ? ` · ${t.email}` : ""}`;
      teamBox.append(row);
    }
  }
  const notesEl = $("ref-enrich-notes");
  if (enrichErrors.length > 0) {
    notesEl.classList.remove("hidden");
    notesEl.textContent = enrichErrors.slice(0, 3).join(" · ");
  } else {
    notesEl.classList.add("hidden");
  }

  const emailBox = $("ref-email-box");
  if (data.referral_email) {
    emailBox.classList.remove("hidden");
    $("ref-email-heading").textContent =
      data.referral_email.status === "draft_preview"
        ? "Referral draft ready (add email to send)"
        : "Referral email draft";
    $("ref-email-subj").textContent = `Subject: ${data.referral_email.subject}`;
    $("ref-email-body").textContent = data.referral_email.body;
  } else {
    emailBox.classList.add("hidden");
  }

  const dmBox = $("ref-dm-box");
  if (data.dm_message) {
    dmBox.classList.remove("hidden");
    $("ref-dm-body").textContent = data.dm_message;
  } else {
    dmBox.classList.add("hidden");
  }

  $("link-queue").href = `${config.dashUrl}/queue`;
  $("link-job").href = `${config.dashUrl}/jobs/${data.job_id}`;
  $("btn-applied").disabled = Boolean(data.applied_manually);
  $("btn-applied").textContent = data.applied_manually ? "Applied ✓" : "Mark as applied";
}

async function loadSendStatus() {
  const box = $("send-status");
  try {
    const r = await api("/api/outbound/readiness");
    box.classList.remove("hidden");
    box.innerHTML = "";
    const head = document.createElement("strong");
    head.textContent = r.can_send ? "Sending is on (after your approval in the Queue)." : "Why nothing is sent yet:";
    box.append(head);
    for (const b of (r.blockers || []).slice(0, 4)) {
      const li = document.createElement("div");
      li.textContent = `• ${b.text}`;
      box.append(li);
    }
  } catch {
    box.classList.add("hidden");
  }
}

async function findPeopleNow() {
  if (!activeJobId) return showToast("bad", "Save the job first.");
  const btn = $("btn-find-people");
  btn.disabled = true;
  btn.textContent = "Searching…";
  try {
    const r = await api(`/api/jobs/${activeJobId}/find-people`, { method: "POST", json: {} });
    if (r.company_domain && !$("f-domain").value.trim()) $("f-domain").value = r.company_domain;
    showToast(r.people.length ? "good" : "info", r.people.length ? `Found ${r.people.length} people at ${r.company_domain}` : (r.notes[0] || "No one found yet."));
    await fetchReferral(activeJobId);
  } catch (err) {
    showToast("bad", err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Find people now";
  }
}

function stopPolling() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
}

async function fetchReferral(jobId) {
  try {
    const data = await api(`/api/jobs/${jobId}/referral`);
    renderReferral(data);
    const done = ["awaiting_approval", "rejected", "sent", "followup_scheduled", "replied", "closed"].includes(data.status);
    if (done || data.pending_approval_id) stopPolling();
  } catch (err) {
    showToast("bad", err.message);
    stopPolling();
  }
}

function startPolling(jobId) {
  stopPolling();
  void fetchReferral(jobId);
  pollTimer = setInterval(() => void fetchReferral(jobId), 3000);
}

async function saveAndDraft() {
  const title = $("f-title").value.trim();
  const company = $("f-company").value.trim();
  const jd = $("f-jd").value.trim();
  const applyUrl = $("f-apply-url").value.trim();
  if (!title || !company) return showToast("bad", "Enter both job title and company.");
  if (jd.length < 50) return showToast("bad", "Job description must be at least 50 characters.");
  if (!/^https?:\/\//i.test(applyUrl)) return showToast("bad", "Valid posting URL required.");

  const tab = await activeTab();
  const sourceUrl = tab?.url && /^https?:/i.test(tab.url) ? tab.url : applyUrl;
  const outreachMode = $("f-outreach-mode").value;

  $("btn-save").disabled = true;
  try {
    const forceDraft = activeVerdict === "SKIP" || activeVerdict === "REVIEW";
    const res = await api("/api/jobs/manual", {
      method: "POST",
      json: {
        company_name: company,
        company_domain: $("f-domain").value.trim() || null,
        title,
        jd_text: jd,
        source_url: sourceUrl,
        apply_url: applyUrl,
        location: $("f-location").value.trim() || null,
        remote_type: $("f-remote").value,
        outreach_mode: outreachMode,
        force_draft: forceDraft,
        start_pipeline: true,
        capture_id: activeCapture.id,
        company_linkedin_url: activeCapture.company_linkedin_url || null,
        hiring_team: activeCapture.hiring_team || [],
      },
    });
    if (res.company_domain && !$("f-domain").value.trim()) $("f-domain").value = res.company_domain;
    showToast("good", forceDraft ? "Saved! Drafting email from full JD & finding people…" : res.created ? "Saved! Finding contact & drafting referral email…" : "Job already saved — loading referral status.");
    if (res.job_id) {
      void loadSendStatus();
      startPolling(res.job_id);
      setTimeout(() => $("referral-card").scrollIntoView({ behavior: "smooth", block: "start" }), 120);
    }
  } catch (err) {
    showToast("bad", err.message);
  } finally {
    $("btn-save").disabled = false;
  }
}

async function runAutofill(jobId) {
  if (!jobId) return showToast("bad", "Save or select a job first.");
  const tab = await activeTab();
  if (!tab?.id || !/^https?:/i.test(tab.url || "")) return showToast("bad", "Open the application form tab first.");
  try {
    const payload = await api(`/api/extension/autofill/${jobId}`);
    try {
      const { blob, name } = await apiBlob(`/api/extension/resume?job_id=${jobId}`);
      payload.resume = { name, type: blob.type || "application/pdf", base64: await blobToBase64(blob) };
    } catch {
      payload.resume = null; // no resume file yet: the form's file field is highlighted for you instead
    }
    await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: (data) => { window.__JOBPILOT_AUTOFILL__ = data; },
      args: [payload],
    });
    const [res] = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      files: ["content/autofill.js"],
    });
    const stats = res?.result || {};
    showToast("good", `Filled ${stats.filled ?? 0} field(s)${stats.resumeAttached ? " and attached your resume" : ""}. Review and click Submit yourself.`);
  } catch (err) {
    showToast("bad", `Autofill failed: ${err.message}`);
  }
}

async function markApplied(jobId) {
  if (!jobId) return;
  try {
    await api(`/api/jobs/${jobId}/applied`, { method: "POST", json: {} });
    showToast("good", "Marked as applied manually.");
    if (jobId === activeJobId) void fetchReferral(jobId);
    void loadShortlist();
  } catch (err) {
    showToast("bad", err.message);
  }
}

async function loadShortlist() {
  const container = $("jobs-list");
  container.innerHTML = `<div class="small muted">Loading…</div>`;
  try {
    const params = new URLSearchParams({ limit: "30" });
    if (shortlistFilter === "awaiting") params.set("status", "awaiting_approval");
    if (shortlistFilter === "tier1") params.set("tier", "TIER_1_MUST_APPLY");
    const data = await api(`/api/jobs?${params.toString()}`);
    const items = data.items || [];
    if (!items.length) {
      container.innerHTML = `<div class="small muted">No jobs match this filter yet.</div>`;
      return;
    }
    container.innerHTML = "";
    for (const j of items) {
      const el = document.createElement("div");
      el.className = "job-item";
      const top = document.createElement("div");
      top.className = "row-between";
      const info = document.createElement("div");
      const titleEl = document.createElement("div");
      titleEl.innerHTML = `<strong></strong>`;
      titleEl.querySelector("strong").textContent = j.title;
      const sub = document.createElement("div");
      sub.className = "tiny muted";
      sub.textContent = `${j.company}${j.fit_probability != null ? ` · ${Math.round(j.fit_probability * 100)}%` : ""}`;
      info.append(titleEl, sub);
      const badge = document.createElement("span");
      badge.className = "badge muted";
      badge.textContent = (j.status || "").replace(/_/g, " ");
      top.append(info, badge);

      const actions = document.createElement("div");
      actions.className = "btn-row wrap";

      const btnOpen = document.createElement("a");
      btnOpen.className = "btn btn-xs";
      btnOpen.href = j.apply_url || j.source_url;
      btnOpen.target = "_blank";
      btnOpen.rel = "noreferrer";
      btnOpen.textContent = "Open";

      const btnRef = document.createElement("button");
      btnRef.className = "btn btn-xs";
      btnRef.textContent = "Referral";
      btnRef.onclick = () => {
        switchTab("job");
        startPolling(j.id);
      };

      const btnFill = document.createElement("button");
      btnFill.className = "btn btn-xs";
      btnFill.textContent = "Autofill";
      btnFill.onclick = () => void runAutofill(j.id);

      const btnDone = document.createElement("button");
      btnDone.className = "btn btn-xs";
      btnDone.textContent = "Applied";
      btnDone.onclick = () => void markApplied(j.id);

      actions.append(btnOpen, btnRef, btnFill, btnDone);
      el.append(top, actions);
      container.append(el);
    }
  } catch (err) {
    container.innerHTML = "";
    const msg = document.createElement("div");
    msg.className = "small muted";
    msg.textContent = err.message;
    container.append(msg);
  }
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${name}`));
  if (name === "shortlist") void loadShortlist();
  if (name === "settings") void loadProfileStatus();
  if (name === "linkedin") void loadLinkedIn();
}

function bindEvents() {
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      shortlistFilter = btn.dataset.filter;
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      void loadShortlist();
    });
  });
  $("f-jd").addEventListener("input", () => { updateJdCount(); scheduleEvaluate(); });
  ["f-title", "f-company", "f-location", "f-remote"].forEach((id) => {
    $(id).addEventListener("input", scheduleEvaluate);
    $(id).addEventListener("change", scheduleEvaluate);
  });
  $("f-outreach-mode").addEventListener("change", () => {
    const isRef = $("f-outreach-mode").value === "referral";
    $("mode-badge").textContent = isRef ? "Referral mode" : "Direct email";
    $("btn-save").textContent = isRef ? "Save & Draft Referral Email" : "Save & Draft Email";
  });
  $("btn-extract").addEventListener("click", () => void extractFromCurrentTab());
  $("btn-save").addEventListener("click", () => void saveAndDraft());
  $("btn-autofill").addEventListener("click", () => void runAutofill(activeJobId));
  $("btn-applied").addEventListener("click", () => void markApplied(activeJobId));
  $("btn-find-people").addEventListener("click", () => void findPeopleNow());
  $("btn-tailor").addEventListener("click", () => void tailorResume());
  $("btn-li-refresh").addEventListener("click", () => void loadLinkedIn());
  $("btn-resume-pdf").addEventListener("click", () => void downloadResume());
  $("btn-refresh-jobs").addEventListener("click", () => void loadShortlist());
  $("btn-copy-email").addEventListener("click", async () => {
    if (!latestReferral?.referral_email) return;
    const text = `Subject: ${latestReferral.referral_email.subject}\n\n${latestReferral.referral_email.body}`;
    await navigator.clipboard.writeText(text);
    showToast("good", "Referral email copied.");
  });
  $("btn-copy-dm").addEventListener("click", async () => {
    if (!latestReferral?.dm_message) return;
    await navigator.clipboard.writeText(latestReferral.dm_message);
    showToast("good", "Referral DM copied.");
  });
  $("btn-save-settings").addEventListener("click", async () => {
    const apiUrl = ($("s-api-url").value.trim() || DEFAULT_CONFIG.apiUrl).replace(/\/+$/, "");
    const dashUrl = ($("s-dash-url").value.trim() || DEFAULT_CONFIG.dashUrl).replace(/\/+$/, "");
    const token = $("s-token").value.trim();
    await chrome.storage.local.set({ apiUrl, dashUrl, token });
    await loadConfig();
    const ok = await checkConnection();
    if (!ok) {
      $("settings-status").textContent = "Backend unreachable. Start JobPilot with start.bat.";
      return;
    }
    try {
      await api("/api/dashboard");
      $("settings-status").textContent = "Connected and token accepted.";
      showToast("good", "Settings saved.");
    } catch (err) {
      $("settings-status").textContent = `Connected, but auth failed: ${err.message}`;
    }
  });
}

(async () => {
  await loadConfig();
  bindEvents();
  await checkConnection();
  await extractFromCurrentTab();
})();
