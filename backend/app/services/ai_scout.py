"""AI scout: every day, the AI assistants you already use search the web for jobs through the JobPilot connector.

For each assistant in AI_SCOUT_AGENTS that is installed on this computer (Claude Code, Codex for ChatGPT,
Gemini CLI), JobPilot starts it headless with the JobPilot MCP connector attached and a fixed brief:
read the criteria and profile -> web-search recent matching postings -> check fit -> add the ones that pass ->
save a report. The assistant runs on YOUR subscription/login for that tool.

Guard rails (enforced by the tools available, not just the prompt):
  - The connector has no send / submit / approve tools.
  - Claude Code runs with --strict-mcp-config, permission mode "dontAsk", only JobPilot + web search allowed,
    shell and file edits denied, and fetching LinkedIn / Naukri / Indeed / Glassdoor / Wellfound pages denied.
  - Gemini CLI gets a project settings file that excludes shell and file-writing tools.
  - Codex runs with a read-only sandbox.
  - add_job re-checks every job (rules, posting age, live link) and caps new jobs per run.

Started by Celery beat (daily, AI_SCOUT_HOUR) or "Run now" in the dashboard. The run itself happens in a
separate background process so no worker is blocked; a Redis lock prevents overlapping runs.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.core.config import PROJECT_ROOT, Settings, settings as default_settings

log = logging.getLogger("jobpilot.scout")

BACKEND_DIR = Path(__file__).resolve().parents[2]
WORK_DIR = PROJECT_ROOT / "data" / "ai_scout"
LOCK_KEY = "jobpilot:ai_scout:lock"
BLOCKED_FETCH = ("linkedin.com", "naukri.com", "indeed.com", "glassdoor.com", "glassdoor.co.in", "wellfound.com",
                 "angel.co", "instahyre.com", "foundit.in")


def python_exe() -> str:
    venv = BACKEND_DIR / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(venv if venv.exists() else Path(sys.executable))


def mcp_server_spec(run_id: int | None = None, agent: str = "interactive") -> dict[str, Any]:
    env = {"PYTHONPATH": str(BACKEND_DIR), "PYTHONIOENCODING": "utf-8", "JOBPILOT_SCOUT_AGENT": agent}
    if run_id is not None:
        env["JOBPILOT_SCOUT_RUN_ID"] = str(run_id)
    return {"command": python_exe(), "args": ["-m", "app.mcp_server"], "env": env}


# --------------------------------------------------------------------------------------------------
# Finding the CLIs
# --------------------------------------------------------------------------------------------------


def _latest(patterns: list[str]) -> str | None:
    hits: list[str] = []
    for pattern in patterns:
        hits += glob.glob(os.path.expanduser(pattern))
    return sorted(hits)[-1] if hits else None


def find_cli(agent: str, settings: Settings | None = None) -> str | None:
    s = settings or default_settings
    configured = {"claude": s.claude_cli_path, "codex": s.codex_cli_path, "gemini": s.gemini_cli_path}.get(agent)
    if configured:
        return configured if Path(configured).exists() or shutil.which(configured) else None
    found = shutil.which(agent)
    if found:
        return found
    if agent == "claude":  # the Claude Code binary bundled with the VS Code / Antigravity / Cursor extension
        exe = "claude.exe" if os.name == "nt" else "claude"
        return _latest([f"~/{d}/extensions/anthropic.claude-code-*/resources/native-binary/{exe}"
                        for d in (".vscode", ".antigravity", ".cursor", ".vscode-insiders")])
    if agent in ("codex", "gemini") and os.name == "nt":
        return _latest([f"~/AppData/Roaming/npm/{agent}.cmd"])
    return None


def agents_status(settings: Settings | None = None) -> list[dict[str, Any]]:
    s = settings or default_settings
    labels = {"claude": "Claude Code (Claude subscription)", "codex": "Codex CLI (ChatGPT plan)", "gemini": "Gemini CLI (Google account)"}
    install = {
        "claude": "Installed with the Claude Code extension, or: npm install -g @anthropic-ai/claude-code, then run `claude` once to log in",
        "codex": "npm install -g @openai/codex, then run `codex` once and sign in with ChatGPT",
        "gemini": "npm install -g @google/gemini-cli, then run `gemini` once and sign in with Google",
    }
    return [
        {"agent": a, "label": labels.get(a, a), "enabled": a in s.ai_scout_agents, "path": find_cli(a, s), "install": install.get(a, "")}
        for a in ("claude", "codex", "gemini")
    ]


# --------------------------------------------------------------------------------------------------
# The brief
# --------------------------------------------------------------------------------------------------


def scout_prompt(settings: Settings | None = None) -> str:
    s = settings or default_settings
    return f"""You are the job scout for JobPilot, the user's personal job-search system. Use ONLY the `jobpilot` tools and web search.

