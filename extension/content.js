// JobPilot Apply Assistant — content script for company application pages
// (Greenhouse, Lever, Ashby, Workable).
//
// What it does: reads the form, fills the standard fields from your profile, attaches your resume, asks your
// local JobPilot API to draft answers to the custom questions, and types them in one field at a time so you
// can watch. Anything sensitive (salary, visa, notice period, diversity questions, consent boxes) or
// uncertain is highlighted for you instead.
//
// What it never does: click Submit, tick consent boxes, solve CAPTCHAs, or run on job boards (LinkedIn,
// Indeed, Naukri ...). You review the form and submit it yourself; JobPilot then records it as applied.

(() => {
  "use strict";
  if (window.__jobpilotLoaded) return;
  window.__jobpilotLoaded = true;

  const TEST = Boolean(window.__JOBPILOT_TEST__);
  const JOB_KEY = "jobpilot.job";
  const PENDING_KEY = "jobpilot.pendingSubmit";

  // ------------------------------------------------------------------------------------------------
  // Messaging
  // ------------------------------------------------------------------------------------------------

  function send(msg) {
    return new Promise((resolve) => {
      try {
        chrome.runtime.sendMessage(msg, (res) => {
          if (chrome.runtime.lastError) resolve({ ok: false, error: chrome.runtime.lastError.message });
          else resolve(res || { ok: false, error: "no response" });
        });
      } catch (err) {
        resolve({ ok: false, error: String(err) });
      }
    });
  }
  const api = (method, path, body) => send({ type: "api", method, path, body });
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  // ------------------------------------------------------------------------------------------------
  // Text helpers
  // ------------------------------------------------------------------------------------------------

  const clean = (s) => (s || "").replace(/\s+/g, " ").replace(/[*✱]+\s*$/, "").replace(/\s*\(required\)\s*$/i, "").trim();
  const lower = (s) => clean(s).toLowerCase();

  function pickOption(options, wanted) {
    if (!wanted) return null;
    const w = wanted.trim().toLowerCase();
    let hit = options.find((o) => o.text.trim() === wanted.trim());
    if (hit) return hit;
    hit = options.find((o) => o.text.trim().toLowerCase() === w);
    if (hit) return hit;
    const contains = options.filter((o) => {
      const t = o.text.trim().toLowerCase();
      return t && (t.includes(w) || w.includes(t));
    });
    return contains.length === 1 ? contains[0] : null;
  }

  const CONSENT_RX =
    /\bconsent\b|\bi agree\b|\bagree to\b|privacy (policy|notice)|terms (and|&) conditions|\bterms of\b|\bi certify\b|\backnowledge\b|\bgdpr\b|data (processing|retention)|accurate (and|&) complete|true (and|&) correct/i;
  const SUBMIT_TEXT_RX = /^(submit|send|apply)(\s+(my\s+)?application|\s+now|\s+for this job)?$|submit application|send application/i;
  const CONFIRM_RX =
    /thank(s| you) for (applying|your application|your interest)|application (has been |was )?(received|submitted|sent)|we('ve| have) received your application|successfully (submitted|applied)|your application is (in|complete)/i;

  // ------------------------------------------------------------------------------------------------
  // Safety: JobPilot never clicks a submit control.
  // ------------------------------------------------------------------------------------------------

  function isSubmitControl(el) {
    if (!el || !el.tagName) return false;
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute("type") || "").toLowerCase();
    if (tag === "input" && (type === "submit" || type === "image")) return true;
    if (tag === "button" && (type === "submit" || (type === "" && el.form))) {
      // A <button> inside a form defaults to type=submit.
      return true;
    }
    const text = clean(el.innerText || el.value || el.getAttribute("aria-label") || "");
    return (tag === "button" || el.getAttribute("role") === "button" || tag === "a") && SUBMIT_TEXT_RX.test(text);
  }

  function safeClick(el) {
    if (isSubmitControl(el) || (el.closest && el.closest("button, [type=submit]") && isSubmitControl(el.closest("button, [type=submit]")))) {
      throw new Error("JobPilot never clicks Submit");
    }
    el.click();
  }

  // ------------------------------------------------------------------------------------------------
  // Form reading
  // ------------------------------------------------------------------------------------------------

  const SKIP_TYPES = new Set(["hidden", "submit", "button", "image", "reset", "search", "password"]);

  function isVisible(el) {
    if (el.type === "file") return true; // usually hidden behind an "Attach" button
    const target = el.type === "radio" || el.type === "checkbox" ? (el.labels && el.labels[0]) || el : el;
    const style = getComputedStyle(target);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const r = target.getBoundingClientRect();
    return r.width > 0 || r.height > 0;
  }

  function textOf(node, exclude) {
    if (!node) return "";
    const copy = node.cloneNode(true);
    copy.querySelectorAll("input, select, textarea, option, script, style, .jp-badge" + (exclude ? `, ${exclude}` : "")).forEach((n) => n.remove());
    return clean(copy.textContent);
  }

  function ownLabel(el) {
    if (el.labels && el.labels.length) {
      const t = textOf(el.labels[0]);
      if (t) return t;
    }
    const by = el.getAttribute("aria-labelledby");
    if (by) {
      const t = clean(by.split(/\s+/).map((id) => textOf(document.getElementById(id))).join(" "));
      if (t) return t;
    }
    return clean(el.getAttribute("aria-label") || "");
  }

  const LABELISH = "legend, label, .application-label, .text, [class*='label' i], [class*='question' i], [class*='title' i], h3, h4";

  function containerLabel(el, members) {
    const fs = el.closest("fieldset");
    if (fs) {
      const legend = fs.querySelector("legend");
      if (legend && textOf(legend)) return textOf(legend);
    }
    const optionTexts = new Set(members.map((m) => ownLabel(m).toLowerCase()));
    let node = el.parentElement;
    for (let depth = 0; node && depth < 6; depth++, node = node.parentElement) {
      if (members.some((m) => !node.contains(m))) continue;
      for (const cand of node.querySelectorAll(LABELISH)) {
        if (members.some((m) => cand.contains(m))) continue;
        const t = textOf(cand);
        if (t && t.length > 1 && !optionTexts.has(t.toLowerCase())) return t;
      }
    }
    return "";
  }

  function labelFor(el) {
    const own = ownLabel(el);
    if (own) return own;
    const fromContainer = containerLabel(el, [el]);
    if (fromContainer) return fromContainer;
    return clean(el.getAttribute("placeholder") || el.getAttribute("name") || "");
  }

  function isRequired(el, rawLabel) {
    return el.required || el.getAttribute("aria-required") === "true" || /[*✱]\s*$/.test((rawLabel || "").trim());
  }

  function rawLabelText(el) {
    return (el.labels && el.labels[0] && el.labels[0].textContent) || "";
  }

  function formRoot() {
    const forms = [...document.querySelectorAll("form")];
    const score = (f) => f.querySelectorAll("input:not([type=hidden]), textarea, select").length;
    const best = forms.sort((a, b) => score(b) - score(a))[0];
    return best && score(best) >= 2 ? best : document.body;
  }

  const panelHost = () => document.getElementById("jobpilot-panel-host");

  /** Every fillable thing on the form as {kind, label, els, ...}. Radios/checkbox groups become one entry. */
  function readFields(root = formRoot()) {
    const controls = [...root.querySelectorAll("input, textarea, select")].filter((el) => {
      if (panelHost() && panelHost().contains(el)) return false;
      if (el.disabled) return false;
      const type = (el.type || "").toLowerCase();
      if (el.tagName === "INPUT" && SKIP_TYPES.has(type)) return false;
      if (el.getAttribute("aria-hidden") === "true" && type !== "file") return false;
      if (el.closest("[class*='g-recaptcha'], [class*='h-captcha'], iframe")) return false;
      return isVisible(el);
    });

    const fields = [];
    const groups = new Map();
    controls.forEach((el, index) => {
      const type = (el.type || "").toLowerCase();
      if ((type === "radio" || type === "checkbox") && el.name) {
        const key = `${type}:${el.name}`;
        if (!groups.has(key)) {
          groups.set(key, { kind: type, els: [], index });
          fields.push(groups.get(key));
        }
        groups.get(key).els.push(el);
        return;
      }
      const kind =
        type === "file" ? "file"
        : el.tagName === "TEXTAREA" ? "textarea"
        : el.tagName === "SELECT" ? "select"
        : type === "checkbox" ? "checkbox"
        : type === "radio" ? "radio"
        : type === "number" ? "number"
        : el.getAttribute("role") === "combobox" || el.getAttribute("aria-autocomplete") ? "combobox"
        : "text";
      fields.push({ kind, els: [el], index });
    });

    fields.forEach((f, i) => {
      const el = f.els[0];
      f.id = `q${i}`;
      if ((f.kind === "radio" || f.kind === "checkbox") && f.els.length > 1) {
        f.label = containerLabel(el, f.els) || clean(el.name);
        f.options = f.els.map((e) => ({ text: ownLabel(e) || e.value, el: e }));
        const legend = el.closest("fieldset") && el.closest("fieldset").querySelector("legend");
        f.required =
          f.els.some((e) => e.required || e.getAttribute("aria-required") === "true") ||
          /[*✱]\s*$/.test(((legend && legend.textContent) || "").trim());
      } else {
        f.label = labelFor(el);
        f.required = isRequired(el, rawLabelText(el));
        f.options =
          f.kind === "select"
            ? [...el.options].filter((o) => o.value !== "" && !/^(select|choose|please select|--)/i.test(o.text.trim())).map((o) => ({ text: clean(o.text), value: o.value }))
            : [];
      }
      f.type = (el.type || "").toLowerCase();
      f.key = lower([f.label, el.name, el.id, el.getAttribute("autocomplete")].filter(Boolean).join(" "));
      const max = parseInt(el.getAttribute("maxlength") || "", 10);
      f.maxLength = Number.isFinite(max) && max > 0 ? max : null;
    });
    return fields.filter((f) => f.label || f.kind === "file");
  }

  // ------------------------------------------------------------------------------------------------
  // Classification: standard profile fields vs custom questions
  // ------------------------------------------------------------------------------------------------

  const TEXTLIKE = new Set(["text", "combobox"]);
  const STANDARD = [
    ["email", (f) => f.type === "email" || /\be-?mail\b/.test(f.key)],
    ["phone", (f) => f.type === "tel" || /\b(phone|mobile|contact number|cell)\b/.test(f.key)],
    ["first_name", (f) => /first[\s_-]?name|given[\s_-]?name|\bfname\b/.test(f.key)],
    ["last_name", (f) => /last[\s_-]?name|surname|family[\s_-]?name|\blname\b/.test(f.key)],
    ["full_name", (f) => /^(full\s+)?name$|^your (full )?name$|\bfull[\s_-]?name\b|legal name/.test(lower(f.label)) || f.els[0].name === "name"],
    ["linkedin", (f) => /linked\s?in/.test(f.key) && !/\?/.test(f.label)],
    ["github", (f) => /git\s?hub/.test(f.key) && !/\?/.test(f.label)],
    ["website", (f) => /website|portfolio|personal (site|url|page)|other (website|url|link)|\bblog\b/.test(f.key) && !/\?/.test(f.label)],
    ["location", (f) => /^(current\s+)?location( \(city\))?$|^city$|^(current )?city( of residence)?$|where are you (currently )?(based|located)/.test(lower(f.label)) || f.els[0].name === "location"],
    ["current_title", (f) => /current (job )?title|^headline$/.test(f.key)],
  ];

  function classify(f) {
    if (f.kind === "file") {
      if (/resume|\bcv\b|curriculum/.test(f.key)) return { group: "resume" };
      if (/cover/.test(f.key)) return { group: "user", reason: "Cover letter file: optional, attach one if you like." };
      return { group: "user", reason: "File upload: attach it yourself." };
    }
    if ((f.kind === "checkbox" || f.kind === "radio") && CONSENT_RX.test(f.label)) {
      return { group: "user", reason: "Consent: read it and tick it yourself." };
    }
    const isText = TEXTLIKE.has(f.kind) && ["", "text", "email", "tel", "url"].includes(f.type);
    if (isText || f.type === "email" || f.type === "tel" || f.type === "url") {
      for (const [key, test] of STANDARD) if (test(f)) return { group: "standard", key };
    }
    return { group: "custom" };
  }

  // ------------------------------------------------------------------------------------------------
  // Filling (visible, field by field)
  // ------------------------------------------------------------------------------------------------

  let SPEED = "visible";

  function setNativeValue(el, value) {
    const proto =
      el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype
      : el instanceof HTMLSelectElement ? HTMLSelectElement.prototype
      : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, "value").set.call(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
  }

  function mark(el, state, note) {
    const target = el.type === "radio" || el.type === "checkbox" ? el.closest("fieldset, div") || el : el;
    target.classList.remove("jp-filling", "jp-done", "jp-needs");
    if (state) target.classList.add(`jp-${state}`);
    const next = target.nextElementSibling;
    if (next && next.classList.contains("jp-badge")) next.remove();
    if (state === "needs") {
      const badge = document.createElement("div");
      badge.className = "jp-badge";
      badge.textContent = `JobPilot: ${note || "please answer this yourself"}`;
      target.insertAdjacentElement("afterend", badge);
    }
  }

  async function focusField(el) {
    el.scrollIntoView({ block: "center", behavior: TEST || SPEED === "fast" ? "auto" : "smooth" });
    mark(el, "filling");
    if (!TEST && SPEED !== "fast") await sleep(250);
    el.focus({ preventScroll: true });
  }

  async function typeText(el, text) {
    await focusField(el);
    if (SPEED === "fast" || TEST || !text) {
      setNativeValue(el, text);
    } else {
      // Short fields letter by letter, long answers in word-sized chunks, so you can follow along.
      const step = text.length > 160 ? Math.max(4, Math.ceil(text.length / 60)) : 1;
      for (let i = step; i < text.length + step; i += step) {
        setNativeValue(el, text.slice(0, i));
        await sleep(step === 1 ? 22 : 30);
      }
    }
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    mark(el, "done");
  }

  async function chooseInCombobox(el, text) {
    await typeText(el, text);
    for (let i = 0; i < 12; i++) {
      await sleep(TEST ? 20 : 150);
      const listId = el.getAttribute("aria-controls") || el.getAttribute("aria-owns");
      const scope = (listId && document.getElementById(listId)) || document;
      const options = [...scope.querySelectorAll("[role='option']")].map((o) => ({ text: clean(o.textContent), el: o }));
      if (!options.length) continue;
      const hit = pickOption(options, text) || (options.length === 1 ? options[0] : null);
      if (hit) {
        safeClick(hit.el);
        mark(el, "done");
        return true;
      }
      break;
    }
    return false;
  }

  async function fillField(f, value) {
    const el = f.els[0];
    if (f.kind === "select") {
      const hit = pickOption(f.options, value);
      if (!hit) return { ok: false, reason: `pick an option (suggested: ${value})` };
      await focusField(el);
      setNativeValue(el, hit.value);
      el.dispatchEvent(new Event("change", { bubbles: true }));
      mark(el, "done");
      return { ok: true };
    }
    if (f.kind === "radio" || (f.kind === "checkbox" && f.els.length > 1)) {
      const wanted = f.kind === "checkbox" ? value.split(/\s*[,;]\s*/) : [value];
      const hits = wanted.map((w) => pickOption(f.options, w)).filter(Boolean);
      if (!hits.length) return { ok: false, reason: `choose an option (suggested: ${value})` };
      for (const hit of hits) {
        await focusField(hit.el);
        if (!hit.el.checked) safeClick(hit.el);
        mark(hit.el, "done");
      }
      return { ok: true };
    }
    if (f.kind === "checkbox") {
      if (CONSENT_RX.test(f.label)) return { ok: false, reason: "consent: tick it yourself" };
      if (/^(yes|true|checked)$/i.test(value.trim())) {
        await focusField(el);
        if (!el.checked) safeClick(el);
        mark(el, "done");
        return { ok: true };
      }
      return { ok: false, reason: "tick it if it applies" };
    }
    if (f.kind === "combobox") {
      const chosen = await chooseInCombobox(el, value);
      return chosen ? { ok: true } : { ok: true, note: "check the suggestion list" };
    }
    await typeText(el, f.maxLength ? value.slice(0, f.maxLength) : value);
    return { ok: true };
  }

  async function attachResume(f) {
    const el = f.els[0];
    if (el.files && el.files.length) return { ok: true, note: "kept your file" };
    const res = await send({ type: "resume" });
    if (!res.ok) return { ok: false, reason: res.error === "no resume file" ? "no resume in JobPilot: put it at data/resume.pdf" : `resume: ${res.error}` };
    const bytes = Uint8Array.from(atob(res.data.base64), (c) => c.charCodeAt(0));
    const file = new File([bytes], res.data.name, { type: res.data.type });
    const dt = new DataTransfer();
    dt.items.add(file);
    el.files = dt.files;
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    const zone = el.closest("[class*='upload' i], [class*='drop' i], .field, div") || el;
    zone.classList.add("jp-done");
    return { ok: true };
  }

  // ------------------------------------------------------------------------------------------------
  // Page context (for pages not yet in JobPilot)
  // ------------------------------------------------------------------------------------------------

  function pageJob() {
    const meta = (p) => (document.querySelector(`meta[property='${p}'], meta[name='${p}']`) || {}).content || "";
    const first = (sel) => {
      const el = document.querySelector(sel);
      return el ? clean(el.textContent) : "";
    };
    const title =
      first(".posting-headline h2, .app-title, h1.section-header, [data-testid='job-title'], h1") || clean(meta("og:title")).split(/ [-|@] /)[0];
    const parts = location.pathname.split("/").filter(Boolean);
    const board = new URLSearchParams(location.search).get("for") || parts[0] || "";
    const company =
      first(".company-name, [class*='companyName' i]") ||
      clean(meta("og:site_name")) ||
      board.replace(/[-_]+/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
    const location_ = first(".posting-categories .location, .location, [class*='location' i]");
    const descNode = document.querySelector("#content, .posting-page, [class*='description' i], main, article") || document.body;
    return {
      url: location.href.split("#")[0],
      title: (title || document.title).slice(0, 480),
      company: (company || "Unknown").slice(0, 250),
      location: location_.slice(0, 480) || null,
      description: textOf(descNode, "#jobpilot-panel-host").slice(0, 20000),
    };
  }

  // ------------------------------------------------------------------------------------------------
  // Panel (shadow DOM so the page's CSS cannot break it)
  // ------------------------------------------------------------------------------------------------

  const PANEL_CSS = `
    :host { all: initial; }
    .wrap { position: fixed; right: 16px; bottom: 16px; z-index: 2147483646; width: 340px; max-height: 70vh;
      display: flex; flex-direction: column; font: 13px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif;
      color: #1f2328; background: #fff; border: 1px solid #d0d7de; border-radius: 12px;
      box-shadow: 0 8px 28px rgba(0,0,0,.18); overflow: hidden; }
    .wrap.min { width: auto; }
    .wrap.min .body { display: none; }
    header { display: flex; align-items: center; gap: 8px; padding: 10px 12px; background: #0b5cff; color: #fff; cursor: pointer; }
    header b { flex: 1; font-size: 13px; }
    header button { all: unset; cursor: pointer; padding: 0 4px; font-size: 16px; }
    .body { padding: 12px; overflow: auto; display: flex; flex-direction: column; gap: 10px; }
    .job { font-weight: 600; }
    .muted { color: #59636e; font-size: 12px; }
    .badge { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px; font-weight: 600; }
    .good { background: #dafbe1; color: #116329; } .info { background: #ddf4ff; color: #0550ae; }
    .warn { background: #fff8c5; color: #7d4e00; } .bad { background: #ffebe9; color: #a40e26; }
    .neutral { background: #eaeef2; color: #424a53; }
    .row { display: flex; gap: 6px; flex-wrap: wrap; }
    button.btn { all: unset; cursor: pointer; padding: 6px 10px; border-radius: 8px; border: 1px solid #d0d7de;
      background: #f6f8fa; font-weight: 600; font-size: 12px; }
    button.btn.primary { background: #0b5cff; border-color: #0b5cff; color: #fff; }
    button.btn[disabled] { opacity: .5; cursor: default; }
    ul { margin: 0; padding-left: 18px; } li { margin: 2px 0; }
    li a { color: #0b5cff; cursor: pointer; text-decoration: underline; }
    .note { font-size: 11px; color: #59636e; border-top: 1px solid #eaeef2; padding-top: 8px; }
    .err { color: #a40e26; }
  `;

  const ui = {};

  function buildPanel() {
    if (window.top !== window && !document.querySelector("form")) return null;
    if (panelHost()) return ui;
    const host = document.createElement("div");
    host.id = "jobpilot-panel-host";
    const shadow = host.attachShadow({ mode: TEST ? "open" : "closed" });
    shadow.innerHTML = `<style>${PANEL_CSS}</style>
      <div class="wrap">
        <header><b>JobPilot</b><span class="state"></span><button class="toggle" title="Minimise">–</button></header>
        <div class="body">
          <div><div class="job"></div><div class="muted where"></div></div>
          <div><span class="badge fit"></span> <span class="muted reason"></span></div>
          <div class="row actions"></div>
          <div class="status"></div>
          <div class="needs"></div>
          <div class="note">JobPilot fills; it never clicks Submit. Review every answer, then submit yourself.</div>
        </div>
      </div>`;
    document.documentElement.appendChild(host);
    const $ = (s) => shadow.querySelector(s);
    Object.assign(ui, {
      host, shadow, wrap: $(".wrap"), job: $(".job"), where: $(".where"), fit: $(".fit"), reason: $(".reason"),
      actions: $(".actions"), status: $(".status"), needs: $(".needs"), state: $(".state"),
    });
    $("header").addEventListener("click", () => ui.wrap.classList.toggle("min"));
    return ui;
  }

  function setFit(fit) {
    if (!ui.fit) return;
    ui.fit.className = `badge fit ${fit ? fit.tone : "neutral"}`;
    ui.fit.textContent = fit ? fit.label : "Fit not checked";
    ui.reason.textContent = fit && fit.reason ? fit.reason : "";
  }

  function setStatus(text, isError) {
    if (!ui.status) return;
    ui.status.textContent = text || "";
    ui.status.className = `status ${isError ? "err" : "muted"}`;
  }

  function button(label, onClick, primary) {
    const b = document.createElement("button");
    b.className = `btn${primary ? " primary" : ""}`;
    b.textContent = label;
    b.addEventListener("click", async (e) => {
      e.stopPropagation();
      b.disabled = true;
      try {
        await onClick();
      } finally {
        b.disabled = false;
      }
    });
    return b;
  }

  function setActions(buttons) {
    if (!ui.actions) return;
    ui.actions.replaceChildren(...buttons);
  }

  function showNeeds(items) {
    if (!ui.needs) return;
    ui.needs.replaceChildren();
    if (!items.length) return;
    const title = document.createElement("div");
    title.className = "muted";
    title.textContent = `Needs you (${items.length}):`;
    const ul = document.createElement("ul");
    for (const it of items) {
      const li = document.createElement("li");
      const a = document.createElement("a");
      a.textContent = it.label.slice(0, 70);
      a.addEventListener("click", () => {
        it.el.scrollIntoView({ block: "center", behavior: "smooth" });
        it.el.focus({ preventScroll: true });
      });
      li.append(a);
      if (it.reason) li.append(` — ${it.reason}`);
      ul.append(li);
    }
    ui.needs.append(title, ul);
  }

  // ------------------------------------------------------------------------------------------------
  // Flow
  // ------------------------------------------------------------------------------------------------

  const state = { jobId: null, match: null, fields: null, filling: false, recorded: false };

  function rememberJob(id) {
    try {
      sessionStorage.setItem(JOB_KEY, JSON.stringify({ id, at: Date.now() }));
    } catch {}
  }
  function rememberedJob() {
    try {
      const v = JSON.parse(sessionStorage.getItem(JOB_KEY) || "null");
      if (v && Date.now() - v.at < 6 * 3600e3) return v.id;
    } catch {}
    return null;
  }
  function hashJob() {
    const m = location.hash.match(/jobpilot=(\d+)/);
    return m ? Number(m[1]) : null;
  }

  async function waitForForm(minFields = 3, timeoutMs = 10000) {
    const started = Date.now();
    while (Date.now() - started < timeoutMs) {
      const fields = readFields();
      if (fields.length >= minFields) return fields;
      await sleep(TEST ? 20 : 400);
    }
    return readFields();
  }

  async function ensureJob() {
    if (state.jobId) return state.jobId;
    setStatus("Saving this job to JobPilot…");
    const res = await api("POST", "/api/extension/import", pageJob());
    if (!res.ok) {
      setStatus(`Could not save the job: ${res.error}`, true);
      return null;
    }
    state.jobId = res.data.job_id;
    rememberJob(state.jobId);
    setFit(res.data.fit);
    renderJob(res.data);
    return state.jobId;
  }

  async function fill() {
    if (state.filling) return;
    state.filling = true;
    const needs = [];
    const filled = [];
    try {
      const fields = await waitForForm();
      if (!fields.length) {
        setStatus("No application form found on this page. Open the 'Apply' form first.", true);
        return;
      }
      const jobId = await ensureJob();
      const profile = (state.match && state.match.fields) || (await api("GET", "/api/extension/profile")).data || {};

      const custom = [];
      const plan = fields.map((f) => ({ f, c: classify(f) }));
      const already = (f) => f.els.length === 1 && f.kind !== "file" && f.kind !== "checkbox" && f.kind !== "radio" && f.els[0].value && f.els[0].value.trim();

      // 1. Standard fields + resume
      setStatus("Filling your details…");
      for (const { f, c } of plan) {
        if (c.group === "standard") {
          if (already(f)) { filled.push(`${f.label} (kept yours)`); continue; }
          const value = profile[c.key];
          if (value) {
            await fillField(f, String(value));
            filled.push(f.label);
          } else if (f.required) {
            needs.push({ label: f.label, el: f.els[0], reason: "not in your profile" });
            mark(f.els[0], "needs", "not in your profile");
          }
        } else if (c.group === "resume") {
          setStatus("Attaching your resume…");
          const r = await attachResume(f);
          if (r.ok) filled.push("Resume");
          else { needs.push({ label: f.label || "Resume", el: f.els[0], reason: r.reason }); mark(f.els[0], "needs", r.reason); }
        } else if (c.group === "user") {
          if (f.required || f.kind !== "file") {
            needs.push({ label: f.label || "File", el: f.els[0], reason: c.reason });
            mark(f.els[0], "needs", c.reason);
          }
        } else if (!already(f)) {
          custom.push(f);
        }
      }

      // 2. Custom questions: one call drafts every answer, then type them in one by one.
      if (custom.length) {
        setStatus(`Writing answers to ${custom.length} question${custom.length > 1 ? "s" : ""}…`);
        const body = {
          job_id: jobId,
          questions: custom.slice(0, 40).map((f) => ({
            id: f.id,
            label: f.label.slice(0, 1000),
            kind: f.kind === "combobox" ? "text" : f.kind,
            options: f.options.map((o) => o.text).slice(0, 200),
            required: Boolean(f.required),
            max_length: f.maxLength,
          })),
        };
        if (!jobId) body.page = pageJob();
        const res = await api("POST", "/api/extension/answers", body);
        const answers = new Map(((res.ok && res.data && res.data.answers) || []).map((a) => [a.id, a]));
        if (!res.ok) setStatus(`Answer writer failed: ${res.error}. Fill the questions yourself.`, true);
        for (const f of custom) {
          const a = answers.get(f.id);
          const el = f.kind === "radio" || f.kind === "checkbox" ? f.els[0] : f.els[0];
          if (a && a.answer) {
            setStatus(`Answering: ${f.label.slice(0, 60)}…`);
            const r = await fillField(f, a.answer);
            if (!r.ok) {
              needs.push({ label: f.label, el, reason: r.reason });
              mark(el, "needs", r.reason);
            } else if (a.needs_user) {
              needs.push({ label: f.label, el, reason: `check this answer: ${a.reason || "review it"}` });
              mark(el, "needs", `check this answer (${a.reason || "review it"})`);
            } else {
              filled.push(f.label);
            }
          } else if (f.required || (a && a.needs_user)) {
            const reason = (a && a.reason) || "answer this yourself";
            needs.push({ label: f.label, el, reason });
            mark(el, "needs", reason);
          }
        }
      }

      showNeeds(needs);
      setStatus(
        needs.length
          ? `Filled ${filled.length} field${filled.length === 1 ? "" : "s"}. ${needs.length} need${needs.length === 1 ? "s" : ""} you (highlighted in amber). Then review and click Submit yourself.`
          : `Filled ${filled.length} field${filled.length === 1 ? "" : "s"}. Review everything, then click Submit yourself.`
      );
      if (jobId) {
        api("POST", "/api/extension/filled", {
          job_id: jobId,
          page_url: location.href.split("#")[0],
          filled_fields: filled.slice(0, 200),
          left_for_user: needs.map((n) => `${n.label}: ${n.reason || ""}`.slice(0, 200)).slice(0, 200),
        });
      }
      if (needs[0]) needs[0].el.scrollIntoView({ block: "center", behavior: TEST ? "auto" : "smooth" });
    } catch (err) {
      setStatus(`Stopped: ${err.message || err}`, true);
    } finally {
      state.filling = false;
      if (window.__jobpilotTestDone) window.__jobpilotTestDone({ filled, needs: needs.map((n) => ({ label: n.label, reason: n.reason })) });
    }
  }

  async function recordApplied(source) {
    if (state.recorded) return;
    const jobId = state.jobId || (await ensureJob());
    if (!jobId) return;
    const res = await api("POST", "/api/extension/applied", { job_id: jobId, page_url: location.href.split("#")[0] });
    if (res.ok) {
      state.recorded = true;
      try { sessionStorage.removeItem(PENDING_KEY); } catch {}
      setFit({ label: "Applied ✓", tone: "good", reason: source === "detected" ? "Recorded after you submitted." : "Marked as applied." });
      setStatus("Recorded in JobPilot. Good luck!");
      setActions([button("Open JobPilot", () => send({ type: "openDashboard" }))]);
    } else {
      setStatus(`Could not record it: ${res.error}`, true);
    }
  }

  // Submission detection: only YOUR click counts (isTrusted). Confirmed by the thank-you page.
  function watchForConfirmation(ms = 30000) {
    const started = Date.now();
    const tick = () => {
      if (state.recorded) return;
      if (CONFIRM_RX.test(document.body.innerText || "") || /confirmation|thank|thanks|submitted|success/i.test(location.pathname)) {
        recordApplied("detected");
        return;
      }
      if (Date.now() - started < ms) setTimeout(tick, 800);
      else if (ui.actions) {
        setStatus("Did your application go through?");
        setActions([button("Yes, I submitted it", () => recordApplied("manual"), true), button("Not yet", async () => setStatus(""))]);
      }
    };
    tick();
  }

  function onUserSubmit() {
    if (!state.jobId || state.recorded) return;
    try { sessionStorage.setItem(PENDING_KEY, JSON.stringify({ id: state.jobId, at: Date.now() })); } catch {}
    setStatus("Submitted? Waiting for the confirmation page…");
    watchForConfirmation();
  }

  document.addEventListener("submit", (e) => { if (e.isTrusted) onUserSubmit(); }, true);
  document.addEventListener(
    "click",
    (e) => {
      if (!e.isTrusted) return;
      const target = e.target.closest && e.target.closest("button, input[type=submit], [role=button]");
      if (target && isSubmitControl(target) && SUBMIT_TEXT_RX.test(clean(target.innerText || target.value || ""))) onUserSubmit();
    },
    true
  );

  function renderJob(row) {
    if (!ui.job) return;
    ui.job.textContent = row ? `${row.title} · ${row.company}` : pageJob().title;
    ui.where.textContent = row ? [row.location, row.remote_type && row.remote_type !== "unknown" ? row.remote_type : null].filter(Boolean).join(" · ") : "Not in JobPilot yet";
    if (row && row.application && row.application.status === "submitted") {
      state.recorded = true;
      setFit({ label: "Applied ✓", tone: "good", reason: "Already recorded as applied." });
    }
  }

  async function checkFit() {
    setStatus("Checking fit against your rules and profile…");
    const res = await api("POST", "/api/extension/fit-check", { ...pageJob(), deep: true });
    if (!res.ok) return setStatus(`Fit check failed: ${res.error}`, true);
    setFit(res.data.fit);
    setStatus(res.data.years_required != null ? `Asks for ${res.data.years_required}+ years.` : "");
  }

  async function init() {
    const settings = await send({ type: "settings" });
    if (settings.ok) SPEED = settings.data.speed;
    const fromDashboard = hashJob();
    state.jobId = fromDashboard || rememberedJob();
    if (fromDashboard) rememberJob(fromDashboard);

    // A pending submission from before a page navigation (e.g. Lever's /thanks page).
    try {
      const pending = JSON.parse(sessionStorage.getItem(PENDING_KEY) || "null");
      if (pending && Date.now() - pending.at < 10 * 60e3) {
        state.jobId = state.jobId || pending.id;
        buildPanel();
        watchForConfirmation(8000);
      }
    } catch {}

    const hasForm = (await waitForForm(1, fromDashboard ? 10000 : 3000)).length > 0;
    if (!hasForm && window.top !== window) return; // an unrelated iframe
    if (!buildPanel()) return;

    const qs = new URLSearchParams({ url: location.href.split("#")[0] });
    if (state.jobId) qs.set("job_id", String(state.jobId));
    const res = await api("GET", `/api/extension/match?${qs}`);
    if (!res.ok) {
      setFit(null);
      setStatus(res.error || "JobPilot API unreachable. Is start.bat running?", true);
      setActions([button("Retry", init, true)]);
      return;
    }
    state.match = res.data;
    const row = res.data.job;
    if (row) {
      state.jobId = row.job_id;
      rememberJob(row.job_id);
      setFit(row.fit);
    } else {
      setFit(null);
    }
    renderJob(row);
    if (state.recorded) {
      setActions([button("Open JobPilot", () => send({ type: "openDashboard" }))]);
      return;
    }

    const actions = [];
    if (hasForm) actions.push(button("Fill this form", fill, true));
    if (!row) actions.push(button("Check fit", checkFit));
    actions.push(button("I submitted it", () => recordApplied("manual")));
    setActions(actions);

    if (!hasForm) {
      const applyLink = document.querySelector("a[href*='/apply'], a[href*='/application'], a.postings-btn");
      setStatus(applyLink ? "Open the application form ('Apply'), and JobPilot will fill it there." : "No form on this page.");
      return;
    }
    if (fromDashboard && settings.ok && settings.data.autoStart && !(row && row.fit && row.fit.tone === "bad")) {
      ui.wrap.classList.remove("min");
      fill();
    } else if (!fromDashboard) {
      ui.wrap.classList.add("min");
      setStatus(row ? "Ready. Click 'Fill this form' when you want to apply." : "This job isn't in JobPilot yet. Check fit or fill it anyway.");
    } else if (row && row.fit && row.fit.tone === "bad") {
      setStatus("JobPilot thinks this is not a fit, so it did not start. You can still fill it.");
    }
  }

  if (TEST) {
    window.__jobpilot = { readFields, classify, isSubmitControl, safeClick, fill, pageJob, init, state };
  }
  init();
})();
