// Runs ONLY when you open the popup or click "Re-scan page", on the active tab only.
// Reads the job details that are visible on THIS page (an open job modal first, then the job panel, then the page).
// No navigation, no scrolling, no clicking, no crawling of other pages, no form submission.

(() => {
  const GENERIC_TITLE = /^(?:\(\d+\)\s*)?(?:search(?: for)? jobs?|jobs?(?: search| based on your preferences)?|careers?|find jobs?|home|feed|sign in|log ?in|join now|about(?: the job| the company| us)?|apply(?: now)?|easy apply|overview|description|filters?|saved jobs?|my jobs|\d+\s+notifications?|notifications?|messag(?:es|ing)|people|top job picks for you|recommended for you|more jobs|similar jobs|job details?|show more|show less|linkedin|indeed|naukri|glassdoor)$/i;
  const JOB_BOARD_HOST = /(?:^|\.)(?:linkedin|indeed|naukri|glassdoor|greenhouse|lever|ashbyhq|workable|smartrecruiters|recruitee|wellfound|angel|ziprecruiter|monster|dice|internshala|foundit|instahyre|cutshort|hirist|iimjobs|hasjob|shine|apna|workindia|timesjobs|myworkdayjobs|bamboohr|breezy|keka|darwinbox|zohorecruit|freshteam|teamtailor|ycombinator|google|bit|lnkd|t)\./i;
  const HIDDEN_CLASS = /\b(?:visually-hidden|sr-only|a11y-text|screen-reader|hidden-visually|artdeco-visually-hidden)\b/i;
  // Extension scripts run in an isolated world, so the page itself cannot set __JOBPILOT_PAGE_URL__ (tests can).
  const pageUrl = new URL(window.__JOBPILOT_PAGE_URL__ || window.location.href);
  const href = pageUrl.href;
  const host = pageUrl.hostname.toLowerCase();

  const visible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    const r = el.getBoundingClientRect();
    if (r.width < 4 || r.height < 4) return false;
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      if (n.getAttribute && n.getAttribute("aria-hidden") === "true") return false;
      if (HIDDEN_CLASS.test(n.className && typeof n.className === "string" ? n.className : "")) return false;
    }
    const s = window.getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden" && Number(s.opacity) !== 0;
  };
  const bigEnough = (el) => {
    const r = el.getBoundingClientRect();
    return r.width >= 120 && r.height >= 80;
  };
  const textOf = (el) =>
    el ? (el.innerText || el.textContent || "").replace(/\r/g, "").replace(/[ \t]+\n/g, "\n").replace(/\n{3,}/g, "\n\n").trim() : "";
  const oneLine = (t) => (t || "").replace(/\s+/g, " ").trim();
  const fontSize = (el) => parseFloat(window.getComputedStyle(el).fontSize) || 0;

  const firstText = (root, selectors, { generic = false, max = 300 } = {}) => {
    for (const sel of selectors) {
      for (const el of root.querySelectorAll(sel)) {
        if (!visible(el)) continue;
        const t = oneLine(textOf(el));
        if (!t || t.length > max) continue;
        if (generic && GENERIC_TITLE.test(t)) continue;
        return t;
      }
    }
    return "";
  };
  const firstBlock = (root, selectors, min = 80) => {
    for (const sel of selectors) {
      for (const el of root.querySelectorAll(sel)) {
        const t = textOf(el);
        if (t.length >= min) return t;
      }
    }
    return "";
  };
  const registrable = (hostname) => {
    const labels = (hostname || "").toLowerCase().replace(/^www\./, "").split(".").filter(Boolean);
    if (labels.length >= 3 && ["co", "com", "org", "net", "ac", "gov", "edu"].includes(labels[labels.length - 2]) && labels[labels.length - 1].length === 2) {
      return labels.slice(-3).join(".");
    }
    return labels.slice(-2).join(".");
  };
  const domainOf = (url) => {
    try {
      return registrable(new URL(url, href).hostname);
    } catch {
      return "";
    }
  };
  const companyDomainOk = (d) => !!d && d.includes(".") && !JOB_BOARD_HOST.test(`.${d}`) && !JOB_BOARD_HOST.test(d);

  // Largest visible heading-like text inside root: on a job page the job title is the biggest text.
  function biggestHeading(root, extraSelectors = []) {
    const nodes = root.querySelectorAll(["h1", "h2", "h3", "[class*='title' i]", "[data-testid*='title' i]", ...extraSelectors].join(","));
    let best = null;
    for (const el of nodes) {
      if (!visible(el)) continue;
      const t = oneLine(textOf(el));
      if (t.length < 3 || t.length > 160 || GENERIC_TITLE.test(t) || /notification|messag|search results|sign in/i.test(t)) continue;
      if (el.closest("header nav, nav, [role='navigation'], footer, [role='banner'] nav")) continue;
      const score = fontSize(el) * 10 + (el.tagName === "H1" ? 5 : el.tagName === "H2" ? 3 : 0);
      if (!best || score > best.score) best = { t, score };
    }
    return best ? best.t : "";
  }

  // "(3) Full Stack Developer – AI | Praxora | LinkedIn" -> {title, company}
  function fromDocumentTitle() {
    const raw = document.title.replace(/^\(\d+\)\s*/, "").trim();
    const parts = raw.split(/\s+\|\s+/).map((p) => p.trim()).filter(Boolean);
    if (parts.length >= 3 && !GENERIC_TITLE.test(parts[0])) return { title: parts[0], company: parts[1] };
    const m = raw.match(/^(.+?)\s+(?:at|-|–)\s+(.+?)(?:\s+[|–-]\s+.+)?$/);
    if (m && !GENERIC_TITLE.test(m[1])) return { title: m[1].trim(), company: m[2].trim() };
    return { title: parts[0] && !GENERIC_TITLE.test(parts[0]) ? parts[0] : "", company: "" };
  }

  function metaContent(...names) {
    for (const n of names) {
      const el = document.querySelector(`meta[property="${n}"], meta[name="${n}"]`);
      const v = el && el.getAttribute("content");
      if (v && v.trim()) return v.trim();
    }
    return "";
  }

  function fromJsonLd() {
    for (const s of document.querySelectorAll('script[type="application/ld+json"]')) {
      let parsed;
      try {
        parsed = JSON.parse(s.textContent || "");
      } catch {
        continue;
      }
      const items = Array.isArray(parsed) ? parsed : parsed["@graph"] ? parsed["@graph"] : [parsed];
      for (const item of items) {
        const type = item && item["@type"];
        if (!(type === "JobPosting" || (Array.isArray(type) && type.includes("JobPosting")))) continue;
        const locs = Array.isArray(item.jobLocation) ? item.jobLocation : item.jobLocation ? [item.jobLocation] : [];
        const location = locs
          .map((l) => {
            const a = l.address || {};
            return [a.addressLocality, a.addressRegion, typeof a.addressCountry === "string" ? a.addressCountry : a.addressCountry?.name].filter(Boolean).join(", ");
          })
          .filter(Boolean)
          .join(" / ");
        const org = item.hiringOrganization || {};
        const tmp = document.createElement("div");
        tmp.innerHTML = String(item.description || "").replace(/<\/(?:p|li|div|h[1-6]|ul|ol|tr)>|<br\s*\/?>/gi, "$&\n");
        const salary = item.baseSalary?.value
          ? [item.baseSalary.currency, item.baseSalary.value.minValue, item.baseSalary.value.maxValue && `- ${item.baseSalary.value.maxValue}`, item.baseSalary.value.unitText].filter(Boolean).join(" ")
          : "";
        const exp = item.experienceRequirements;
        return {
          title: oneLine(item.title || ""),
          company_name: oneLine(org.name || ""),
          company_domain: companyDomainOk(domainOf(org.sameAs || org.url || "")) ? domainOf(org.sameAs || org.url) : "",
          location: item.jobLocationType === "TELECOMMUTE" && !location ? "Remote" : location,
          remote_type: item.jobLocationType === "TELECOMMUTE" ? "remote" : "",
          jd_text: textOf(tmp),
          posted: item.datePosted || "",
          employment_type: Array.isArray(item.employmentType) ? item.employmentType.join(", ") : item.employmentType || "",
          salary,
          experience: typeof exp === "string" ? exp : exp?.monthsOfExperience ? `${Math.round(exp.monthsOfExperience / 12)} years` : "",
        };
      }
    }
    return null;
  }

  function findActiveDialog() {
    const candidates = Array.from(
      document.querySelectorAll('[role="dialog"], [aria-modal="true"], .ReactModal__Content, [class*="modal" i][class*="content" i], [data-test*="Modal" i]')
    ).filter((el) => visible(el) && bigEnough(el) && textOf(el).length > 300);
    candidates.sort((a, b) => textOf(b).length - textOf(a).length);
    return candidates[0] || null;
  }

  // Text after a section heading such as "About the job", up to the next big section.
  function sectionText(root, headingRx, stopRx) {
    for (const h of root.querySelectorAll("h1, h2, h3, h4, strong, span, div")) {
      if (h.children.length > 2) continue;
      const t = oneLine(textOf(h));
      if (!headingRx.test(t) || t.length > 40) continue;
      let box = h.parentElement;
      for (let i = 0; i < 6 && box && textOf(box).length < t.length + 200; i++) box = box.parentElement;
      if (!box) continue;
      let body = textOf(box);
      const at = body.search(headingRx);
      if (at >= 0) body = body.slice(at).replace(headingRx, "").trim();
      const stop = body.search(stopRx);
      if (stop > 150) body = body.slice(0, stop).trim();
      body = body.replace(/\n\s*(?:…\s*)?(?:show|see) (?:more|less)\s*$/i, "").trim();
      if (body.length >= 80) return body;
    }
    return "";
  }

  function emailsIn(text) {
    return Array.from(new Set((text.match(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g) || []).map((e) => e.toLowerCase())));
  }

  // On ATS / career pages the company's own site is linked as "Home page", "Website" or via the logo.
  function companySiteLink(root) {
    for (const a of root.querySelectorAll("a[href^='http']")) {
      const label = oneLine(`${textOf(a)} ${a.getAttribute("aria-label") || ""} ${a.title || ""}`);
      const inLogo = a.querySelector("img") && a.closest("header, [class*='logo' i], [class*='header' i]");
      if (!/home ?page|company (?:site|website)|visit (?:our )?(?:site|website)|^website$|official site/i.test(label) && !inLogo) continue;
      const d = domainOf(a.href);
      if (companyDomainOk(d) && d !== registrable(host)) return d;
    }
    return "";
  }

  const out = {
    site: "other", title: "", company_name: "", company_domain: "", company_linkedin_url: "", location: "", remote_type: "",
    employment_type: "", experience: "", salary: "", posted: "", applicants: "", hires_in: "", relocation: "", visa_sponsorship: "",
    hiring_team: [], emails_on_page: [], domain_hints: [], job_id: "", source_url: href, apply_url: href, jd_text: "", extracted_by: [],
  };
  const take = (obj, by) => {
    if (!obj) return;
    let used = false;
    for (const [k, v] of Object.entries(obj)) {
      if (v && (!out[k] || (Array.isArray(out[k]) && !out[k].length))) {
        out[k] = v;
        used = true;
      }
    }
    if (used) out.extracted_by.push(by);
  };

  // ---------------------------------------------------------------------------------------------
  // LinkedIn (job view page and the logged-in search/collections page with a selected job)
  // ---------------------------------------------------------------------------------------------
  function linkedIn() {
    out.site = "linkedin";
    const jobId = pageUrl.searchParams.get("currentJobId") || (pageUrl.pathname.match(/\/jobs\/view\/(\d+)/) || [])[1] || "";
    out.job_id = jobId;
    if (jobId) out.source_url = out.apply_url = `https://www.linkedin.com/jobs/view/${jobId}/`;

    const pane =
      Array.from(document.querySelectorAll(
        ".jobs-search__job-details--container, .jobs-search__job-details, .scaffold-layout__detail, .job-view-layout, .jobs-details, [class*='jobs-details' i], [class*='job-details' i], main"
      )).find((el) => visible(el) && bigEnough(el) && /about the job/i.test(textOf(el))) || document.querySelector("main") || document.body;

    // Title: a link to this job inside the panel, else the largest heading in the panel, else the tab title.
    let title = "";
    if (jobId) {
      const links = Array.from(pane.querySelectorAll(`a[href*="/jobs/view/${jobId}"]`)).filter(visible);
      links.sort((a, b) => fontSize(b) - fontSize(a));
      const t = links.length ? oneLine(textOf(links[0])) : "";
      if (t && !GENERIC_TITLE.test(t) && t.length <= 160) title = t;
    }
    title = title || firstText(pane, [".job-details-jobs-unified-top-card__job-title h1", ".job-details-jobs-unified-top-card__job-title", ".jobs-unified-top-card__job-title", ".top-card-layout__title", "h1"], { generic: true, max: 160 });
    title = title || biggestHeading(pane);
    const docT = fromDocumentTitle();
    if (!title) title = docT.title;

    // Company + its LinkedIn page (used to work out the company website)
    let company = "";
    for (const a of pane.querySelectorAll('a[href*="/company/"]')) {
      if (!visible(a)) continue;
      const t = oneLine(textOf(a)).replace(/\s*(?:•|·).*$/, "");
      if (!t || t.length > 80 || /^(?:view|follow|see|show|\d)/i.test(t) || /jobs?$|followers|employees|logo/i.test(t)) continue;
      company = t;
      const m = a.href.match(/linkedin\.com\/company\/([^/?#]+)/i);
      if (m) out.company_linkedin_url = `https://www.linkedin.com/company/${m[1]}/`;
      break;
    }
    if (!out.company_linkedin_url) {
      const any = pane.querySelector('a[href*="linkedin.com/company/"], a[href^="/company/"]');
      const m = any && any.href.match(/\/company\/([^/?#]+)/i);
      if (m) out.company_linkedin_url = `https://www.linkedin.com/company/${m[1]}/`;
    }
    company = company || docT.company;

    // "Location · 1 week ago · 47 applicants" (and older "Company · Location" lines)
    const metaEl = Array.from(pane.querySelectorAll("div, span, p"))
      .filter((el) => visible(el) && el.children.length <= 12)
      .map((el) => ({ el, t: oneLine(textOf(el)) }))
      .filter(({ t }) => t.length < 260 && /[·•]/.test(t) && /\b(?:ago|applicants?|clicked apply|reposted|posted|promoted)\b/i.test(t))
      .sort((a, b) => a.t.length - b.t.length)[0];
    if (metaEl) {
      const parts = metaEl.t.split(/\s*[·•]\s*/).map((p) => p.trim()).filter(Boolean);
      for (const p of parts) {
        if (/\bago\b|reposted|posted/i.test(p)) out.posted = out.posted || p;
        else if (/applicant|clicked apply/i.test(p)) out.applicants = out.applicants || p;
        else if (!out.location && p !== company && !/promoted|responses? managed|actively/i.test(p) && p.length < 120) out.location = p;
      }
    }
    // Workplace / type chips ("On-site", "Hybrid", "Remote", "Full-time")
    const chipText = Array.from(pane.querySelectorAll("button, span, li"))
      .filter((el) => visible(el) && el.children.length <= 3)
      .map((el) => oneLine(textOf(el)))
      .filter((t) => t.length <= 40);
    const workplace = chipText.find((t) => /^(?:on-?site|hybrid|remote)$/i.test(t));
    const empType = chipText.find((t) => /^(?:full-?time|part-?time|contract|internship|temporary)$/i.test(t));
    if (workplace) out.remote_type = workplace.toLowerCase().startsWith("on") ? "onsite" : workplace.toLowerCase();
    if (empType) out.employment_type = empType;
    const salaryChip = chipText.find((t) => /[₹$€£]\s?\d|\d\s?(?:lpa|k\/yr|\/yr|\/month)/i.test(t));
    if (salaryChip) out.salary = salaryChip;

    // Description: only the "About the job" section of the panel
    out.jd_text =
      firstBlock(pane, ["#job-details", ".jobs-description__content", ".jobs-box__html-content", ".show-more-less-html__markup", "[class*='jobs-description' i] article"]) ||
      sectionText(pane, /^about the job\b/i, /\n\s*(?:about the company|meet the hiring team|set alert for similar jobs|people you can reach out to|more jobs|show less)\b/i);

    // "Meet the hiring team": the people the company listed for this job (name, title, profile link)
    const teamBox = Array.from(pane.querySelectorAll("h2, h3, span, div")).find((el) => el.children.length <= 2 && /^meet the hiring team$/i.test(oneLine(textOf(el))));
    if (teamBox) {
      let box = teamBox.parentElement;
      for (let i = 0; i < 5 && box && !box.querySelector('a[href*="/in/"]'); i++) box = box.parentElement;
      const seen = new Set();
      for (const a of box ? box.querySelectorAll('a[href*="/in/"]') : []) {
        const m = a.href.match(/linkedin\.com\/in\/([^/?#]+)/i);
        if (!m || seen.has(m[1])) continue;
        const card = a.closest("div[class], li") || a;
        const lines = textOf(card).split("\n").map((l) => l.trim()).filter((l) => l && !/^(?:message|connect|follow|view|·|\d+(?:st|nd|rd))\b/i.test(l));
        const name = oneLine(textOf(a)).replace(/\s*(?:,|·|\(|\bverified\b).*$/i, "") || lines[0] || "";
        if (!name || name.length > 80) continue;
        seen.add(m[1]);
        const role = lines.find((l) => l !== name && !l.startsWith(name) && l.length <= 160 && !/job poster|hiring team|mutual|connection/i.test(l)) || "";
        out.hiring_team.push({ name, title: role, profile_url: `https://www.linkedin.com/in/${m[1]}/` });
        if (out.hiring_team.length >= 5) break;
      }
    }
    out.title = title;
    out.company_name = company;
    out.extracted_by.push("linkedin");
  }

  // ---------------------------------------------------------------------------------------------
  // Other job boards (class names are matched by stable parts, so hashed suffixes don't break them)
  // ---------------------------------------------------------------------------------------------
  const BOARDS = [
    ["naukri", /naukri\.com/, {
      title: ["[class*='jd-header-title']", "h1"], company: ["[class*='jd-header-comp-name'] a", "[class*='jd-header-comp-name']"],
      location: ["[class*='jhc__location']", "[class*='location'] a", ".loc"], jd: ["[class*='dang-inner-html']", "[class*='job-desc']"],
      experience: ["[class*='jhc__exp']", "[class*='exp'] span"], salary: ["[class*='jhc__salary']", "[class*='salary'] span"],
      posted: ["[class*='jhc__stat'] span"],
    }],
    ["indeed", /indeed\./, {
      title: ['[data-testid="jobsearch-JobInfoHeader-title"]', "h1[class*='JobInfoHeader']", "h1"], company: ['[data-testid="inlineHeader-companyName"]', '[data-company-name="true"]'],
      location: ['[data-testid="inlineHeader-companyLocation"]', '[data-testid="job-location"]'], jd: ["#jobDescriptionText", "[class*='jobDescriptionText']"],
      salary: ["#salaryInfoAndJobType span"],
    }],
    ["glassdoor", /glassdoor\./, {
      title: ['[data-test="job-title"]', "[class*='JobDetails_jobTitle']", "h1"], company: ['[data-test="employerName"]', "[class*='EmployerProfile_employerName']"],
      location: ['[data-test="location"]', "[class*='JobDetails_location']"], jd: ['[data-test="jobDescriptionContent"]', "[class*='JobDetails_jobDescription']"],
      salary: ['[data-test="detailSalary"]'],
    }],
    ["instahyre", /instahyre\.com/, {
      title: [".job-title", "[class*='job-title']", "h1"], company: [".company-name", "[class*='company-name']", "[class*='employer']"],
      location: [".job-locations", "[class*='location']"], jd: [".job-description", "[class*='job-description']", "[class*='description']"],
      experience: ["[class*='experience']"],
    }],
    ["foundit", /foundit\./, {
      title: [".jdTitle", "[class*='jdTitle']", "h1"], company: [".jdCompanyName", "[class*='companyName']"],
      location: ["[class*='location']"], jd: [".jobDescInfo", "[class*='jobDesc']"], experience: ["[class*='experience']"],
    }],
    ["cutshort", /cutshort\.io/, {
      title: ["h1"], company: ["a[href*='/company/']", "[class*='company']"], location: ["[class*='location']"],
      jd: ["[class*='job-description']", "[class*='description']", "article"], experience: ["[class*='experience']"],
    }],
    ["hirist", /hirist\./, { title: ["h1", "[class*='job-title']"], company: ["[class*='company']"], location: ["[class*='location']"], jd: ["[class*='job-description']", "[class*='description']"] }],
    ["iimjobs", /iimjobs\.com/, { title: ["h1", "[class*='job-title']"], company: ["[class*='company']"], location: ["[class*='location']"], jd: ["[class*='job-description']", "[class*='description']"] }],
    ["internshala", /internshala\.com/, { title: [".profile", "h1"], company: [".company_name a", ".company_name"], location: ["#location_names", "[class*='location']"], jd: [".internship_details", ".text-container"] }],
    ["greenhouse", /greenhouse\.io/, { title: [".app-title", "h1"], company: [".company-name"], location: [".location", "[class*='location']"], jd: ["#content", ".job-post", "[class*='job__description']"] }],
    ["lever", /lever\.co/, { title: [".posting-headline h2", "h1"], company: [], location: [".posting-categories .location", ".location"], jd: [".section-wrapper.page-full-width", ".content"] }],
    ["ashby", /ashbyhq\.com/, { title: ["h1"], company: [], location: ["[class*='location']"], jd: ["[class*='descriptionText']", "main"] }],
    ["workable", /workable\.com/, { title: ['[data-ui="job-title"]', "h1"], company: ['[data-ui="company-name"]'], location: ['[data-ui="job-location"]'], jd: ['[data-ui="job-description"]', "main"] }],
    ["smartrecruiters", /smartrecruiters\.com/, { title: [".job-title", "h1"], company: ["[class*='company']"], location: [".job-detail", "[itemprop='address']"], jd: [".job-sections", "[itemprop='description']"] }],
  ];

  function wellfound(scope) {
    const text = textOf(scope);
    const labeled = (label) => {
      const m = text.match(new RegExp(`${label}\\s*[:\\n]+\\s*([^\\n]{2,200})`, "i"));
      return m ? oneLine(m[1]) : "";
    };
    let company = "";
    const compLink = Array.from(scope.querySelectorAll('a[href*="/company/"]')).find((a) => {
      const t = oneLine(textOf(a));
      return t && t.length <= 80 && !/view|jobs?|follow|share|save/i.test(t);
    });
    if (compLink) company = oneLine(textOf(compLink)).replace(/\s*•?\s*Actively Hiring.*$/i, "");
    const about = text.search(/\n\s*About the job\b/i);
    return {
      title: biggestHeading(scope), company_name: company, hires_in: labeled("Hires remotely in"),
      relocation: labeled("Relocation"), visa_sponsorship: labeled("Visa Sponsorship"),
      posted: (text.match(/Posted:\s*([^\n•|]+)/i) || [])[1]?.trim() || "",
      salary: (text.match(/([€$£₹]\s?\d[\d.,]*k?\s*[–-]\s*[€$£₹]?\s?\d[\d.,]*k?)/i) || [])[1]?.trim() || "",
      jd_text: (about >= 0 ? text.slice(about) : text).replace(/\n\s*(?:Write a note to|Apply to|Your application will be submitted)[\s\S]*$/i, "").trim(),
    };
  }

  const dialog = findActiveDialog();
  const scope = dialog || document;

  if (/(?:^|\.)linkedin\.com$/.test(host)) {
    linkedIn();
  } else if (/wellfound\.com|angel\.co/.test(host)) {
    out.site = "wellfound";
    take(wellfound(dialog || document.querySelector("main") || document.body), "wellfound");
  } else {
    if (!dialog) take(fromJsonLd(), "json-ld");
    const board = BOARDS.find(([, rx]) => rx.test(host));
    if (board) {
      const [name, , sel] = board;
      out.site = name;
      take({
        title: firstText(scope, sel.title || [], { generic: true, max: 200 }),
        company_name: firstText(scope, sel.company || [], { max: 120 }),
        location: firstText(scope, sel.location || [], { max: 200 }),
        jd_text: firstBlock(scope, sel.jd || []),
        experience: firstText(scope, sel.experience || [], { max: 60 }),
        salary: firstText(scope, sel.salary || [], { max: 80 }),
        posted: firstText(scope, sel.posted || [], { max: 60 }),
      }, name);
      if ((name === "lever" || name === "ashby") && !out.company_name) {
        const slug = pageUrl.pathname.split("/").filter(Boolean)[0] || "";
        out.company_name = slug.replace(/-/g, " ");
      }
    }
  }

  // ---------------------------------------------------------------------------------------------
  // Generic fallbacks (company career pages and anything else)
  // ---------------------------------------------------------------------------------------------
  if (!out.title) {
    const docT = fromDocumentTitle();
    out.title = biggestHeading(dialog || document.querySelector("main, article, [role='main']") || document.body) || docT.title || metaContent("og:title", "twitter:title");
    if (!out.company_name && docT.company) out.company_name = docT.company;
  }
  if (!out.company_name) {
    const site = metaContent("og:site_name", "application-name");
    if (site && !JOB_BOARD_HOST.test(`${site.toLowerCase().replace(/\s+/g, "")}.`)) out.company_name = site;
  }
  if (out.site === "indeed") out.title = out.title.replace(/\s*-\s*job post$/i, "");
  if (out.site === "glassdoor") out.company_name = out.company_name.replace(/\s*\d(?:\.\d)?\s*★?\s*$/, "");
  if (!out.jd_text) {
    const main = dialog || document.querySelector("main, article, [role='main']") || document.body;
    out.jd_text = sectionText(main, /^(?:about the (?:job|role)|job description|description|responsibilities|what you'?ll do)\b/i, /\n\s*(?:about the company|similar jobs|apply for this job|share this job)\b/i) || textOf(main);
  }

  // Company website: structured data, an ATS "home page" link, emails in the description, or this site itself
  out.emails_on_page = emailsIn(out.jd_text).slice(0, 10);
  if (!out.company_domain) out.company_domain = companySiteLink(document);
  if (!out.company_domain) {
    const d = registrable(host);
    if (companyDomainOk(d) && out.site === "other") out.company_domain = d;
  }
  out.domain_hints = [out.company_linkedin_url, ...out.emails_on_page.map((e) => e.split("@")[1])].filter(Boolean);
  if (out.company_domain && !companyDomainOk(out.company_domain)) out.company_domain = "";

  if (!out.remote_type) {
    const head = `${out.location} ${out.title} ${out.jd_text.slice(0, 1500)}`.toLowerCase();
    out.remote_type = /\bhybrid\b/.test(head) ? "hybrid" : /\bremote\b|work from home|\bwfh\b/.test(head) ? "remote" : /\bon-?site\b|in-?office/.test(head) ? "onsite" : "unknown";
  }

  // Put the useful header facts at the top of the description so the backend and the decision model see them.
  const header = [
    out.experience && `Experience: ${out.experience}`,
    out.salary && `Salary: ${out.salary}`,
    out.employment_type && `Employment type: ${out.employment_type}`,
    out.hires_in && `Hires remotely in: ${out.hires_in}`,
    out.relocation && `Relocation: ${out.relocation}`,
    out.visa_sponsorship && `Visa sponsorship: ${out.visa_sponsorship}`,
  ].filter(Boolean);
  const jd = out.jd_text.slice(0, 50000);
  out.jd_text = header.length && !jd.startsWith(header[0]) ? `${header.join("\n")}\n\n${jd}` : jd;

  out.title = oneLine(out.title).slice(0, 250);
  out.company_name = oneLine(out.company_name).slice(0, 150);
  out.location = oneLine(out.location).slice(0, 250);
  return out;
})();
