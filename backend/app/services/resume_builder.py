"""Resumes built from your profile: keyword match, per-job tailoring, a fact guard, and HTML / PDF output.

Rules that never bend:
  - Every line of a tailored resume comes from candidate_profile.json (your projects' verified claims, your
    work-experience bullets, your skills). Tailoring re-orders, selects and re-words; it never adds a number,
    tool, employer or result that isn't already in your profile. The guard below enforces that on AI output.
  - "Missing" keywords (the job asks for them, your profile doesn't have them) are shown to you and never
    written into the resume.

Also here: a no-AI resume reader (fallback when no LLM is available) and the merge of a parsed resume into
your profile (a proposal you review before anything is saved).
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.models.schemas import CandidateProfile, EducationEntry, WorkEntry
from app.services.ats_connectors import _TECH_COMPILED

logging.getLogger("fontTools").setLevel(logging.WARNING)  # fpdf2's font subsetting logs every glyph at INFO

# --------------------------------------------------------------------------------------------------
# Keywords
# --------------------------------------------------------------------------------------------------

# Beyond the hunt's tech list: terms recruiters and ATS filters look for in full-stack / AI roles.
_EXTRA_PATTERNS: dict[str, str] = {
    "REST APIs": r"\brest(?:ful)?\b(?:\s*apis?)?|\bapi design\b",
    "HTML": r"\bhtml5?\b",
    "CSS": r"\bcss3?\b|\bscss\b|\bsass\b",
    "Tailwind": r"\btailwind\b",
    "Redux": r"\bredux\b",
    "Git": r"\bgit\b|\bgithub\b|\bgitlab\b",
    "CI/CD": r"\bci\s*/\s*cd\b|\bcontinuous (?:integration|delivery|deployment)\b|github actions|jenkins",
    "Testing": r"\bunit tests?\b|\btesting\b|\bjest\b|\bpytest\b|\bcypress\b|\bplaywright\b|\btdd\b",
    "System design": r"\bsystem design\b|\bscalab(?:le|ility)\b|\bdistributed systems?\b",
    "Linux": r"\blinux\b|\bubuntu\b|\bbash\b|\bshell scripting\b",
    "Celery": r"\bcelery\b",
    "Pandas": r"\bpandas\b",
    "NumPy": r"\bnumpy\b",
    "scikit-learn": r"\bscikit[- ]?learn\b|\bsklearn\b",
    "NLP": r"\bnlp\b|natural language processing",
    "Prompt engineering": r"\bprompt engineering\b|\bprompting\b",
    "Fine-tuning": r"\bfine[- ]?tun(?:e|ing)\b|\blora\b",
    "OpenAI": r"\bopenai\b|\bgpt-?\d|\bchatgpt\b",
    "Gemini": r"\bgemini\b",
    "Hugging Face": r"\bhugging ?face\b|\btransformers\b",
    "JWT": r"\bjwt\b|json web tokens?",
    "RBAC": r"\brbac\b|role[- ]based access",
    "OAuth": r"\boauth\b",
    "Firebase": r"\bfirebase\b",
    "Supabase": r"\bsupabase\b",
    "Prisma": r"\bprisma\b",
    "Elasticsearch": r"\belastic ?search\b",
    "RabbitMQ": r"\brabbitmq\b",
    "Terraform": r"\bterraform\b",
    "Nginx": r"\bnginx\b",
    "Agile": r"\bagile\b|\bscrum\b",
    "Data structures": r"\bdata structures?\b|\balgorithms?\b|\bdsa\b",
    "Socket.IO": r"\bsocket\.?io\b",
    "Security": r"\bids/ips\b|\bintrusion detection\b|\bdeep packet inspection\b|\bcyber ?security\b",
}
TERMS: dict[str, re.Pattern[str]] = {**_TECH_COMPILED, **{k: re.compile(v, re.I) for k, v in _EXTRA_PATTERNS.items()}}


def terms_in(text: str) -> list[str]:
    text = text or ""
    return [name for name, rx in TERMS.items() if rx.search(text)]


_NUMBER = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)*)(?:\s*(%|x|k|m|\+|lpa|cr|ms|s)\b)?", re.I)


def numbers_in(text: str) -> set[str]:
    """Numbers stated in a text ("40%", "3x", "1,200"). Years like 2024 count too: a date can't be invented either."""
    return {m.group(1).replace(",", "") for m in _NUMBER.finditer(text or "")}


BANNED = (
    "passionate", "synergy", "rockstar", "ninja", "go-getter", "cutting-edge", "cutting edge", "world-class",
    "results-driven", "detail-oriented", "team player", "hard-working", "hardworking", "self-starter",
    "leverage my skills", "think outside the box", "proven track record",
)


def banned_in(text: str, extra: list[str] | tuple[str, ...] = ()) -> list[str]:
    low = (text or "").lower()
    return [b for b in (*BANNED, *(e.lower() for e in extra)) if b and b in low]


