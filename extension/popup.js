const DEFAULT_CONFIG = {
  apiUrl: "http://localhost:8000",
  dashUrl: "http://localhost:3000",
  token: "",
};

let config = { ...DEFAULT_CONFIG };
let activeJobId = null;
let activeApplyUrl = "";
let activeMeta = { hires_in: "", relocation: "", visa_sponsorship: "", salary: "", posted: "" };
let evalTimer = null;
let pollTimer = null;
let latestReferral = null;
let shortlistFilter = "awaiting";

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
    updateJdCount();
    void runEvaluate();
  } catch (err) {
    showToast("bad", `Could not read this page: ${err.message}`);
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
  if (data.contact) {
    contactBox.classList.remove("hidden");
    contactBox.innerHTML = "";
    const strong = document.createElement("strong");
    strong.className = "small";
    strong.textContent = `Contact: ${data.contact.full_name || data.contact.email}`;
    const line = document.createElement("div");
    line.className = "tiny muted";
    line.textContent = [data.contact.role_title, data.contact.email].filter(Boolean).join(" · ");
    contactBox.append(strong, line);
  } else if (data.pending_approval_type === "contact_needed") {
    contactBox.classList.remove("hidden");
    contactBox.innerHTML = `<span class="small">No email found automatically. Add a contact in the Queue or copy the short DM below.</span>`;
  } else {
    contactBox.classList.add("hidden");
  }

  const emailBox = $("ref-email-box");
  if (data.referral_email) {
    emailBox.classList.remove("hidden");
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
        start_pipeline: true,
      },
    });
    showToast("good", res.created ? "Saved! Finding contact & drafting referral email…" : "Job already saved — loading referral status.");
    if (res.job_id) startPolling(res.job_id);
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
    showToast("good", `Filled ${stats.filled ?? 0} field(s). Review and click Submit yourself.`);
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