1. Call get_search_criteria and get_candidate_summary. Call list_best_jobs to see what is already known.
2. Run web searches for job postings published in the last {s.max_job_age_days} days that match the criteria:
   role families and tech domains from the criteria, at most the allowed years of experience, located in India
   or remote and open to candidates in India, not senior/lead/staff. Vary the searches (role x city x stack),
   e.g. "full stack developer react node gurugram", "AI engineer LLM bengaluru", "python backend developer remote India",
   and look on company career pages and Greenhouse / Lever / Ashby / Workable boards (JobPilot can fill those forms).
   About 15-25 searches in total.
3. Do NOT open or fetch LinkedIn, Naukri, Indeed, Glassdoor, Wellfound, Instahyre or Foundit pages. If a search result
   points there, you may still use the title / company / location / snippet shown in the search result itself.
4. For each promising posting call check_job_fit with the details you actually saw (and the posted date if shown).
   If it passes, call add_job with exactly those details. Never invent a job, link, company or date. Add at most
   {s.ai_scout_max_new_jobs} jobs; prefer quality and freshness over volume. Skip anything already in list_best_jobs.
5. Finish by calling save_scout_report with a short markdown report: the jobs you added (title, company, location,
   link, one line on why it fits), companies that seem to be hiring for these roles, and anything you could not verify.