def profile_text(p: CandidateProfile) -> str:
    parts: list[str] = [p.headline, p.summary, *p.all_skills, *p.certifications]
    for e in p.evidence_bank:
        parts += [e.name, e.summary, *e.tech_stack, *e.problem_domains, *e.verified_claims]
    for w in p.experience:
        parts += [w.title, w.company, *w.bullets, *w.tech_stack]
    for ed in p.education:
        parts += [ed.degree, ed.field, ed.school]
    return "\n".join(x for x in parts if x)


def keyword_match(*, title: str, jd_text: str, resume_text: str, profile_text_: str) -> dict[str, Any]:
    """How well a resume covers the job's keywords.

    matched: in the job and shown on the resume. addable: in the job and in your profile, but not on this
    resume (tailoring can surface them). missing: the job asks, your profile doesn't have it (never added).
    """
    wanted = terms_in(f"{title}\n{jd_text}")
    shown = set(terms_in(resume_text))
    known = set(terms_in(profile_text_)) | shown
    matched = [t for t in wanted if t in shown]
    return {
        "score": round(100 * len(matched) / len(wanted)) if wanted else None,
        "jd_chars": len(jd_text or ""),
        "wanted": wanted,
        "matched": matched,
        "addable": [t for t in wanted if t not in shown and t in known],
        "missing": [t for t in wanted if t not in known],
    }


# --------------------------------------------------------------------------------------------------
# Resume content (one structured shape for the base and tailored versions)
# --------------------------------------------------------------------------------------------------

_GROUP_LABEL = {
    "languages": "Languages", "backend": "Backend", "frontend": "Frontend", "databases": "Databases",
    "ai_ml": "AI / ML", "devops": "DevOps & Cloud", "security": "Security", "tools": "Tools", "cloud": "Cloud",
    "testing": "Testing", "mobile": "Mobile", "other": "Other",
}


def group_label(key: str) -> str:
    return _GROUP_LABEL.get(key.lower(), key.replace("_", " ").strip().title())


def _contact(p: CandidateProfile) -> list[str]:
    i = p.identity
    loc = (p.location or {}).get("current") or ""
    items = [i.email, i.phone, loc, i.linkedin_url, i.github_url, i.portfolio_url]
    return [re.sub(r"^https?://(www\.)?", "", x).rstrip("/") for x in items if x]


def _project(e: Any, bullets: list[str] | None = None, tech: list[str] | None = None) -> dict[str, Any]:
    return {
        "slug": e.slug, "name": e.name,
        "tech_stack": list(tech if tech is not None else e.tech_stack),
        "bullets": list(bullets if bullets is not None else (e.verified_claims or [e.summary])),
    }


def _job(w: WorkEntry, bullets: list[str] | None = None) -> dict[str, Any]:
    return {"title": w.title, "company": w.company, "location": w.location, "start": w.start, "end": w.end,
            "bullets": list(bullets if bullets is not None else w.bullets)}


def _education(ed: EducationEntry) -> dict[str, Any]:
    return ed.model_dump()


def base_resume(p: CandidateProfile) -> dict[str, Any]:
    """Your whole profile as a resume, in the order you wrote it."""
    return {
        "name": p.identity.full_name or "Your Name",
        "headline": p.headline,
        "contact": _contact(p),
        "summary": p.summary or default_summary(p, []),
        "skills": [{"group": group_label(k), "items": list(v)} for k, v in p.skills.items() if v],
        "experience": [_job(w) for w in p.experience],
        "projects": [_project(e) for e in p.evidence_bank],
        "education": [_education(ed) for ed in p.education],
        "certifications": list(p.certifications),
        "target": None,
        "tailored_by": None,
        "changes": [],
        "removed": [],
    }


def _skill_hits(skill: str, wanted: set[str]) -> bool:
    return bool(set(terms_in(skill)) & wanted) or skill.lower() in {w.lower() for w in wanted}


def _relevance(text: str, wanted: set[str], jd_low: str) -> float:
    hits = len(set(terms_in(text)) & wanted)
    words = {w for w in re.findall(r"[a-z][a-z-]{4,}", text.lower())}
    soft = sum(1 for w in words if w in jd_low) / 10
    return hits + min(soft, 0.9)


def default_summary(p: CandidateProfile, top_skills: list[str], domains: list[str] | None = None) -> str:
    years = p.years_experience
    head = p.headline or "Software developer"
    first = f"{head} with {years}+ years of experience" if years else head
    if domains:
        first += " building " + " and ".join(domains[:2])
    skills = top_skills or p.all_skills[:6]
    second = f"Hands-on with {', '.join(skills[:-1])} and {skills[-1]}." if len(skills) > 1 else (
        f"Hands-on with {skills[0]}." if skills else "")
    return f"{first}. {second}".strip()


