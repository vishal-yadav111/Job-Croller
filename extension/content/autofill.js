// Safe form autofill — injected ONLY when the user clicks "Autofill form".
// Highlights filled fields (green) and unfillable required fields (amber). NEVER clicks Submit.

(() => {
  const payload = window.__JOBPILOT_AUTOFILL__;
  if (!payload || !payload.fields) {
    return { filled: 0, needsReview: 0, error: "missing autofill payload" };
  }

  const fields = payload.fields;
  const answers = payload.answers || {};
  const nativeInputSetter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")?.set;
  const nativeAreaSetter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;

  const setVal = (el, value) => {
    if (!value) return false;
    el.focus();
    if (el instanceof HTMLTextAreaElement && nativeAreaSetter) {
      nativeAreaSetter.call(el, value);
    } else if (el instanceof HTMLInputElement && nativeInputSetter) {
      nativeInputSetter.call(el, value);
    } else {
      el.value = value;
    }
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    el.style.outline = "2px solid #16a34a";
    el.style.outlineOffset = "1px";
    return true;
  };

  const hintFor = (el) => {
    const id = el.id ? document.querySelector(`label[for="${CSS.escape(el.id)}"]`) : null;
    const parentLabel = el.closest("label");
    return [
      el.getAttribute("name"),
      el.getAttribute("id"),
      el.getAttribute("placeholder"),
      el.getAttribute("aria-label"),
      el.getAttribute("autocomplete"),
      id?.textContent,
      parentLabel?.textContent,
    ]
      .filter(Boolean)
      .join(" ")
      .toLowerCase();
  };

  const rules = [
    [/\bfirst[\s_-]*name\b|given[\s_-]*name/, fields.first_name],
    [/\blast[\s_-]*name\b|family[\s_-]*name|surname/, fields.last_name],
    [/\bfull[\s_-]*name\b|\byour[\s_-]*name\b|^name$/, fields.full_name],
    [/\be-?mail\b/, fields.email],
    [/\bphone\b|\bmobile\b|\btel\b/, fields.phone],
    [/\blinkedin\b/, fields.linkedin],
    [/\bgithub\b/, fields.github],
    [/\bportfolio\b|\bwebsite\b|\bpersonal[\s_-]*site\b|\bblog\b/, fields.website],
    [/\blocation\b|\bcity\b|\bcurrent[\s_-]*address\b/, fields.location],
    [/\byears?.*experience\b|\bexperience.*years?\b|\byoe\b/, fields.years_experience],
    [/\bcurrent[\s_-]*title\b|\bheadline\b|\bcurrent[\s_-]*role\b/, fields.current_title],
    [/\bwhy.*(role|company|interest|join|fit|us)\b|\bcover[\s_-]*letter\b|\badditional[\s_-]*(info|notes?)\b/, answers.why_this_role],
  ];

  let filled = 0;
  let needsReview = 0;
  let resumeAttached = false;

  // Attach the resume (tailored for this job when you made one) to the form's resume field. Filling a file
  // field is still just filling: you see it, can remove it, and you click Submit yourself.
  const resumeFile = (() => {
    const r = payload.resume;
    if (!r || !r.base64) return null;
    try {
      const bytes = Uint8Array.from(atob(r.base64), (ch) => ch.charCodeAt(0));
      return new File([bytes], r.name || "resume.pdf", { type: r.type || "application/pdf" });
    } catch {
      return null;
    }
  })();
  const fileInputs = Array.from(document.querySelectorAll('input[type="file"]')).filter((el) => !el.disabled);
  const isResumeField = (el) => /resume|\bcv\b|curriculum/.test(hintFor(el)) && !/cover|photo|picture|avatar|transcript/.test(hintFor(el));
  const resumeTarget = fileInputs.find(isResumeField) ||
    (fileInputs.length === 1 && !/cover|photo|picture|avatar|transcript/.test(hintFor(fileInputs[0])) ? fileInputs[0] : null);
  if (resumeFile && resumeTarget && !(resumeTarget.files && resumeTarget.files.length)) {
    try {
      const dt = new DataTransfer();
      dt.items.add(resumeFile);
      resumeTarget.files = dt.files;
      resumeTarget.dispatchEvent(new Event("input", { bubbles: true }));
      resumeTarget.dispatchEvent(new Event("change", { bubbles: true }));
      resumeTarget.style.outline = "2px solid #16a34a";
      resumeTarget.style.outlineOffset = "1px";
      resumeAttached = true;
      filled += 1;
    } catch {
      resumeAttached = false;
    }
  }

  const controls = Array.from(document.querySelectorAll("input, textarea")).filter((el) => {
    if (el.disabled || el.readOnly) return false;
    const type = (el.getAttribute("type") || "text").toLowerCase();
    if (["hidden", "submit", "button", "reset", "image", "password"].includes(type)) return false;
    return true;
  });

  for (const el of controls) {
    const type = (el.getAttribute("type") || "text").toLowerCase();
    if (type === "file") {
      if (el === resumeTarget && resumeAttached) continue;
      if (el.required) {
        el.style.outline = "2px dashed #d97706";
        needsReview += 1;
      }
      continue;
    }
    if (el.value && el.value.trim().length > 0) continue; // don't overwrite user input
    const hint = hintFor(el);
    let matched = false;
    for (const [rx, value] of rules) {
      if (value && rx.test(hint)) {
        if (el instanceof HTMLTextAreaElement && !rx.source.includes("why") && !rx.source.includes("cover") && !rx.source.includes("additional")) {
          continue;
        }
        if (setVal(el, String(value))) {
          filled += 1;
          matched = true;
          break;
        }
      }
    }
    if (!matched && el.required) {
      el.style.outline = "2px dashed #d97706";
      needsReview += 1;
    }
  }

  // Dismissible review banner — never auto-submits.
  const old = document.getElementById("jobpilot-review-banner");
  if (old) old.remove();
  const banner = document.createElement("div");
  banner.id = "jobpilot-review-banner";
  banner.style.cssText =
    "position:fixed;top:12px;right:12px;z-index:2147483647;background:#0f172a;color:#fff;" +
    "padding:10px 14px;border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.22);" +
    "font:13px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;max-width:320px;display:flex;gap:10px;align-items:flex-start;";
  const msg = document.createElement("div");
  msg.textContent = `JobPilot filled ${filled} field(s)` + (resumeAttached ? ` including your resume (${resumeFile.name})` : "") +
    (needsReview ? `, ${needsReview} required field(s) need you` : "") +
    (resumeAttached ? ". Review everything" : ". Review everything, attach your resume if needed,") + " and click Submit yourself.";
  const close = document.createElement("button");
  close.textContent = "×";
  close.style.cssText = "background:none;border:0;color:#cbd5e1;font-size:18px;cursor:pointer;line-height:1;";
  close.onclick = () => banner.remove();
  banner.append(msg, close);
  document.body.appendChild(banner);

  return { filled, needsReview, resumeAttached };
})();
