"""Offline unit tests for review fixes and referral outreach helpers."""

from __future__ import annotations

import asyncio
import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agents.adk_agents.outreach_writer_agent import build_short_referral_dm  # noqa: E402
from app.models.entities import OutreachStatus, SequenceStep  # noqa: E402
from app.models.schemas import CandidateProfile, EvidenceEntry, Identity  # noqa: E402
from app.services.ats_connectors import extract_tech_stack  # noqa: E402
from app.services.criteria import remote_region_restriction  # noqa: E402
from app.services.enrichment_service import contacts_from_text  # noqa: E402
from app.services.outreach_delivery import deliver  # noqa: E402


class ReviewFixesTest(unittest.TestCase):
    def test_remote_region_ignores_global_in_title_when_location_is_us(self) -> None:
        self.assertEqual(remote_region_restriction("Remote - US only", "Global Payments Engineer"), "US")
        self.assertIsNone(remote_region_restriction("Remote - Worldwide", "Backend Engineer"))
        self.assertIsNone(remote_region_restriction("Remote", "Software Engineer (India)"))

    def test_dotnet_url_does_not_trigger_csharp(self) -> None:
        stack = extract_tech_stack("Visit https://example.net/careers to apply for this Python role.")
        self.assertNotIn("C#", stack)
        self.assertNotIn(".NET", stack)
        self.assertIn("Python", stack)

        cs_stack = extract_tech_stack("Building services with C# and .NET Core.")
        self.assertIn("C#", cs_stack)
        self.assertIn(".NET", cs_stack)

    def test_contacts_from_text_skips_invalid_email_syntax(self) -> None:
        text = "Email bad..address@acme.com or hiring@acme.com for details."
        found = contacts_from_text(text, "acme.com", "Acme")
        self.assertEqual([str(c.email) for c in found], ["hiring@acme.com"])

    def test_short_referral_dm_contains_role_company_and_project(self) -> None:
        profile = CandidateProfile(
            identity=Identity(first_name="Vishal", full_name="Vishal Yadav"),
            headline="Full Stack & AI Engineer",
            years_experience=2,
            evidence_bank=[EvidenceEntry(slug="jobpilot", name="JobPilot", summary="Automated job copilot")],
        )
        dm = build_short_referral_dm(
            job_title="Full Stack Engineer",
            company="Acme",
            apply_url="https://acme.com/jobs/1",
            profile=profile,
            project_names=["JobPilot"],
            contact_first_name="Asha",
            matched_stack=["Python", "React"],
        )
        self.assertIn("Hi Asha,", dm)
        self.assertIn("Full Stack Engineer", dm)
        self.assertIn("Acme", dm)
        self.assertIn("JobPilot", dm)
        self.assertIn("Python, React", dm)
        self.assertIn("referral", dm.lower())

    def test_deliver_sent_marker_returns_job_id_and_step(self) -> None:
        fake_outreach = SimpleNamespace(
            id=7,
            job_id=42,
            sequence_step=SequenceStep.INITIAL,
            status=OutreachStatus.SCHEDULED,
            error=None,
        )

        class FakeSession:
            async def get(self, model, pk, with_for_update=False):  # noqa: ANN001
                return fake_outreach

        @asynccontextmanager
        async def fake_scope():
            yield FakeSession()

        class FakeRedis:
            async def exists(self, key: str) -> int:
                return 1

        guard = SimpleNamespace(redis=FakeRedis())
        with patch("app.services.outreach_delivery.session_scope", fake_scope):
            outcome = asyncio.run(deliver(7, guard=guard, gmail=object()))  # type: ignore[arg-type]

        self.assertEqual(outcome.result, "failed")
        self.assertEqual(outcome.job_id, 42)
        self.assertEqual(outcome.step, SequenceStep.INITIAL)
        self.assertTrue(outcome.terminal)
        self.assertEqual(fake_outreach.status, OutreachStatus.FAILED)


    def test_outbound_guard_reads_fallback_to_db_when_redis_down(self) -> None:
        from app.core.security import OutboundGuard
        from app.models.entities import SystemFlag

        class BrokenRedis:
            async def get(self, key: str):
                raise ConnectionError("redis down")

            async def set(self, *args, **kwargs):
                raise ConnectionError("redis down")

            async def delete(self, *args, **kwargs):
                raise ConnectionError("redis down")

        class FakeSession:
            async def get(self, model, key):
                return SystemFlag(key=key, value={"paused": True})

            async def execute(self, stmt):
                return SimpleNamespace(scalar_one=lambda: 3)

        guard = OutboundGuard(redis=BrokenRedis())  # type: ignore[arg-type]
        self.assertTrue(asyncio.run(guard.is_outbound_paused(FakeSession())))  # type: ignore[arg-type]
        self.assertEqual(asyncio.run(guard.sends_today(FakeSession(), "me@example.com")), 3)  # type: ignore[arg-type]


    def test_publish_event_delivers_locally_without_redis(self) -> None:
        from app.core.events import publish_event, subscribe_local, unsubscribe_local

        async def run() -> str:
            q = subscribe_local()
            try:
                with patch("app.core.events.get_redis", side_effect=ConnectionError("redis down")):
                    await publish_event("hunt_finished", new_jobs=4, errors=0)
                return q.get_nowait()
            finally:
                unsubscribe_local(q)

        raw = asyncio.run(run())
        self.assertIn('"hunt_finished"', raw)
        self.assertIn('"new_jobs": 4', raw)


    def test_hunt_status_tracks_sources_accepted_and_rejections(self) -> None:
        from app.services import hunt_status

        async def run() -> dict:
            await hunt_status.begin_hunt("manual", [("arbeitnow", "global"), ("jobicy", "python")])
            await hunt_status.record_source("arbeitnow", "global", fetched=12)
            await hunt_status.record_source("jobicy", "python", fetched=0, error="timeout")
            snap = await hunt_status.finish_hunt(
                fetched_total=12,
                new_jobs=2,
                already_known=3,
                filtered_out=6,
                too_old=1,
                duplicates_in_batch=0,
                skipped_sources=[],
                errors=[{"source": "jobicy", "board": "python", "error": "timeout"}],
                accepted=[{"title": "Python Engineer", "company": "Acme", "source": "arbeitnow", "location": "Remote"}],
                rejected=[{"title": "Senior Dev", "company": "Beta", "source": "arbeitnow", "location": "Remote", "stage": "role_filter", "reason": "Senior/Lead title excluded"}],
            )
            hunt_status.record_pipeline_rejections([
                {"title": "Remote US Dev", "company": "Gamma", "source": "arbeitnow", "location": "US", "stage": "deterministic_fit", "reason": "limited to US (not open to India)"}
            ])
            return hunt_status.get_hunt_status()

        with patch("app.core.events.get_redis", side_effect=ConnectionError("redis down")):
            st = asyncio.run(run())
        self.assertFalse(st["running"])
        self.assertEqual(st["totals"]["fetched_total"], 12)
        self.assertEqual(st["totals"]["filtered_out"], 7)
        self.assertEqual(len(st["accepted"]), 1)
        self.assertEqual(len(st["rejected"]), 2)
        self.assertEqual(st["sources"]["jobicy:python"]["status"], "error")


    def test_all_requested_indian_cities_supported(self) -> None:
        from app.agents.orchestrator_graph import INDIA_LOCATION_TOKENS
        from app.core.config import Settings
        from app.services.board_catalog import CURATED_COMPANIES, slug_guesses_for

        s = Settings()
        cities = ["Delhi", "NCR", "Gurgaon", "Pune", "Mumbai", "Bengaluru", "Hyderabad", "Chennai", "Andhra Pradesh"]
        for c in cities:
            self.assertIn(c, s.target_cities)
            self.assertIn(c.lower(), INDIA_LOCATION_TOKENS)
            self.assertIsNone(remote_region_restriction(f"Remote - {c}", "Software Engineer"))
        self.assertIsNone(remote_region_restriction("Remote - Visakhapatnam, India", "AI Engineer"))
        self.assertIsNone(remote_region_restriction("Remote - Vijayawada", "Backend Engineer"))
        self.assertGreaterEqual(len(CURATED_COMPANIES), 100)
        self.assertIn("razorpay", slug_guesses_for("Razorpay", "razorpay.com"))


if __name__ == "__main__":
    unittest.main()