def tailor_rules(p: CandidateProfile, *, title: str, company: str, jd_text: str) -> dict[str, Any]:
    """Tailor without AI: put what this job asks for first. Re-orders and selects only; no text is invented."""
    wanted = set(terms_in(f"{title}\n{jd_text}"))
    jd_low = f"{title}\n{jd_text}".lower()
    changes: list[str] = []

    groups = []
    for key, items in p.skills.items():
        if not items:
            continue
        hits = [s for s in items if _skill_hits(s, wanted)]
        groups.append((len(hits), {"group": group_label(key), "items": hits + [s for s in items if s not in hits]}))
    groups.sort(key=lambda g: -g[0])
    matched_skills = [s for _, g in groups for s in g["items"] if _skill_hits(s, wanted)]
    if matched_skills:
        changes.append("Skills this job asks for are listed first: " + ", ".join(matched_skills[:8]))

    scored = []
    for idx, e in enumerate(p.evidence_bank):
        text = " ".join([e.name, e.summary, *e.tech_stack, *e.problem_domains, *e.verified_claims])
        scored.append((_relevance(text, wanted, jd_low), idx, e))
    scored.sort(key=lambda t: (-t[0], t[1]))
    keep = [t for t in scored if t[0] > 0][:4] or scored[:3]
    if len(keep) < min(3, len(scored)):
        keep += [t for t in scored if t not in keep][: min(3, len(scored)) - len(keep)]
    projects = []
    for _, _, e in keep:
        bullets = list(e.verified_claims or [e.summary])
        bullets.sort(key=lambda b: -_relevance(b, wanted, jd_low))
        tech = [t for t in e.tech_stack if _skill_hits(t, wanted)] + [t for t in e.tech_stack if not _skill_hits(t, wanted)]
        projects.append(_project(e, bullets, tech))
    if scored and keep and keep[0][2] is not p.evidence_bank[0]:
        changes.append(f"Moved {keep[0][2].name} to the top: it is closest to what this job needs")
    dropped = [t[2].name for t in scored if t not in keep]
    if dropped:
        changes.append("Left out less relevant projects: " + ", ".join(dropped))

    experience = []
    for w in p.experience:
        bullets = sorted(w.bullets, key=lambda b: -_relevance(b, wanted, jd_low))[:6]
        experience.append(_job(w, bullets))
    if p.experience:
        changes.append("Work-experience bullets re-ordered so the most relevant come first")

    domains = [d for _, _, e in keep[:2] for d in e.problem_domains[:1]]
    if p.summary:
        extra = [s for s in matched_skills if s.lower() not in p.summary.lower()][:4]
        summary = p.summary + (f" Hands-on with {', '.join(extra)}." if extra else "")
    else:
        summary = default_summary(p, matched_skills[:6], domains)

    out = base_resume(p)
    out.update({
        "summary": summary,
        "skills": [g for _, g in groups],
        "experience": experience,
        "projects": projects,
        "target": {"title": title, "company": company},
        "tailored_by": "rules",
        "changes": changes,
        "removed": [],
    })
    return out


# --------------------------------------------------------------------------------------------------
# Guard for AI-written resume text
# --------------------------------------------------------------------------------------------------


@dataclass
class BulletCheck:
    ok: bool
    reason: str = ""


def check_line(line: str, *, facts: str, extra_banned: list[str] | tuple[str, ...] = (), max_chars: int = 320) -> BulletCheck:
    """A resume line may only state numbers and tools that appear in its own facts."""
    line = (line or "").strip()
    if not line:
        return BulletCheck(False, "empty")
    if len(line) > max_chars:
        return BulletCheck(False, "too long")
    new_numbers = numbers_in(line) - numbers_in(facts)
    if new_numbers:
        return BulletCheck(False, f"number not in your profile: {sorted(new_numbers)[0]}")
    new_terms = set(terms_in(line)) - set(terms_in(facts))
    if new_terms:
        return BulletCheck(False, f"tool not in your profile for this item: {sorted(new_terms)[0]}")
    hits = banned_in(line, extra_banned)
    if hits:
        return BulletCheck(False, f"cliché: {hits[0]}")
    return BulletCheck(True)


