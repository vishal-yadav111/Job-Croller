"""Profile, resume upload, ATS match and per-job tailored resumes.

  GET  /api/profile                        your profile + onboarding checklist + resume file status
  PUT  /api/profile                        save the profile (old version backed up to data/profile_backups/)
  POST /api/profile/resume                 upload a resume (PDF/DOCX/TXT) -> proposed profile to review (not saved)
  POST /api/match                          keyword match of your profile against any job text (nothing saved)
  GET  /api/jobs/{id}/resume               latest tailored resume for a job (or none) + match numbers
  POST /api/jobs/{id}/resume               make a tailored resume for a job
  GET  /api/jobs/{id}/resume.html | .pdf   the tailored resume (your base resume if none yet)

Nothing here sends anything. Tailored resumes only use facts already in your profile.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from app.core.config import settings
from app.core.database import session_scope
from app.models.entities import Company, Job, TailoredResume
from app.models.schemas import CandidateProfile
from app.services import resume_builder as rb

router = APIRouter()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def _profile_path() -> Path:
    return settings.candidate_profile_path


def _data_dir() -> Path:
    return _profile_path().parent


def _read_raw() -> dict[str, Any]:
    return json.loads(_profile_path().read_text(encoding="utf-8"))


def _profile() -> CandidateProfile:
    from app.agents.langchain_rag import load_profile

    return load_profile()


def _resume_file() -> dict[str, Any]:
    path = settings.resume_path
    if not path.is_file():
        return {"exists": False, "name": path.name}
    st = path.stat()
    return {"exists": True, "name": path.name, "size": st.st_size,
            "updated_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat()}


# --------------------------------------------------------------------------------------------------
# Profile
# --------------------------------------------------------------------------------------------------


@router.get("/api/profile")
async def get_profile() -> dict[str, Any]:
    raw = _read_raw()
    resume = _resume_file()
    items = rb.checklist(raw, resume_file=resume["exists"])
    done = sum(1 for i in items if i["done"])
    return {
        "profile": raw,
        "checklist": items,
        "complete_pct": round(100 * done / len(items)),
        "resume_file": resume,
        "years_from_config": settings.experience_years if settings.career_start_date else None,
    }


class ProfileIn(BaseModel):
    profile: dict[str, Any]


@router.put("/api/profile")
async def save_profile(body: ProfileIn) -> dict[str, Any]:
    raw = dict(body.profile)
    try:
        CandidateProfile.model_validate(raw)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(x) for x in first["loc"])
        raise HTTPException(422, f"{where}: {first['msg']}") from exc
    current = _read_raw() if _profile_path().is_file() else {}
    for key in ("_comment", "schema_version"):  # keep the file's header
        if key in current and key not in raw:
            raw[key] = current[key]
    raw = {k: raw[k] for k in ["_comment", "schema_version", *[k for k in raw if k not in ("_comment", "schema_version")]] if k in raw}
    backups = _data_dir() / "profile_backups"
    backups.mkdir(parents=True, exist_ok=True)
    if _profile_path().is_file():
        shutil.copy2(_profile_path(), backups / f"candidate_profile-{_stamp()}.json")
    tmp = _profile_path().with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(_profile_path())
    return await get_profile()


@router.post("/api/profile/resume")
async def upload_resume(
    file: UploadFile = File(...),
    use_for_applications: bool = Form(default=False),
) -> dict[str, Any]:
    """Read an uploaded resume and propose profile changes. Saves the file; does NOT change your profile."""
    from app.agents.adk_agents.resume_agent import read_resume
    from app.services.resume_text import MAX_BYTES, ResumeReadError, extract_resume_text

    data = await file.read(MAX_BYTES + 1)
    try:
        kind, text = extract_resume_text(file.filename or "", data)
    except ResumeReadError as exc:
        raise HTTPException(422, str(exc)) from exc

    uploads = _data_dir() / "uploads"
    uploads.mkdir(parents=True, exist_ok=True)
    stored = uploads / f"resume-{_stamp()}.{kind}"
    stored.write_bytes(data)
    used = False
    if use_for_applications and kind == "pdf":
        target = settings.resume_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.is_file():
            shutil.copy2(target, uploads / f"resume-previous-{_stamp()}.pdf")
        shutil.copy2(stored, target)
        used = True

    parsed, parsed_by, warnings = await read_resume(text)
    current = _read_raw()
    proposed, notes = rb.merge_into_profile(current, parsed)
    try:
        CandidateProfile.model_validate(proposed)
    except ValidationError as exc:
        warnings.append(f"Some fields need fixing before you save: {exc.errors()[0]['msg']}")
    if use_for_applications and kind != "pdf":
        warnings.append("Only a PDF can be attached to application forms: this file was read but not set as your resume.")
    return {
        "parsed": parsed, "parsed_by": parsed_by, "proposed": proposed, "notes": notes, "warnings": warnings,
        "text_chars": len(text), "file": {"kind": kind, "saved_as": stored.name, "used_for_applications": used},
    }


# --------------------------------------------------------------------------------------------------
# Match + tailored resumes
# --------------------------------------------------------------------------------------------------


class MatchIn(BaseModel):
    title: str = Field(default="", max_length=500)
    jd_text: str = Field(default="", max_length=60000)


def _match(p: CandidateProfile, content: dict[str, Any], title: str, jd: str) -> dict[str, Any]:
    return rb.keyword_match(title=title, jd_text=jd, resume_text=rb.render_text(content), profile_text_=rb.profile_text(p))


@router.post("/api/match")
async def match_job(body: MatchIn) -> dict[str, Any]:
    p = _profile()
    return _match(p, rb.base_resume(p), body.title, body.jd_text)


async def _job(job_id: int) -> tuple[Job, Company]:
    async with session_scope() as session:
        row = (await session.execute(select(Job, Company).join(Company).where(Job.id == job_id))).first()
    if row is None:
        raise HTTPException(404, "job not found")
    return row[0], row[1]


async def _latest(job_id: int) -> TailoredResume | None:
    async with session_scope() as session:
        return await session.scalar(
            select(TailoredResume).where(TailoredResume.job_id == job_id).order_by(TailoredResume.id.desc()).limit(1))


def _row(t: TailoredResume) -> dict[str, Any]:
    return {"id": t.id, "job_id": t.job_id, "content": t.content, "match_before": t.match_before,
            "match_after": t.match_after, "model_version": t.model_version,
            "created_at": t.created_at.isoformat() if t.created_at else None}


@router.get("/api/jobs/{job_id}/resume")
async def get_job_resume(job_id: int) -> dict[str, Any]:
    job, company = await _job(job_id)
    p = _profile()
    latest = await _latest(job_id)
    base = _match(p, rb.base_resume(p), job.title, job.jd_text or "")
    out: dict[str, Any] = {"job_id": job_id, "base_match": base, "tailored": None, "tailored_match": None}
    if latest:
        out["tailored"] = _row(latest)
        out["tailored_match"] = _match(p, latest.content, job.title, job.jd_text or "")
    return out


class TailorIn(BaseModel):
    use_ai: bool = True


@router.post("/api/jobs/{job_id}/resume")
async def make_job_resume(job_id: int, body: TailorIn | None = None) -> dict[str, Any]:
    from app.agents.adk_agents.resume_agent import tailor_resume

    job, company = await _job(job_id)
    p = _profile()
    jd = job.jd_text or ""
    content, model_version = await tailor_resume(p, title=job.title, company=company.name, jd_text=jd,
                                                 use_ai=body.use_ai if body else True)
    content["target"] = {"job_id": job_id, "title": job.title, "company": company.name}
    before = _match(p, rb.base_resume(p), job.title, jd)
    after = _match(p, content, job.title, jd)
    async with session_scope() as session:
        row = TailoredResume(job_id=job_id, content=content, match_before=before["score"], match_after=after["score"],
                             model_version=model_version)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        result = _row(row)
    return {"job_id": job_id, "tailored": result, "base_match": before, "tailored_match": after}


async def _content_for(job_id: int) -> dict[str, Any]:
    latest = await _latest(job_id)
    if latest:
        return latest.content
    await _job(job_id)  # 404 for an unknown job
    return rb.base_resume(_profile())


@router.get("/api/jobs/{job_id}/resume.html", response_class=HTMLResponse)
async def job_resume_html(job_id: int) -> HTMLResponse:
    return HTMLResponse(rb.render_html(await _content_for(job_id)))


@router.get("/api/jobs/{job_id}/resume.pdf")
async def job_resume_pdf(job_id: int) -> Response:
    content = await _content_for(job_id)
    return Response(rb.render_pdf(content), media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{rb.file_stem(content)}.pdf"'})


async def tailored_pdf(job_id: int) -> tuple[bytes, str] | None:
    """The tailored PDF for a job, if one was made (used by the extension's autofill)."""
    latest = await _latest(job_id)
    if latest is None:
        return None
    return rb.render_pdf(latest.content), f"{rb.file_stem(latest.content)}.pdf"
