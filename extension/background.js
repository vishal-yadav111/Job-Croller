// JobPilot Apply Assistant — service worker.
// Talks to your local JobPilot API on behalf of the content script (no CORS, token stays in extension storage).
// It only forwards calls to /api/extension/* and only from the supported application sites.

const DEFAULTS = {
  apiBase: "http://localhost:8000",
  dashboardUrl: "http://localhost:3000",
  token: "",
  speed: "visible", // "visible" types field by field so you can watch; "fast" fills instantly
  autoStart: true, // start filling automatically when the page was opened from the JobPilot Apply page
};

const SUPPORTED_HOSTS = new Set([
  "boards.greenhouse.io",
  "job-boards.greenhouse.io",
  "boards.eu.greenhouse.io",
  "job-boards.eu.greenhouse.io",
  "jobs.lever.co",
  "jobs.eu.lever.co",
  "jobs.ashbyhq.com",
  "apply.workable.com",
]);

async function getSettings() {
  const stored = await chrome.storage.sync.get(Object.keys(DEFAULTS));
  return { ...DEFAULTS, ...stored };
}

function allowedSender(sender) {
  if (sender.id !== chrome.runtime.id) return false;
  if (!sender.url) return false;
  if (sender.url.startsWith(`chrome-extension://${chrome.runtime.id}/`)) return true;
  try {
    return SUPPORTED_HOSTS.has(new URL(sender.url).hostname);
  } catch {
    return false;
  }
}

function headers(s, json) {
  const h = {};
  if (json) h["Content-Type"] = "application/json";
  if (s.token) h["Authorization"] = `Bearer ${s.token}`;
  return h;
}

function toBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunk));
  }
  return btoa(binary);
}

async function apiCall(s, method, path, body) {
  if (typeof path !== "string" || !(path.startsWith("/api/extension/") || path === "/health")) {
    return { ok: false, status: 0, error: "path not allowed" };
  }
  if (!["GET", "POST"].includes(method)) return { ok: false, status: 0, error: "method not allowed" };
  const res = await fetch(s.apiBase.replace(/\/$/, "") + path, {
    method,
    headers: headers(s, body !== undefined),
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  return { ok: res.ok, status: res.status, data, error: res.ok ? null : (data && data.detail) || res.statusText };
}

async function handle(msg, sender) {
  if (!allowedSender(sender)) return { ok: false, status: 0, error: "sender not allowed" };
  const s = await getSettings();
  switch (msg && msg.type) {
    case "settings":
      return { ok: true, data: { speed: s.speed, autoStart: s.autoStart, apiBase: s.apiBase, dashboardUrl: s.dashboardUrl } };
    case "api":
      return apiCall(s, msg.method || "GET", msg.path, msg.body);
    case "resume": {
      const res = await fetch(s.apiBase.replace(/\/$/, "") + "/api/extension/resume", { headers: headers(s, false) });
      if (!res.ok) return { ok: false, status: res.status, error: res.status === 404 ? "no resume file" : res.statusText };
      const disposition = res.headers.get("content-disposition") || "";
      const name = (disposition.match(/filename="?([^";]+)"?/) || [])[1] || "resume.pdf";
      const type = res.headers.get("content-type") || "application/pdf";
      return { ok: true, data: { name, type, base64: toBase64(await res.arrayBuffer()) } };
    }
    case "openDashboard":
      await chrome.tabs.create({ url: s.dashboardUrl.replace(/\/$/, "") + "/apply" });
      return { ok: true };
    default:
      return { ok: false, status: 0, error: "unknown message" };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  handle(msg, sender).then(sendResponse, (err) =>
    sendResponse({ ok: false, status: 0, error: `JobPilot API unreachable (${err && err.message ? err.message : err}). Is start.bat running?` })
  );
  return true; // async response
});