def apply_ai(p: CandidateProfile, rules: dict[str, Any], ai: Any) -> dict[str, Any]:
    """Merge the AI's wording into the rules version, keeping only lines that pass the fact guard."""
    out = {**rules, "changes": list(rules["changes"]), "removed": []}
    banned = list(p.outreach_preferences.banned_phrases)
    all_facts = profile_text(p) + f"\n{p.years_experience}"

    summary = (getattr(ai, "summary", "") or "").strip()
    chk = check_line(summary, facts=all_facts, extra_banned=banned, max_chars=600)
    if chk.ok:
        out["summary"] = summary
    elif summary:
        out["removed"].append(f"Summary kept as before ({chk.reason}): {summary[:160]}")

    # Skills: only skills you listed, in the AI's order, then the rest in their groups.
    first = [s for s in (getattr(ai, "skills_first", None) or []) if s in p.all_skills]
    if first:
        rank = {s: i for i, s in enumerate(first)}
        skills = []
        for g in rules["skills"]:
            items = sorted(g["items"], key=lambda s: rank.get(s, len(rank) + g["items"].index(s)))
            skills.append({**g, "items": items})
        skills.sort(key=lambda g: min((rank.get(s, 10_000) for s in g["items"]), default=10_000))
        out["skills"] = skills

    by_slug = {e.slug: e for e in p.evidence_bank}
    sections = {s.ref: list(s.bullets) for s in (getattr(ai, "sections", None) or [])}
    order = [s for s in (getattr(ai, "project_order", None) or []) if s in by_slug]
    rule_projects = {pr["slug"]: pr for pr in rules["projects"]}
    chosen = list(dict.fromkeys(order + [pr["slug"] for pr in rules["projects"]]))[: max(len(rules["projects"]), 1)]
    projects = []
    for slug in chosen:
        e = by_slug[slug]
        facts = " ".join([e.name, e.summary, *e.tech_stack, *e.problem_domains, *e.verified_claims])
        good = []
        for b in sections.get(f"project:{slug}", []):
            c = check_line(b, facts=facts, extra_banned=banned)
            if c.ok:
                good.append(b.strip())
            else:
                out["removed"].append(f"{e.name}: dropped \"{b[:120]}\" ({c.reason})")
        base = rule_projects.get(slug) or _project(e)
        projects.append({**base, "bullets": good[:4] or base["bullets"]})
    out["projects"] = projects

    experience = []
    for i, (w, rule_job) in enumerate(zip(p.experience, rules["experience"], strict=False)):
        facts = " ".join([w.title, w.company, *w.bullets, *w.tech_stack])
        good = []
        for b in sections.get(f"job:{i}", []):
            c = check_line(b, facts=facts, extra_banned=banned)
            if c.ok:
                good.append(b.strip())
            else:
                out["removed"].append(f"{w.company}: dropped \"{b[:120]}\" ({c.reason})")
        experience.append({**rule_job, "bullets": good[:6] or rule_job["bullets"]})
    out["experience"] = experience

    out["tailored_by"] = "ai"
    out["changes"].append("Bullets re-worded for this job from your own facts (checked: no new numbers or tools)")
    return out


# --------------------------------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------------------------------


def cap(line: str) -> str:
    """Capitalise the first letter of a resume line ("built X" -> "Built X"); the words stay yours."""
    line = (line or "").strip()
    return line[:1].upper() + line[1:] if line else line


def _dates(item: dict[str, Any]) -> str:
    start, end = (item.get("start") or "").strip(), (item.get("end") or "").strip()
    return f"{start} – {end}" if start and end else (start or end)


def render_text(c: dict[str, Any]) -> str:
    lines = [c.get("name", ""), c.get("headline", ""), " | ".join(c.get("contact") or []), "", c.get("summary", "")]
    for g in c.get("skills") or []:
        lines.append(f"{g['group']}: {', '.join(g['items'])}")
    for j in c.get("experience") or []:
        lines.append(f"{j['title']}, {j['company']} {_dates(j)}")
        lines += [f"- {cap(b)}" for b in j["bullets"]]
    for pr in c.get("projects") or []:
        lines.append(f"{pr['name']} ({', '.join(pr.get('tech_stack') or [])})")
        lines += [f"- {cap(b)}" for b in pr["bullets"]]
    for ed in c.get("education") or []:
        lines.append(" ".join(x for x in (ed.get("degree"), ed.get("field"), ed.get("school"), ed.get("score")) if x))
    lines += c.get("certifications") or []
    return "\n".join(x for x in lines if x is not None)


_CSS = """
@page { size: A4; margin: 14mm 16mm; }
* { box-sizing: border-box; }
body { font-family: Arial, Helvetica, sans-serif; color: #111; font-size: 10.5pt; line-height: 1.38; margin: 0; }
.page { max-width: 780px; margin: 0 auto; padding: 18px 22px; background: #fff; }
h1 { font-size: 20pt; margin: 0; letter-spacing: .2px; }
.headline { font-size: 11pt; color: #333; margin-top: 2px; }
.contact { color: #333; font-size: 9.5pt; margin-top: 4px; }
h2 { font-size: 10.5pt; text-transform: uppercase; letter-spacing: .8px; border-bottom: 1px solid #999;
     margin: 14px 0 6px; padding-bottom: 2px; }
.item { margin-bottom: 8px; break-inside: avoid; }
.row { display: flex; justify-content: space-between; gap: 12px; }
.row .when { color: #444; white-space: nowrap; }
.sub { color: #444; font-size: 9.5pt; }
ul { margin: 3px 0 0 0; padding-left: 16px; }
li { margin: 1px 0; }
.skills div { margin: 1px 0; }
@media print { .page { padding: 0; } }
"""