You cannot send messages, apply or submit anything: the user does that. Keep going without asking questions."""


# --------------------------------------------------------------------------------------------------
# Command lines
# --------------------------------------------------------------------------------------------------


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def build_command(agent: str, cli: str, run_id: int, settings: Settings | None = None) -> tuple[list[str], Path, str]:
    """(argv, working directory, stdin text)."""
    s = settings or default_settings
    prompt = scout_prompt(s)
    spec = mcp_server_spec(run_id, agent)
    work = WORK_DIR / agent
    work.mkdir(parents=True, exist_ok=True)

    if agent == "claude":
        cfg = _write_json(work / "mcp.json", {"mcpServers": {"jobpilot": {"type": "stdio", **spec}}})
        deny = ["Bash", "PowerShell", "Edit", "Write", "NotebookEdit", "Task", "Agent"] + [f"WebFetch(domain:{d})" for d in BLOCKED_FETCH]
        argv = [cli, "-p", "--mcp-config", str(cfg), "--strict-mcp-config",
                "--permission-mode", "dontAsk", "--output-format", "json", "--no-session-persistence",
                "--max-budget-usd", str(s.ai_scout_max_budget_usd),
                "--allowedTools", "mcp__jobpilot", "WebSearch", "WebFetch",
                "--disallowedTools", *deny]
        return argv, work, prompt

    if agent == "gemini":
        _write_json(work / ".gemini" / "settings.json", {
            "mcpServers": {"jobpilot": {**spec, "cwd": str(BACKEND_DIR), "trust": True, "timeout": 120000}},
            "excludeTools": ["run_shell_command", "write_file", "replace", "web_fetch"],
            "tools": {"exclude": ["run_shell_command", "write_file", "replace", "web_fetch"]},
        })
        return [cli, "--yolo", "--prompt", prompt], work, ""

    if agent == "codex":
        env_inline = "{" + ", ".join(f'{k} = "{v}"' for k, v in spec["env"].items()).replace("\\", "/") + "}"
        args_inline = json.dumps(spec["args"])
        argv = [cli, "exec", "--skip-git-repo-check", "--sandbox", "read-only",
                "-c", f'mcp_servers.jobpilot.command="{spec["command"].replace(chr(92), "/")}"',
                "-c", f"mcp_servers.jobpilot.args={args_inline}",
                "-c", f"mcp_servers.jobpilot.env={env_inline}",
                "-c", "tools.web_search=true",
                "-"]
        return argv, work, prompt

    raise ValueError(f"unknown agent {agent!r}")


# --------------------------------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------------------------------


def _summary_from_output(agent: str, stdout: str) -> tuple[str | None, float | None, bool]:
    """(final text, cost in USD if reported, is_error)."""
    if agent == "claude":
        try:
            data = json.loads(stdout.strip().splitlines()[-1])
            return data.get("result"), data.get("total_cost_usd"), bool(data.get("is_error"))
        except (ValueError, IndexError):
            pass
    text = stdout.strip()
    return (text[-8000:] if text else None), None, False


async def run_agent_once(agent: str, *, trigger: str = "schedule", settings: Settings | None = None) -> dict[str, Any]:
    import asyncio

    from sqlalchemy import update

    from app.core.database import session_scope
    from app.models.entities import ScoutRun

    s = settings or default_settings
    cli = find_cli(agent, s)
    async with session_scope() as session:
        run = ScoutRun(agent=agent, trigger=trigger, status="running")
        session.add(run)
        await session.flush()
        run_id = run.id
    if not cli:
        async with session_scope() as session:
            await session.execute(update(ScoutRun).where(ScoutRun.id == run_id).values(
                status="skipped", error=f"{agent} is not installed", finished_at=datetime.now(timezone.utc)))
        return {"agent": agent, "run_id": run_id, "status": "skipped"}

    argv, cwd, stdin = build_command(agent, cli, run_id, s)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "NO_COLOR": "1"}

    def call() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            argv, cwd=cwd, input=stdin, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=s.ai_scout_timeout_minutes * 60, env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    status, error, final, cost = "ok", None, None, None
    try:
        proc = await asyncio.to_thread(call)
        final, cost, is_error = _summary_from_output(agent, proc.stdout)
        if proc.returncode != 0 or is_error:
            status = "failed"
            error = (proc.stderr.strip() or final or f"exit code {proc.returncode}")[-4000:]
    except subprocess.TimeoutExpired:
        status, error = "failed", f"timed out after {s.ai_scout_timeout_minutes} minutes"
    except OSError as exc:
        status, error = "failed", f"could not start {agent}: {exc}"

    async with session_scope() as session:
        run = await session.get(ScoutRun, run_id)
        run.status, run.error, run.cost_usd = status, error, cost
        run.finished_at = datetime.now(timezone.utc)
        if not run.summary and final:
            run.summary = final[:20000]
        result = {"agent": agent, "run_id": run_id, "status": status, "jobs_added": run.jobs_added, "error": error}
    log.info("AI scout %s finished: %s", agent, result)
    return result


async def run_all(trigger: str = "schedule", only: str | None = None, settings: Settings | None = None) -> list[dict[str, Any]]:
    from app.core.events import publish_event
    from app.core.security import get_redis

    s = settings or default_settings
    redis = get_redis()
    if not await redis.set(LOCK_KEY, trigger, nx=True, ex=(s.ai_scout_timeout_minutes * 3 + 10) * 60):
        log.info("AI scout already running; skipped")
        return [{"status": "already_running"}]
    results = []
    try:
        for agent in ([only] if only else s.ai_scout_agents):
            if find_cli(agent, s) is None and not only:
                continue  # not installed: nothing to record for scheduled runs
            await publish_event("scout_started", agent=agent)
            results.append(await run_agent_once(agent, trigger=trigger, settings=s))
            await publish_event("scout_finished", **results[-1])
    finally:
        await redis.delete(LOCK_KEY)
    if any(r.get("jobs_added") for r in results):
        await publish_event("hunt_scout_jobs", added=sum(r.get("jobs_added") or 0 for r in results))
    return results


def launch_background(trigger: str = "manual", only: str | None = None) -> int:
    """Start the scout in its own process (returns its PID) so the API / Celery worker returns immediately."""
    argv = [python_exe(), "-m", "app.services.ai_scout", "--trigger", trigger] + (["--agent", only] if only else [])
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(WORK_DIR / "scout.log", "a", encoding="utf-8")  # noqa: SIM115 - handed to the child
    proc = subprocess.Popen(argv, cwd=BACKEND_DIR, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            env={**os.environ, "PYTHONPATH": str(BACKEND_DIR)}, creationflags=flags, close_fds=True)
    return proc.pid


def snippets() -> dict[str, str]:
    """Config to use the connector yourself from each app."""
    spec = mcp_server_spec()
    py, env = spec["command"], spec["env"]
    return {
        "claude_code": f'claude mcp add jobpilot --scope user -e PYTHONPATH="{env["PYTHONPATH"]}" -- "{py}" -m app.mcp_server',
        "claude_desktop": json.dumps({"mcpServers": {"jobpilot": {"command": py, "args": spec["args"], "env": {"PYTHONPATH": env["PYTHONPATH"]}}}}, indent=2),
        "codex": (
            "[mcp_servers.jobpilot]\n"
            f'command = "{py.replace(chr(92), "/")}"\n'
            'args = ["-m", "app.mcp_server"]\n'
            f'env = {{ PYTHONPATH = "{env["PYTHONPATH"].replace(chr(92), "/")}" }}\n'
        ),
        "gemini": json.dumps({"mcpServers": {"jobpilot": {"command": py, "args": spec["args"], "env": {"PYTHONPATH": env["PYTHONPATH"]}, "cwd": env["PYTHONPATH"]}}}, indent=2),
    }


if __name__ == "__main__":
    import argparse

    from app.core import aio

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Run the JobPilot AI scout now")
    ap.add_argument("--trigger", default="manual")
    ap.add_argument("--agent", choices=["claude", "codex", "gemini"])
    a = ap.parse_args()
    print(json.dumps(aio.run(run_all(a.trigger, a.agent)), default=str, indent=2))
