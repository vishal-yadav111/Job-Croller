// Runs ONLY when the user clicks the extension popup / Re-scan button on the active tab.
// Reads the visible job details from this single page (preferring an open job modal over the background list).
// No background crawling, no auto-clicking, no form submission.

(() => {
  const GENERIC_HEADINGS = /^(?:search(?: for)? jobs?|jobs?|careers?|find jobs?|home|sign in|log in|about(?: the job| us)?|apply(?: now)?|overview|description|filters?|saved jobs?|notifications?|messages?)$/i;
  const JOB_BOARD_HOST = /(linkedin|indeed|naukri|glassdoor|greenhouse|lever|ashbyhq|workable|wellfound|angel|ziprecruiter|monster|dice|internshala|foundit|instahyre|cutshort|hirist|iimjobs)\./i;

  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 120 || r.height < 80) return false;
    const s = window.getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity) !== 0;
  };

  const textOf = (el) => {
    if (!el) return "";
    return (el.innerText || el.textContent || "")
      .replace(/\r/g, "")
      .replace(/[ \t]+\n/g, "\n")
      .replace(/\n{3,}/g, "\n\n")
      .trim();
  };

  const firstText = (root, selectors, { skipGeneric = false } = {}) => {
    for (const sel of selectors) {
      const nodes = Array.from(root.querySelectorAll(sel));
      for (const el of nodes) {
        const t = textOf(el).replace(/\n+/g, " ").trim();
        if (!t) continue;
        if (skipGeneric && GENERIC_HEADINGS.test(t)) continue;
        return t;
      }
    }
    return "";
  };

  const firstHref = (root, selectors) => {
    for (const sel of selectors) {
      const el = root.querySelector(sel);
      if (el && el.href && /^https?:/i.test(el.href)) return el.href;
    }
    return "";
  };

  const cleanDomain = (raw) => {
    if (!raw) return "";
    try {
      const host = new URL(raw.startsWith("http") ? raw : `https://${raw}`).hostname.toLowerCase();
      return host.replace(/^www\./, "");
    } catch {
      return raw.trim().toLowerCase().replace(/^www\./, "");
    }
  };

  const findActiveDialog = () => {
    const candidates = Array.from(
      document.querySelectorAll('[role="dialog"], [aria-modal="true"], .ReactModal__Content, [class*="modal" i][class*="content" i], [data-test*="Modal" i]')
    ).filter(isVisible);
    if (!candidates.length) return null;
    // Prefer the largest visible dialog containing job text.
    candidates.sort((a, b) => {
      const sa = textOf(a).length + (a.querySelector("h1, h2") ? 2000 : 0);
      const sb = textOf(b).length + (b.querySelector("h1, h2") ? 2000 : 0);
      return sb - sa;
    });
    return candidates[0];
  };

  function detectRemote(loc, title, jd) {
    const primary = `${loc} ${title}`.toLowerCase();
    if (/\bhybrid\b/.test(primary)) return "hybrid";
    if (/\bremote\b|\bwork from home\b|\bwfh\b|\bhires remotely\b/.test(primary)) return "remote";
    if (/\bon-?site\b|\bin-?office\b|\bonsite\b/.test(primary)) return "onsite";
    const head = (jd || "").slice(0, 1200).toLowerCase();
    if (/\bhybrid\b/.test(head)) return "hybrid";
    if (/\bremote\b|\bhires remotely\b|\bwork from home\b|\bwfh\b/.test(head)) return "remote";
    if (/\bon-?site\b|\bin-?office\b|\bonsite\b/.test(head)) return "onsite";
    return "unknown";
  }

  function stripFormTail(text) {
    // Drop Wellfound/ATS side-panel application form questions if they got captured inside the modal text.
    const markers = [
      /\n\s*Write a note to [^\n]+/i,
      /\n\s*Apply to [^\n]+/i,
      /\n\s*Your application will be submitted/i,
      /\n\s*Describe one thing from your past work/i,
      /\n\s*Do you speak English fluently/i,
    ];
    let out = text;
    for (const rx of markers) {
      const m = out.match(rx);
      if (m && m.index && m.index > 120) {
        out = out.slice(0, m.index).trim();
      }
    }
    return out;
  }

  function extractLabeledValue(text, labelRx) {
    const m = text.match(new RegExp(`${labelRx}\\s*[:\\n]+\\s*([^\\n]+(?:\\n[^\\n]{2,80})?)`, "i"));
    if (!m) return "";
    let val = m[1].split(/\n/)[0].trim();
    // If Wellfound wraps countries across 2 lines (e.g. "Spain - Turkey - Romania - Poland - Ukraine -\nSerbia")
    if (m[1].includes("\n") && /[-•,]\s*$/.test(val)) {
      const next = m[1].split(/\n/)[1].trim();
      if (next && !/^(relocation|visa|salary|about|posted|apply|share|save)\b/i.test(next)) {
        val = `${val} ${next}`.replace(/\s+/g, " ").trim();
      }
    }
    return val.replace(/\s+/g, " ").slice(0, 200);
  }

  function extractWellfound(scope) {
    const rootText = textOf(scope);
    const cleaned = stripFormTail(rootText);
    const lines = cleaned.split("\n").map((l) => l.trim()).filter(Boolean);

    // Title: best non-generic h1/h2 inside the modal/detail pane (excluding "About the job" / "Search for jobs").
    let title = "";
    const headings = Array.from(scope.querySelectorAll("h1, h2")).filter(isVisible);
    for (const h of headings) {
      const t = textOf(h).replace(/\n+/g, " ").trim();
      if (!t || t.length < 3 || t.length > 140) continue;
      if (GENERIC_HEADINGS.test(t)) continue;
      title = t;
      break;
    }

    // Company: look for /company/<slug> link inside the modal first, or line before "Actively Hiring".
    let company_name = "";
    const compLink = Array.from(scope.querySelectorAll('a[href*="/company/"]')).find((a) => {
      const t = textOf(a).trim();
      return t && t.length >= 2 && t.length <= 80 && !/view|jobs?|follow|share|save/i.test(t);
    });
    if (compLink) {
      company_name = textOf(compLink).split("\n")[0].replace(/\s*•?\s*Actively Hiring.*$/i, "").trim();
    }
    if (!company_name) {
      const activelyLine = lines.find((l) => /actively hiring/i.test(l));
      if (activelyLine) {
        company_name = activelyLine.replace(/[•·|]?\s*actively hiring.*$/i, "").trim();
      }
    }
    if (!company_name) {
      const noteMatch = rootText.match(/Write a note to ([^\n]+?) to let them know/i)
        || rootText.match(/What do you bring to this role at ([^?\n]+)\?/i);
      if (noteMatch) company_name = noteMatch[1].trim();
    }

    // Metadata fields visible in Wellfound's header card
    const hires_in = extractLabeledValue(cleaned, "Hires remotely in");
    const relocation = extractLabeledValue(cleaned, "Relocation");
    const visa_sponsorship = extractLabeledValue(cleaned, "Visa Sponsorship");
    const posted = (cleaned.match(/Posted:\s*([^\n•|]+)/i) || [])[1]?.trim() || "";
    const salary = (cleaned.match(/([€$£₹]\s?\d[\d.,]*k?\s*[–-]\s*[€$£₹]?\s?\d[\d.,]*k?)/i) || [])[1]?.trim() || "";

    // Location line: e.g. "€48k – €120k | Remote (Spain • Turkey +4) | Full Time"
    let location_text = "";
    const metaLine = lines.find((l) => /\b(remote|hybrid|on-?site|in-?office)\b/i.test(l) && l.includes("|") && !l.toLowerCase().startsWith(title.toLowerCase()));
    if (metaLine) {
      const locPart = metaLine.split("|").map((p) => p.trim()).find((p) => /\b(remote|hybrid|on-?site|in-?office)\b/i.test(p));
      if (locPart) location_text = locPart.replace(/\+\d+\s*\)/, ")").trim();
    }
    if (hires_in) {
      location_text = location_text ? `${location_text} — ${hires_in}` : `Remote (${hires_in})`;
    }

    // JD text: start at "About the job" when present, prepend the clean metadata summary so backend sees it!
    const aboutIdx = cleaned.search(/\n\s*About the job\b/i);
    const bodyText = aboutIdx >= 0 ? cleaned.slice(aboutIdx).trim() : cleaned;
    const headerLines = [
      title && `Role: ${title}`,
      company_name && `Company: ${company_name}`,
      location_text && `Location: ${location_text}`,
      salary && `Salary: ${salary}`,
      hires_in && `Hires remotely in: ${hires_in}`,
      relocation && `Relocation: ${relocation}`,
      visa_sponsorship && `Visa Sponsorship: ${visa_sponsorship}`,
      posted && `Posted: ${posted}`,
    ].filter(Boolean);
    const jd_text = `${headerLines.join("\n")}\n\n${bodyText}`.trim();

    return {
      title,
      company_name,
      company_domain: "",
      location: location_text,
      hires_in,
      relocation,
      visa_sponsorship,
      salary,
      posted,
      jd_text,
      apply_url: location.href,
    };
  }

  function fromJsonLd() {
    const scripts = Array.from(document.querySelectorAll('script[type="application/ld+json"]'));
    for (const s of scripts) {
      try {
        const parsed = JSON.parse(s.textContent || "");
        const items = Array.isArray(parsed) ? parsed : parsed["@graph"] ? parsed["@graph"] : [parsed];
        for (const item of items) {
          if (item && (item["@type"] === "JobPosting" || (Array.isArray(item["@type"]) && item["@type"].includes("JobPosting")))) {
            const loc = item.jobLocation;
            const addr = Array.isArray(loc) ? loc[0]?.address : loc?.address;
            const location = [addr?.addressLocality, addr?.addressRegion, addr?.addressCountry].filter(Boolean).join(", ");
            const org = item.hiringOrganization || {};
            const tmp = document.createElement("div");
            tmp.innerHTML = item.description || "";
            return {
              title: (item.title || "").trim(),
              company_name: (org.name || "").trim(),
              company_domain: org.sameAs ? cleanDomain(org.sameAs) : "",
              location,
              remote_type: item.jobLocationType === "TELECOMMUTE" ? "remote" : "unknown",
              jd_text: textOf(tmp),
            };
          }
        }
      } catch {
        // ignore invalid JSON-LD
      }
    }
    return {};
  }

  const host = location.hostname.toLowerCase();
  const dialog = findActiveDialog();
  const scope = dialog || document;
  const ld = dialog ? {} : fromJsonLd(); // JSON-LD belongs to the full page, not a modal overlay!

  let title = ld.title || "";
  let company_name = ld.company_name || "";
  let company_domain = ld.company_domain || "";
  let location_text = ld.location || "";
  let jd_text = ld.jd_text || "";
  let apply_url = location.href;
  let hires_in = "";
  let relocation = "";
  let visa_sponsorship = "";
  let salary = "";
  let posted = "";

  if (host.includes("wellfound.com") || host.includes("angel.co")) {
    const wfScope =
      dialog ||
      Array.from(document.querySelectorAll("main, [class*='job' i], section")).find((el) =>
        isVisible(el) && /About the job/i.test(el.textContent || "")
      ) ||
      document.body;
    const wf = extractWellfound(wfScope);
    ({ title, company_name, company_domain, location: location_text, hires_in, relocation, visa_sponsorship, salary, posted, jd_text, apply_url } = wf);
  } else if (host.includes("linkedin.com")) {
    title = title || firstText(scope, [
      ".job-details-jobs-unified-top-card__job-title h1",
      ".job-details-jobs-unified-top-card__job-title",
      ".jobs-unified-top-card__job-title",
      ".top-card-layout__title",
      "h1",
    ], { skipGeneric: true });
    company_name = company_name || firstText(scope, [
      ".job-details-jobs-unified-top-card__company-name a",
      ".job-details-jobs-unified-top-card__company-name",
      ".jobs-unified-top-card__company-name a",
      ".topcard__org-name-link",
    ]);
    location_text = location_text || firstText(scope, [
      ".job-details-jobs-unified-top-card__primary-description-container span",
      ".job-details-jobs-unified-top-card__bullet",
      ".topcard__flavor--bullet",
    ]);
    jd_text = jd_text || firstText(scope, [
      "#job-details",
      ".jobs-description__content",
      ".show-more-less-html__markup",
    ]);
    apply_url = firstHref(scope, [".jobs-apply-button--top-card a", ".apply-button a"]) || location.href;
  } else if (host.includes("indeed.")) {
    title = title || firstText(scope, ['[data-testid="jobsearch-JobInfoHeader-title"]', ".jobsearch-JobInfoHeader-title", "h1"], { skipGeneric: true });
    company_name = company_name || firstText(scope, ['[data-testid="inlineHeader-companyName"]', ".jobsearch-InlineCompanyRating div"]);
    location_text = location_text || firstText(scope, ['[data-testid="inlineHeader-companyLocation"]', '[data-testid="job-location"]']);
    jd_text = jd_text || firstText(scope, ["#jobDescriptionText", ".jobsearch-jobDescriptionText"]);
  } else if (host.includes("naukri.com")) {
    title = title || firstText(scope, [".styles_jd-header-title__rZwM1", "h1.jd-header-title", "h1"], { skipGeneric: true });
    company_name = company_name || firstText(scope, [".styles_jd-header-comp-name__MvqAI a", ".jd-header-comp-name a"]);
    location_text = location_text || firstText(scope, [".styles_jhc__location__W_pVs", ".loc"]);
    jd_text = jd_text || firstText(scope, [".styles_JDC__dang-inner-html__h0K4t", ".dang-inner-html"]);
  } else if (host.includes("glassdoor.")) {
    title = title || firstText(scope, ['[data-test="job-title"]', ".JobDetails_jobTitle__Rw_gn", "h1"], { skipGeneric: true });
    company_name = company_name || firstText(scope, ['[data-test="employerName"]', ".EmployerProfile_employerName__Xemli"]);
    location_text = location_text || firstText(scope, ['[data-test="location"]', ".JobDetails_location__mSg5h"]);
    jd_text = jd_text || firstText(scope, ['[data-test="jobDescriptionContent"]', ".JobDetails_jobDescription__uW_fK"]);
  } else if (host.includes("greenhouse.io")) {
    title = title || firstText(scope, [".app-title", "h1"], { skipGeneric: true });
    company_name = company_name || firstText(scope, [".company-name"]).replace(/^at\s+/i, "");
    location_text = location_text || firstText(scope, [".location"]);
    jd_text = jd_text || firstText(scope, ["#content", ".job-post"]);
  } else if (host.includes("lever.co")) {
    title = title || firstText(scope, [".posting-headline h2", "h1"], { skipGeneric: true });
    const parts = location.pathname.split("/").filter(Boolean);
    company_name = company_name || (parts[0] ? parts[0].replace(/-/g, " ") : "");
    location_text = location_text || firstText(scope, [".posting-categories .location"]);
    jd_text = jd_text || firstText(scope, [".section-wrapper.page-full-width", ".content"]);
  } else if (host.includes("ashbyhq.com")) {
    title = title || firstText(scope, ["h1"], { skipGeneric: true });
    const parts = location.pathname.split("/").filter(Boolean);
    company_name = company_name || (parts[0] ? parts[0].replace(/-/g, " ") : "");
    jd_text = jd_text || firstText(scope, ["main", "article"]);
  } else if (host.includes("workable.com")) {
    title = title || firstText(scope, ['[data-ui="job-title"]', "h1"], { skipGeneric: true });
    company_name = company_name || firstText(scope, ['[data-ui="company-name"]']);
    location_text = location_text || firstText(scope, ['[data-ui="job-location"]']);
    jd_text = jd_text || firstText(scope, ['[data-ui="job-description"]', "main"]);
  }

  // Safe generic fallbacks (never pick generic headings like "Search for jobs")
  title = title || firstText(scope, ["h1", "h2"], { skipGeneric: true });
  if (!title) {
    const docPart = document.title.split(/[|\-–]/)[0].trim();
    if (!GENERIC_HEADINGS.test(docPart)) title = docPart;
  }
  if (!company_domain && !JOB_BOARD_HOST.test(host)) {
    company_domain = host.replace(/^www\./, "");
  }
  if (!jd_text) {
    const main = dialog || document.querySelector("main, article, [role='main']") || document.body;
    jd_text = stripFormTail(textOf(main)).slice(0, 20000);
  }
  if (JOB_BOARD_HOST.test(company_domain)) {
    company_domain = "";
  }
  if (!hires_in) hires_in = extractLabeledValue(jd_text, "Hires remotely in");
  if (!relocation) relocation = extractLabeledValue(jd_text, "Relocation");
  if (!visa_sponsorship) visa_sponsorship = extractLabeledValue(jd_text, "Visa Sponsorship");

  const remote_type =
    ld.remote_type && ld.remote_type !== "unknown"
      ? ld.remote_type
      : detectRemote(location_text || hires_in, title, jd_text);

  return {
    title: (title || "").slice(0, 250),
    company_name: (company_name || "").slice(0, 150),
    company_domain,
    location: (location_text || "").slice(0, 250),
    remote_type,
    hires_in,
    relocation,
    visa_sponsorship,
    salary,
    posted,
    source_url: location.href,
    apply_url,
    jd_text: (jd_text || "").slice(0, 20000),
  };
})();