def render_html(c: dict[str, Any]) -> str:
    e = html.escape
    out = [f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{e(c.get('name', 'Resume'))} resume</title>",
           f"<style>{_CSS}</style></head><body><div class=\"page\">"]
    out.append(f"<h1>{e(c.get('name', ''))}</h1>")
    if c.get("headline"):
        out.append(f"<div class=\"headline\">{e(c['headline'])}</div>")
    if c.get("contact"):
        out.append(f"<div class=\"contact\">{' &nbsp;|&nbsp; '.join(e(x) for x in c['contact'])}</div>")
    if c.get("summary"):
        out.append(f"<h2>Summary</h2><div>{e(c['summary'])}</div>")
    if c.get("skills"):
        out.append("<h2>Skills</h2><div class=\"skills\">")
        out += [f"<div><strong>{e(g['group'])}:</strong> {e(', '.join(g['items']))}</div>" for g in c["skills"]]
        out.append("</div>")
    if c.get("experience"):
        out.append("<h2>Experience</h2>")
        for j in c["experience"]:
            out.append(f"<div class=\"item\"><div class=\"row\"><strong>{e(j['title'])}, {e(j['company'])}</strong>"
                       f"<span class=\"when\">{e(_dates(j))}</span></div>")
            if j.get("location"):
                out.append(f"<div class=\"sub\">{e(j['location'])}</div>")
            if j.get("bullets"):
                out.append("<ul>" + "".join(f"<li>{e(cap(b))}</li>" for b in j["bullets"]) + "</ul>")
            out.append("</div>")
    if c.get("projects"):
        out.append("<h2>Projects</h2>")
        for pr in c["projects"]:
            tech = f" <span class=\"sub\">| {e(', '.join(pr['tech_stack']))}</span>" if pr.get("tech_stack") else ""
            out.append(f"<div class=\"item\"><strong>{e(pr['name'])}</strong>{tech}")
            if pr.get("bullets"):
                out.append("<ul>" + "".join(f"<li>{e(cap(b))}</li>" for b in pr["bullets"]) + "</ul>")
            out.append("</div>")
    if c.get("education"):
        out.append("<h2>Education</h2>")
        for ed in c["education"]:
            what = ", ".join(x for x in (ed.get("degree"), ed.get("field")) if x)
            out.append(f"<div class=\"item\"><div class=\"row\"><strong>{e(ed.get('school', ''))}</strong>"
                       f"<span class=\"when\">{e(_dates(ed))}</span></div>"
                       f"<div class=\"sub\">{e(what)}{(' · ' + e(ed['score'])) if ed.get('score') else ''}</div></div>")
    if c.get("certifications"):
        out.append("<h2>Certifications</h2><ul>" + "".join(f"<li>{e(x)}</li>" for x in c["certifications"]) + "</ul>")
    out.append("</div></body></html>")
    return "".join(out)


_FONT_CANDIDATES = (
    ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
)
_ASCII = str.maketrans({"–": "-", "—": "-", "’": "'", "‘": "'", "“": '"', "”": '"', "•": "-", "…": "...", "₹": "Rs ",
                        "→": "->", "·": "|", "\u00a0": " "})


# Characters most fonts lack (AI output uses them): non-breaking / figure hyphens, zero-width spaces.
_ALWAYS = str.maketrans({"\u2011": "-", "\u2010": "-", "\u2012": "-", "\u00ad": "", "\u200b": "", "\u200c": "", "\u200d": "",
                         "\ufeff": "", "\u202f": " ", "\u2009": " "})


