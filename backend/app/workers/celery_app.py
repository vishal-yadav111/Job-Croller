"""Celery app + beat schedule (Redis broker).

Queues: default (pipelines, replies, follow-ups), outbound (dispatch + delivery), hunting, research.
start.bat runs two workers and beat. By hand, from the repo root with PYTHONPATH=backend:
      celery -A app.workers.celery_app:celery_app worker -Q default,hunting,research -n main@%h
      celery -A app.workers.celery_app:celery_app worker -Q outbound -n outbound@%h
      celery -A app.workers.celery_app:celery_app beat
Windows has no prefork pool, so workers use the solo pool (one task at a time per worker); the separate
outbound worker keeps sending on time while a long pipeline runs.
"""

from __future__ import annotations

import sys
from datetime import timedelta

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

celery_app = Celery("jobpilot", broker=settings.celery_broker_url, backend=settings.celery_result_backend, include=["app.workers.tasks"])

celery_app.conf.update(
    worker_pool="solo" if sys.platform == "win32" else "prefork",
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone=settings.timezone,
    enable_utc=True,
    # Re-deliver a task if its worker dies mid-run. Safe here: graph runs resume from checkpoints, and
    # delivery has a Redis sent-marker that prevents a second send.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": 3600},
    result_expires=timedelta(days=1),
    task_soft_time_limit=840,
    task_time_limit=900,
    task_routes={
        "jobpilot.dispatch_due_outreach": {"queue": "outbound"},
        "jobpilot.deliver_outreach": {"queue": "outbound"},
        "jobpilot.hunt_jobs": {"queue": "hunting"},
        "jobpilot.run_market_research": {"queue": "research"},
    },
    task_default_queue="default",
)

celery_app.conf.beat_schedule = {
    "dispatch-due-outreach": {"task": "jobpilot.dispatch_due_outreach", "schedule": 60.0},
    "poll-gmail-replies": {"task": "jobpilot.poll_gmail_replies", "schedule": float(settings.gmail_poll_interval_seconds)},
    "ensure-gmail-watch": {"task": "jobpilot.ensure_gmail_watch", "schedule": timedelta(hours=12)},
    "hunt-jobs": {"task": "jobpilot.hunt_jobs", "schedule": crontab(minute=15, hour=f"*/{settings.hunt_interval_hours}")},
    "start-pending-pipelines": {"task": "jobpilot.start_pending_pipelines", "schedule": timedelta(minutes=20)},
    "generate-due-followups": {"task": "jobpilot.generate_due_followups", "schedule": timedelta(minutes=15)},
    "weekly-market-research": {
        "task": "jobpilot.run_market_research",
        # Python weekday 0 = Monday; cron day_of_week 0 = Sunday.
        "schedule": crontab(minute=30, hour=settings.research_hour, day_of_week=(settings.research_weekday + 1) % 7),
    },
    "sync-evidence-bank": {"task": "jobpilot.sync_evidence_bank", "schedule": crontab(minute=0, hour=3)},
    "daily-ai-scout": {"task": "jobpilot.run_ai_scout", "schedule": crontab(minute=5, hour=settings.ai_scout_hour)},
    "sync-job-alerts": {"task": "jobpilot.sync_job_alerts", "schedule": crontab(minute=40, hour="*/3")},
    "weekly-criteria-refresh": {
        "task": "jobpilot.refresh_search_criteria",
        # Same weekday as the research report, an hour or more before it.
        "schedule": crontab(minute=0, hour=settings.criteria_refresh_hour, day_of_week=(settings.research_weekday + 1) % 7),
    },
}
