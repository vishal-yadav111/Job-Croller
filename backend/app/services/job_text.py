"""Turn the headline a job board or post shows into the actual job title.

"Hiring Full Time Remote Python Developers - Parsewave.ai"  ->  "Python Developer"
"We are hiring: React JS Developer | Bangalore | 2-4 yrs"    ->  "React JS Developer"
"Senior Software Engineer (4-6 Years Experience)"           ->  "Senior Software Engineer"

Deterministic and free (no LLM). Only noise is removed: hiring phrases, employment type, work mode,
location, experience, salary and the company's own name or website. A specialisation such as
"Full Stack Developer – AI & Integrations" is kept. If cleaning would leave nothing sensible, the original
headline is returned unchanged.
"""

from __future__ import annotations

import re

_PREFIX = re.compile(
    r"^\s*(?:"
    r"(?:we(?:'re|\s+are)\s+)?(?:urgent(?:ly)?\s+|immediate(?:ly)?\s+|now\s+|actively\s+|currently\s+)?hiring(?:\s+(?:for|a|an))?"
    r"|(?:urgent\s+)?(?:job\s+)?opening(?:s)?\s+for|job\s+opening|(?:urgent\s+)?requirement\s+(?:for|of)"
    r"|looking\s+for|wanted|vacancy(?:\s+for)?|join\s+(?:us|our\s+team)\s+as"
    r")\b\s*[:\-–—|!]*\s*",
    re.I,
)
_ARTICLE = re.compile(r"^(?:an?|the)\s+", re.I)

# Words that describe the job, not the role. "contract" stays in "Smart Contract Developer".
_NOISE_WORD = re.compile(
    r"(?<![\w-])(?:full[\s-]?time|part[\s-]?time|permanent|(?<!smart\s)contract(?:ual)?|freelance|"
    r"remote(?!\s+sensing)(?:[\s-]first)?|hybrid|on[\s-]?site|in[\s-]?office|wfh|work\s+from\s+home|"
    r"immediate\s+joiners?|urgent(?:ly)?|asap)(?![\w-])",
    re.I,
)
_EXPERIENCE = re.compile(
    r"\b\d{1,2}\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*\d{1,2}\s*\+?\s*)?(?:years?|yrs?)\.?(?:\s+(?:of\s+)?(?:exp(?:erience)?|exp\.))?",
    re.I,
)
_SALARY = re.compile(r"[$₹€£]\s?\d|\b\d+(?:\.\d+)?\s*(?:lpa|k|lakhs?|ctc)\b|\bctc\b|/\s*(?:month|hr|hour|year)\b", re.I)
_DOMAIN_LIKE = re.compile(r"^[\w-]+(?:\.[\w-]+)*\.(?:com|ai|io|in|co|dev|app|tech|org|net|so|xyz|us|uk|de)$", re.I)
_LOCATION_WORDS = re.compile(
    r"\b(?:india|worldwide|global|anywhere|apac|emea|usa|us|uk|europe|remote|hybrid|on-?site|"
    r"delhi|ncr|new\s+delhi|gurgaon|gurugram|noida|bangalore|bengaluru|pune|mumbai|hyderabad|chennai|kolkata|"
    r"ahmedabad|jaipur|indore|chandigarh|mohali|kochi|coimbatore|trivandrum|nagpur|lucknow|bhubaneswar)\b",
    re.I,
)
_ROLE_WORD = re.compile(
    r"\b(?:engineer|developer|programmer|architect|scientist|analyst|designer|intern|lead|manager|consultant|"
    r"specialist|administrator|devops|sre|tester|qa|researcher|builder|head|director|officer|associate|trainee)s?\b",
    re.I,
)
_PLURAL = re.compile(
    r"\b(Engineer|Developer|Programmer|Architect|Scientist|Analyst|Designer|Intern|Consultant|Specialist|"
    r"Researcher|Builder|Tester|Trainee|Associate)s\b",
    re.I,
)
_LEGAL = re.compile(
    r"\b(?:inc|llc|ltd|limited|pvt|private|corp|corporation|co|gmbh|plc|technologies|technology|tech|solutions|"
    r"labs|software|systems|group|global|india|the)\b\.?",
    re.I,
)


def company_slugs(company: str | None) -> set[str]:
    """'Euphoric Thought Technologies Pvt Ltd' -> {'euphoricthoughttechnologiespvtltd', 'euphoricthought'}."""
    if not company:
        return set()
    full = re.sub(r"[^a-z0-9]", "", company.lower())
    core = re.sub(r"[^a-z0-9]", "", _LEGAL.sub(" ", company.lower()))
    return {s for s in (full, core) if len(s) >= 3}


def _is_company(segment: str, slugs: set[str]) -> bool:
    seg = segment.strip().lower()
    if _DOMAIN_LIKE.match(seg):
        return True
    flat = re.sub(r"[^a-z0-9]", "", seg)
    return bool(flat) and any(flat == s or (len(flat) >= 4 and (s.startswith(flat) or flat.startswith(s))) for s in slugs)


def _is_noise_segment(segment: str, slugs: set[str]) -> bool:
    seg = segment.strip(" .,:;-–—|()[]")
    if not seg:
        return True
    if _is_company(seg, slugs) or _SALARY.search(seg):
        return True
    rest = _NOISE_WORD.sub(" ", seg)
    rest = _EXPERIENCE.sub(" ", rest)
    rest = _LOCATION_WORDS.sub(" ", rest)
    rest = re.sub(r"\b(?:experience|exp|only|based|and|or|in|of|for|candidates?|preferred|immediate|joiners?|job|role|position|opening)\b", " ", rest, flags=re.I)
    return not re.sub(r"[\W_]+", "", rest)


def clean_job_title(raw: str | None, company: str | None = None) -> str:
    original = re.sub(r"\s+", " ", (raw or "")).strip()
    if not original:
        return ""
    slugs = company_slugs(company)
    t = original

    # Bracketed noise: "(Remote)", "[2-4 yrs]", "(Immediate Joiner)", "(India)". "(AI/ML)" stays.
    t = re.sub(r"[(\[]([^()\[\]]*)[)\]]", lambda m: " " if _is_noise_segment(m.group(1), slugs) else m.group(0), t)

    # Trailing " - Company", " | Bangalore | 2-4 yrs", ", remote, full-time contract, $2000/month", " at Company".
    # Split on spaced separators only, so "2-4 yrs" and "$2000-2500/month" stay one piece.
    parts = re.split(r"(\s+[-–—@]\s+|\s+at\s+|\s*\|\s*|\s*,\s*)", t)
    while len(parts) >= 3 and _is_noise_segment(parts[-1], slugs):
        parts = parts[:-2]
    t = "".join(parts)

    for _ in range(2):  # "We are hiring! Urgent hiring for ..."
        t = _PREFIX.sub("", t)
    t = _NOISE_WORD.sub(" ", t)
    t = _EXPERIENCE.sub(" ", t)
    t = _ARTICLE.sub("", t.strip())
    t = _PLURAL.sub(lambda m: m.group(1), t)
    t = re.sub(r"\s*[-–—|,:]\s*$", "", t)
    t = re.sub(r"^\s*[-–—|,:!]\s*", "", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" .,:;-–—|")

    if len(t) < 3 or not re.search(r"[A-Za-z]{2,}", t):
        return original
    if _ROLE_WORD.search(original) and not _ROLE_WORD.search(t):
        return original  # cleaning ate the role itself: keep what the page said
    return t
