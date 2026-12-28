// LinkedIn assist — injected ONLY when you click "Fill" in the popup, into the LinkedIn tab you have open.
// It types the drafted text into the message box or "Add a note" box YOU opened. It never opens anything,
// never navigates, never clicks Send / Connect, and never runs on its own. You read it and press Send.

(() => {
  const job = window.__JOBPILOT_LI_FILL__;
  if (!job || !job.text) return { ok: false, reason: "nothing to fill" };
  if (!/(^|\.)linkedin\.com$/.test(location.hostname)) return { ok: false, reason: "not a LinkedIn page" };

  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const st = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && st.visibility !== "hidden" && st.display !== "none";
  };
  const isBox = (el) => el && (el.tagName === "TEXTAREA" || (el.isContentEditable && el.getAttribute("contenteditable") !== "false"));

  // The person's first name, if the draft still has {first_name}.
  const firstName = () => {
    if (job.firstName) return job.firstName;
    const sources = [
      document.querySelector(".msg-overlay-bubble-header__title"),
      document.querySelector(".msg-entity-lockup__entity-title"),
      document.querySelector("[role='dialog'] h2"),
      document.querySelector("main h1"),
    ];
    for (const el of sources) {
      const t = (el && el.textContent || "").replace(/^(invite|message)\s+/i, "").replace(/\s+to connect.*$/i, "").trim();
      const first = t.split(/\s+/)[0];
      if (first && /^[A-Za-z\u00C0-\u00FF'-]{2,}$/.test(first)) return first;
    }
    return "";
  };

  // The box: the one you clicked into, else the visible note box (Connect -> Add a note), else the open chat box.
  const candidates = [];
  if (isBox(document.activeElement)) candidates.push(document.activeElement);
  if (job.kind === "note") {
    candidates.push(...document.querySelectorAll("[role='dialog'] textarea, textarea#custom-message, textarea[name='message']"));
  }
  candidates.push(...document.querySelectorAll(".msg-form__contenteditable[contenteditable='true'], [role='textbox'][contenteditable='true']"));
  if (job.kind !== "note") candidates.push(...document.querySelectorAll("[role='dialog'] textarea"));
  const box = candidates.find((el) => isBox(el) && visible(el));
  if (!box) {
    return {
      ok: false,
      reason: job.kind === "note"
        ? "Open the note box first: on their profile click Connect, then Add a note. Then click Fill again."
        : "Open the message box first: on their profile click Message. Then click Fill again.",
    };
  }

  const current = box.tagName === "TEXTAREA" ? box.value : box.innerText;
  if (current && current.trim().length > 0) {
    return { ok: false, reason: "The box already has text. Clear it (or send what's there), then click Fill again." };
  }

  let text = job.text;
  let usedName = "";
  if (text.includes("{first_name}")) {
    usedName = firstName();
    if (!usedName) return { ok: false, reason: "Couldn't read their first name: type it in the popup and click Fill again." };
    text = text.split("{first_name}").join(usedName);
  }
  if (job.maxChars && text.length > job.maxChars) {
    return { ok: false, reason: `The note is ${text.length} characters; LinkedIn allows ${job.maxChars}. Shorten it on the dashboard.` };
  }

  box.focus();
  if (box.tagName === "TEXTAREA") {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
    if (setter) setter.call(box, text); else box.value = text;
    box.dispatchEvent(new Event("input", { bubbles: true }));
    box.dispatchEvent(new Event("change", { bubbles: true }));
  } else {
    // insertText goes through the editor's own input handling, like typing; keeps line breaks.
    const lines = text.split("\n");
    lines.forEach((line, i) => {
      if (i > 0) document.execCommand("insertParagraph");
      if (line) document.execCommand("insertText", false, line);
    });
    if (!box.innerText.trim()) {
      box.textContent = text;
      box.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
    }
  }
  box.style.outline = "2px solid #16a34a";
  box.style.outlineOffset = "2px";
  return { ok: true, usedName, chars: text.length };
})();
