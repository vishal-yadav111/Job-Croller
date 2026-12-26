"""Which application pages JobPilot may help fill, and how a page URL maps back to a saved job.

Only company applicant-tracking pages are supported: Greenhouse, Lever, Ashby and Workable. These are the
company's own application forms. Job boards that forbid automation (LinkedIn, Indeed, Naukri, Glassdoor,
Wellfound, Instahyre) are deliberately NOT supported, and the extension does not run on them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlparse, urlunparse

from app.models.entities import ATSType, JobSource

SUPPORTED_HOSTS: dict[str, ATSType] = {
    "boards.greenhouse.io": ATSType.GREENHOUSE,
    "job-boards.greenhouse.io": ATSType.GREENHOUSE,
    "boards.eu.greenhouse.io": ATSType.GREENHOUSE,
    "job-boards.eu.greenhouse.io": ATSType.GREENHOUSE,
    "jobs.lever.co": ATSType.LEVER,
    "jobs.eu.lever.co": ATSType.LEVER,
    "jobs.ashbyhq.com": ATSType.ASHBY,
    "apply.workable.com": ATSType.WORKABLE,
}

BLOCKED_HOST_RX = re.compile(
    r"(?:^|\.)(?:linkedin\.com|indeed\.[a-z.]+|naukri\.com|glassdoor\.[a-z.]+|wellfound\.com|angel\.co|"
    r"instahyre\.com|foundit\.in|monsterindia\.com|shine\.com|internshala\.com)$",
    re.I,
)

_ATS_SOURCE = {
    ATSType.GREENHOUSE: JobSource.GREENHOUSE,
    ATSType.LEVER: JobSource.LEVER,
    ATSType.ASHBY: JobSource.ASHBY,
    ATSType.WORKABLE: JobSource.WORKABLE,
}

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


@dataclass(frozen=True)
class AtsRef:
    ats: ATSType
    board: str
    job_id: str

    @property
    def source(self) -> JobSource:
        return _ATS_SOURCE[self.ats]

    @property
    def manual_key(self) -> str:
        """source_job_id used when the user imports this page as a job."""
        return f"{self.ats.value}:{self.board}:{self.job_id}"


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_blocked(url: str) -> bool:
    return bool(BLOCKED_HOST_RX.search(host_of(url)))


def is_supported(url: str) -> bool:
    return host_of(url) in SUPPORTED_HOSTS


def parse_ats_url(url: str) -> AtsRef | None:
    """Board + job id from a supported application URL, or None."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    ats = SUPPORTED_HOSTS.get(host)
    if ats is None:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    query = parse_qs(parsed.query)

    if ats is ATSType.GREENHOUSE:
        # /embed/job_app?for=<board>&token=<id>   (iframe on a company careers page)
        if parts[:2] == ["embed", "job_app"]:
            board, token = (query.get("for") or [""])[0], (query.get("token") or [""])[0]
            return AtsRef(ats, board, token) if board and token.isdigit() else None
        # /<board>/jobs/<id>
        if len(parts) >= 3 and parts[1] == "jobs" and parts[2].isdigit():
            return AtsRef(ats, parts[0], parts[2])
        return None
    if ats is ATSType.LEVER:
        # /<company>/<uuid>[/apply]
        if len(parts) >= 2 and re.fullmatch(_UUID, parts[1], re.I):
            return AtsRef(ats, parts[0], parts[1].lower())
        return None
    if ats is ATSType.ASHBY:
        # /<org>/<uuid>[/application]
        if len(parts) >= 2 and re.fullmatch(_UUID, parts[1], re.I):
            return AtsRef(ats, parts[0], parts[1].lower())
        return None
    if ats is ATSType.WORKABLE:
        # /<account>/j/<shortcode>[/apply]
        if len(parts) >= 3 and parts[1] == "j":
            return AtsRef(ats, parts[0], parts[2].upper())
        return None
    return None


def application_url(url: str) -> str:
    """The URL of the form itself (Lever and Ashby show the description first; the form is one step deeper)."""
    ref = parse_ats_url(url)
    if ref is None:
        return url
    parsed = urlparse(url)
    path = parsed.path.rstrip("/")
    if ref.ats is ATSType.LEVER and not path.endswith("/apply"):
        path += "/apply"
    elif ref.ats is ATSType.ASHBY and not path.endswith("/application"):
        path += "/application"
    elif ref.ats is ATSType.WORKABLE and not path.endswith("/apply"):
        path += "/apply"
    return urlunparse(parsed._replace(path=path or "/"))


def canonical_url(url: str) -> str:
    """URL without query, fragment, trailing slash or the /apply-style suffix, for loose matching."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return url
    path = re.sub(r"/(?:apply|application)/?$", "", parsed.path.rstrip("/"))
    return urlunparse(parsed._replace(path=path, query="", fragment="", params="")).lower()
