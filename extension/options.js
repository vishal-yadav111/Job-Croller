const DEFAULTS = { apiBase: "http://localhost:8000", dashboardUrl: "http://localhost:3000", token: "", speed: "visible", autoStart: true };
const $ = (id) => document.getElementById(id);

async function load() {
  const s = { ...DEFAULTS, ...(await chrome.storage.sync.get(Object.keys(DEFAULTS))) };
  $("apiBase").value = s.apiBase;
  $("dashboardUrl").value = s.dashboardUrl;
  $("token").value = s.token;
  $("speed").value = s.speed;
  $("autoStart").checked = s.autoStart;
}

function localUrl(value, fallback) {
  const v = (value || "").trim().replace(/\/$/, "") || fallback;
  const u = new URL(v);
  if (!["localhost", "127.0.0.1"].includes(u.hostname)) throw new Error("Use your local JobPilot (localhost or 127.0.0.1).");
  return v;
}

$("save").addEventListener("click", async () => {
  const status = $("status");
  try {
    const s = {
      apiBase: localUrl($("apiBase").value, DEFAULTS.apiBase),
      dashboardUrl: localUrl($("dashboardUrl").value, DEFAULTS.dashboardUrl),
      token: $("token").value.trim(),
      speed: $("speed").value,
      autoStart: $("autoStart").checked,
    };
    await chrome.storage.sync.set(s);
    const res = await fetch(s.apiBase + "/api/extension/profile", { headers: s.token ? { Authorization: `Bearer ${s.token}` } : {} });
    if (res.ok) {
      const p = await res.json();
      status.className = "ok";
      status.textContent = `Saved. Connected as ${p.full_name || "your profile"}${p.resume_available ? " · resume found" : " · no resume at data/resume.pdf"}.`;
    } else {
      status.className = "err";
      status.textContent = res.status === 401 ? "Saved, but the API token is wrong." : `Saved, but the API answered ${res.status}.`;
    }
  } catch (err) {
    status.className = "err";
    status.textContent = err.message.includes("fetch") ? "Saved, but JobPilot is not running (start.bat)." : err.message;
  }
});

load();