def render_pdf(c: dict[str, Any]) -> bytes:
    from fpdf import FPDF
    from fpdf.enums import XPos, YPos

    pdf = FPDF(format="A4", unit="mm")
    pdf.set_margins(16, 14, 16)
    pdf.set_auto_page_break(True, margin=14)
    family, unicode_ok = "Helvetica", False
    for regular, bold in _FONT_CANDIDATES:
        if Path(regular).is_file() and Path(bold).is_file():
            pdf.add_font("Body", "", regular)
            pdf.add_font("Body", "B", bold)
            family, unicode_ok = "Body", True
            break

    def t(s: Any) -> str:
        s = str(s or "").translate(_ALWAYS)
        return s if unicode_ok else s.translate(_ASCII).encode("latin-1", "replace").decode("latin-1")

    pdf.set_title(t(f"{c.get('name', '')} resume"))
    pdf.set_author(t(c.get("name", "")))
    pdf.set_creator("JobPilot OS")
    pdf.add_page()
    width = pdf.w - pdf.l_margin - pdf.r_margin
    nl = {"new_x": XPos.LMARGIN, "new_y": YPos.NEXT}

    def heading(text: str) -> None:
        pdf.ln(2.5)
        pdf.set_font(family, "B", 10.5)
        pdf.cell(width, 5.5, t(text.upper()), **nl)
        y = pdf.get_y()
        pdf.set_draw_color(150, 150, 150)
        pdf.line(pdf.l_margin, y, pdf.l_margin + width, y)
        pdf.ln(1.5)

    def para(text: str, size: float = 10, style: str = "", gray: bool = False) -> None:
        pdf.set_font(family, style, size)
        pdf.set_text_color(70 if gray else 17, 70 if gray else 17, 70 if gray else 17)
        pdf.multi_cell(width, size * 0.48, t(text), align="L", **nl)
        pdf.set_text_color(17, 17, 17)

    def bullets(items: list[str]) -> None:
        pdf.set_font(family, "", 10)
        for b in items:
            pdf.set_x(pdf.l_margin + 2)
            pdf.cell(4, 4.8, t("•") if unicode_ok else "-")
            pdf.multi_cell(width - 6, 4.8, t(cap(b)), align="L", **nl)

    def title_row(left: str, right: str) -> None:
        pdf.set_font(family, "", 9.5)
        rw = pdf.get_string_width(t(right)) + 2 if right else 0
        pdf.set_font(family, "B", 10.5)
        y = pdf.get_y()
        pdf.multi_cell(width - rw, 5.2, t(left), align="L", **nl)
        if right:
            end_y = pdf.get_y()
            pdf.set_xy(pdf.l_margin + width - rw, y)
            pdf.set_font(family, "", 9.5)
            pdf.cell(rw, 5.2, t(right), align="R")
            pdf.set_xy(pdf.l_margin, end_y)

    pdf.set_font(family, "B", 19)
    pdf.cell(width, 9, t(c.get("name", "")), **nl)
    if c.get("headline"):
        para(c["headline"], 11)
    if c.get("contact"):
        para("  |  ".join(c["contact"]), 9.5, gray=True)
    if c.get("summary"):
        heading("Summary")
        para(c["summary"])
    if c.get("skills"):
        heading("Skills")
        for g in c["skills"]:
            pdf.set_font(family, "B", 10)
            label = f"{g['group']}: "
            pdf.write(4.9, t(label))
            pdf.set_font(family, "", 10)
            pdf.write(4.9, t(", ".join(g["items"])))
            pdf.ln(5)
    if c.get("experience"):
        heading("Experience")
        for j in c["experience"]:
            title_row(f"{j['title']}, {j['company']}", _dates(j))
            if j.get("location"):
                para(j["location"], 9.5, gray=True)
            bullets(j.get("bullets") or [])
            pdf.ln(1.5)
    if c.get("projects"):
        heading("Projects")
        for pr in c["projects"]:
            title_row(pr["name"], "")
            if pr.get("tech_stack"):
                para(", ".join(pr["tech_stack"]), 9.5, gray=True)
            bullets(pr.get("bullets") or [])
            pdf.ln(1.5)
    if c.get("education"):
        heading("Education")
        for ed in c["education"]:
            title_row(ed.get("school", ""), _dates(ed))
            what = ", ".join(x for x in (ed.get("degree"), ed.get("field")) if x)
            if ed.get("score"):
                what = f"{what} | {ed['score']}" if what else ed["score"]
            if what:
                para(what, 9.5, gray=True)
            pdf.ln(1)
    if c.get("certifications"):
        heading("Certifications")
        bullets(c["certifications"])
    return bytes(pdf.output())


def file_stem(c: dict[str, Any]) -> str:
    target = c.get("target") or {}
    parts = [c.get("name") or "resume", target.get("company") or "", target.get("title") or ""]
    stem = "-".join(re.sub(r"[^A-Za-z0-9]+", "-", x).strip("-") for x in parts if x)
    return (stem or "resume")[:90]


# --------------------------------------------------------------------------------------------------
# Reading a resume without AI (fallback) and merging into the profile
# --------------------------------------------------------------------------------------------------

_HEADING = re.compile(
    r"^(?P<h>(?:work |professional |relevant )?experience|employment(?: history)?|work history|internships?|"
    r"education(?:al background)?|academics?|(?:personal |academic |key )?projects|(?:technical |core |key )?skills|"
    r"tech(?:nical)? stack|certifications?(?: & courses)?|courses|summary|profile|professional summary|objective|"
    r"about me|achievements|awards)\s*:?$", re.I)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{3,5}\)?[\s-]?)?\d{3,5}[\s-]?\d{4,5}")
_URL = re.compile(r"(?:https?://)?(?:www\.)?(linkedin\.com/in/[\w-]+|github\.com/[\w-]+)[/\w-]*", re.I)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE_RANGE = re.compile(
    rf"((?:{_MONTH}\s*)?(?:19|20)\d{{2}})\s*(?:-|–|—|to)\s*((?:{_MONTH}\s*)?(?:19|20)\d{{2}}|present|current|now|till date)", re.I)
_DEGREE = re.compile(r"\b(b\.?\s?tech|m\.?\s?tech|b\.?e\.?|m\.?e\.?|bca|mca|b\.?sc|m\.?sc|bachelor|master|mba|ph\.?d|diploma|"
                     r"12th|10th|intermediate|high school|senior secondary)\b", re.I)
_BULLET = re.compile(r"^[•\-*▪●◦·]\s*")


def _sections(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {"_top": []}
    current = "_top"
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = _HEADING.match(s)
        if m and len(s) < 40:
            h = m.group("h").lower()
            current = ("experience" if re.search(r"experience|employment|work history|internship", h) else
                       "education" if re.search(r"education|academic", h) else
                       "projects" if "project" in h else
                       "skills" if re.search(r"skill|stack", h) else
                       "certifications" if re.search(r"certif|course", h) else
                       "summary" if re.search(r"summary|profile|objective|about", h) else "other")
            out.setdefault(current, [])
            continue
        out.setdefault(current, []).append(s)
    return out


def parse_resume_rules(text: str) -> dict[str, Any]:
    """Best-effort reading without AI. Returns the same shape as the AI parser; the user reviews every field."""
    sec = _sections(text)
    top = sec.get("_top", [])
    email = (_EMAIL.search(text) or [None])[0] if _EMAIL.search(text) else ""
    phone_m = next((m.group(0) for m in _PHONE.finditer(" ".join(top[:8] or text.splitlines()[:8]))
                    if len(re.sub(r"\D", "", m.group(0))) >= 10), "")
    links = {m.group(1).lower().split("/")[0]: "https://www." + m.group(1) for m in _URL.finditer(text)}
    name = next((ln for ln in top[:4] if re.fullmatch(r"[A-Za-z][A-Za-z.'\- ]{2,40}", ln) and 1 < len(ln.split()) <= 4), "")

    skills: list[dict[str, Any]] = []
    for ln in sec.get("skills", []):
        label, sep, rest = ln.partition(":")
        items = [x.strip(" .") for x in re.split(r"[,|;•]", rest if sep else ln) if x.strip(" .")]
        if items:
            skills.append({"group": label.strip() if sep else "Skills", "items": items})
    if not skills:
        found = terms_in(text)
        if found:
            skills.append({"group": "Skills", "items": found})

    experience: list[dict[str, Any]] = []
    for ln in sec.get("experience", []):
        dr = _DATE_RANGE.search(ln)
        if dr and not _BULLET.match(ln):
            head = (ln[: dr.start()] + ln[dr.end():]).strip(" |,-–—()")
            title, company = head, ""
            for sep in (" at ", " @ ", " | ", " - ", " – ", ", "):
                if sep in head:
                    title, company = (x.strip() for x in head.split(sep, 1))
                    break
            experience.append({"title": title or "Role", "company": company, "location": "", "start": dr.group(1),
                               "end": dr.group(2).title(), "bullets": [], "tech_stack": []})
        elif experience:
            experience[-1]["bullets"].append(_BULLET.sub("", ln))
    for job in experience:
        job["tech_stack"] = terms_in(" ".join(job["bullets"]))

    education: list[dict[str, Any]] = []
    for ln in sec.get("education", []):
        dr = _DATE_RANGE.search(ln)
        if _DEGREE.search(ln) or not education:
            education.append({"school": "" if _DEGREE.search(ln) else ln, "degree": ln if _DEGREE.search(ln) else "",
                              "field": "", "start": dr.group(1) if dr else "", "end": dr.group(2) if dr else "", "score": ""})
        elif not education[-1]["school"]:
            education[-1]["school"] = ln
        score = re.search(r"(\d(?:\.\d+)?\s*(?:cgpa|gpa|/\s*10))|(\d{2}(?:\.\d+)?\s*%)", ln, re.I)
        if score and education:
            education[-1]["score"] = score.group(0)

    projects: list[dict[str, Any]] = []
    for ln in sec.get("projects", []):
        if _BULLET.match(ln) and projects:
            projects[-1]["highlights"].append(_BULLET.sub("", ln))
        else:
            name_part, _, tech_part = ln.partition("|")
            projects.append({"name": name_part.strip(" -–:"), "summary": "", "tech_stack": terms_in(tech_part or ln),
                             "highlights": [], "url": ""})
    for pr in projects:
        pr["tech_stack"] = list(dict.fromkeys(pr["tech_stack"] + terms_in(" ".join(pr["highlights"]))))
        pr["summary"] = pr["highlights"][0] if pr["highlights"] else ""

    summary = " ".join(sec.get("summary", []))[:800]
    years = re.search(r"(\d+(?:\.\d+)?)\s*\+?\s*years?", summary or text[:1500], re.I)
    return {
        "full_name": name, "email": email or "", "phone": phone_m.strip(), "location": "",
        "linkedin_url": links.get("linkedin.com", ""), "github_url": links.get("github.com", ""), "portfolio_url": "",
        "headline": "", "summary": summary, "years_experience": float(years.group(1)) if years else None,
        "skills": skills, "experience": experience, "education": education, "projects": projects,
        "certifications": sec.get("certifications", [])[:15],
    }


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "project"


def merge_into_profile(current: dict[str, Any], parsed: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Propose an updated profile from a parsed resume. Nothing you entered is deleted; the resume fills gaps,
    adds new projects and skills, and supplies the resume sections (summary, experience, education)."""
    prof = {k: (v.copy() if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in current.items()}
    notes: list[str] = []
    ident = dict(prof.get("identity") or {})
    for key in ("full_name", "email", "phone", "linkedin_url", "github_url", "portfolio_url"):
        new = (parsed.get(key) or "").strip()
        old = (ident.get(key) or "").strip()
        if new and not old:
            ident[key] = new
            notes.append(f"Added your {key.replace('_', ' ')} from the resume")
        elif new and old and new.lower().rstrip("/") != old.lower().rstrip("/"):
            notes.append(f"Kept your saved {key.replace('_', ' ')} ({old}); the resume says {new}")
    if ident.get("full_name") and not ident.get("first_name"):
        ident["first_name"] = ident["full_name"].split()[0]
    prof["identity"] = ident

    if parsed.get("headline") and not prof.get("headline"):
        prof["headline"] = parsed["headline"]
    if parsed.get("summary"):
        prof["summary"] = parsed["summary"].strip()
    years = parsed.get("years_experience")
    if isinstance(years, (int, float)) and years >= 0 and not prof.get("years_experience"):
        prof["years_experience"] = int(years)
    loc = dict(prof.get("location") or {})
    if parsed.get("location") and not loc.get("current"):
        loc["current"] = parsed["location"]
        prof["location"] = loc

    skills: dict[str, list[str]] = {k: list(v) for k, v in (prof.get("skills") or {}).items()}
    known = {s.lower() for v in skills.values() for s in v}
    added: list[str] = []
    labels = {group_label(k).lower(): k for k in skills} | {k.lower(): k for k in skills}
    for g in parsed.get("skills") or []:
        key = labels.get(str(g.get("group", "")).lower()) or slugify(str(g.get("group") or "other")).replace("-", "_")
        skills.setdefault(key, [])
        for item in g.get("items") or []:
            item = str(item).strip()
            if item and item.lower() not in known and len(item) <= 40:
                skills[key].append(item)
                known.add(item.lower())
                added.append(item)
    prof["skills"] = {k: v for k, v in skills.items() if v}
    if added:
        notes.append(f"Added {len(added)} skills: {', '.join(added[:10])}{'…' if len(added) > 10 else ''}")

    bank = [dict(e) for e in prof.get("evidence_bank") or []]
    by_name = {e["name"].lower(): e for e in bank}
    new_projects = []
    for pr in parsed.get("projects") or []:
        name = str(pr.get("name") or "").strip()
        if not name:
            continue
        highlights = [h.strip() for h in pr.get("highlights") or [] if h and h.strip()]
        existing = by_name.get(name.lower())
        if existing:
            claims = list(existing.get("verified_claims") or [])
            fresh = [h for h in highlights if h.lower() not in {c.lower() for c in claims}]
            existing["verified_claims"] = claims + fresh
            existing["tech_stack"] = list(dict.fromkeys([*(existing.get("tech_stack") or []), *(pr.get("tech_stack") or [])]))
            if fresh:
                notes.append(f"{name}: added {len(fresh)} lines from the resume")
            continue
        slug = slugify(name)
        while any(e["slug"] == slug for e in bank):
            slug += "-2"
        entry = {"slug": slug, "name": name, "summary": (pr.get("summary") or (highlights[0] if highlights else name))[:400],
                 "tech_stack": list(pr.get("tech_stack") or []), "problem_domains": [], "verified_claims": highlights}
        bank.append(entry)
        by_name[name.lower()] = entry
        new_projects.append(name)
    prof["evidence_bank"] = bank
    if new_projects:
        notes.append("New projects: " + ", ".join(new_projects))

    if parsed.get("experience"):
        prof["experience"] = [WorkEntry.model_validate(w).model_dump() for w in parsed["experience"] if w.get("title") or w.get("company")]
        notes.append(f"Work experience: {len(prof['experience'])} roles from the resume")
    if parsed.get("education"):
        prof["education"] = [EducationEntry.model_validate(ed).model_dump() for ed in parsed["education"] if ed.get("school") or ed.get("degree")]
    if parsed.get("certifications"):
        prof["certifications"] = list(dict.fromkeys([*(prof.get("certifications") or []), *parsed["certifications"]]))
    return prof, notes


def checklist(profile: dict[str, Any], *, resume_file: bool) -> list[dict[str, Any]]:
    ident = profile.get("identity") or {}
    bank = profile.get("evidence_bank") or []
    return [
        {"key": "identity", "label": "Name, email and phone", "done": bool(ident.get("full_name") and ident.get("email") and ident.get("phone")),
         "hint": "Used in every email and application form."},
        {"key": "links", "label": "LinkedIn or GitHub link", "done": bool(ident.get("linkedin_url") or ident.get("github_url")),
         "hint": "Recruiters click these first."},
        {"key": "skills", "label": "Skills (at least 8)", "done": sum(len(v) for v in (profile.get("skills") or {}).values()) >= 8,
         "hint": "Drives the match score and tailored resumes."},
        {"key": "projects", "label": "Projects with real results (at least 2)", "done": sum(1 for e in bank if e.get("verified_claims")) >= 2,
         "hint": "Emails and resumes may only claim what is written here."},
        {"key": "experience", "label": "Work experience", "done": bool(profile.get("experience")),
         "hint": "Needed for a complete tailored resume."},
        {"key": "education", "label": "Education", "done": bool(profile.get("education")), "hint": "Shown on the resume."},
        {"key": "resume_file", "label": "Resume PDF for application forms", "done": resume_file,
         "hint": "Upload a PDF and tick \"use for applications\"."},
    ]
