"""Unit tests for Gmail job-alert parsing and extension instant evaluation."""

from __future__ import annotations

import asyncio
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.main import ExtensionEvaluateIn, extension_evaluate  # noqa: E402
from app.services.job_alerts import match_job_link, parse_alert_email, to_normalized  # noqa: E402


class JobAlertsTest(unittest.TestCase):
    def test_match_job_link_four_major_platforms(self) -> None:
        self.assertEqual(
            match_job_link("https://www.linkedin.com/comm/jobs/view/full-stack-developer-at-acme-4012345678/?trackingId=abc"),
            ("LinkedIn", "https://www.linkedin.com/jobs/view/4012345678/"),
        )
        self.assertEqual(
            match_job_link("https://in.indeed.com/rc/clk?jk=abcdef123456&fccid=1"),
            ("Indeed", "https://in.indeed.com/viewjob?jk=abcdef123456"),
        )
        self.assertEqual(
            match_job_link("https://www.naukri.com/job-listings-python-developer-acme-123456789?src=email"),
            ("Naukri", "https://www.naukri.com/job-listings-python-developer-acme-123456789"),
        )
        self.assertEqual(
            match_job_link("https://www.glassdoor.co.in/job-listing/software-engineer-acme-JV_IC115_KO0,17.htm?jl=100999888777"),
            ("Glassdoor", "https://www.glassdoor.co.in/job-listing/x?jl=100999888777"),
        )
        self.assertEqual(
            match_job_link("https://www.glassdoor.com/partner/jobListing.htm?pos=101&ao=1136043&jobListingId=100999888778"),
            ("Glassdoor", "https://www.glassdoor.co.in/job-listing/x?jl=100999888778"),
        )

    def test_parse_alert_email_extracts_cards_and_skips_noise(self) -> None:
        html = """
        <html><body>
        <table>
          <tr><td>
            <a href="https://www.linkedin.com/comm/jobs/view/4012345678/?trackingId=xyz">Full Stack Engineer</a>
            <div>Acme Corp · Bengaluru, India</div>
            <div>Easy Apply</div>
          </td></tr>
          <tr><td>
            <a href="https://in.indeed.com/rc/clk?jk=abcdef123456">Backend Developer</a>
            <div>Beta Inc · Remote</div>
          </td></tr>
          <tr><td>
            <a href="https://www.naukri.com/job-listings-ai-engineer-gamma-987654">AI Engineer</a>
            <div>Gamma Labs · Gurugram</div>
          </td></tr>
          <tr><td>
            <a href="https://www.glassdoor.co.in/job-listing/python-dev-delta-JV_IC115_KO0,10.htm?jl=555666777">Python Developer</a>
            <div>Delta Tech · Noida</div>
          </td></tr>
          <tr><td>
            <a href="https://www.linkedin.com/comm/jobs/alerts/unsubscribe">Unsubscribe</a>
          </td></tr>
        </table>
        </body></html>
        """
        dt = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
        jobs = parse_alert_email(html, email_date=dt)
        self.assertEqual(len(jobs), 4)
        self.assertEqual([j.site for j in jobs], ["LinkedIn", "Indeed", "Naukri", "Glassdoor"])
        self.assertEqual(jobs[0].title, "Full Stack Engineer")
        self.assertEqual(jobs[0].company, "Acme Corp")
        self.assertEqual(jobs[0].location, "Bengaluru, India")
        self.assertEqual(to_normalized(jobs[0]).source.value, "email_alert")

    def test_extension_evaluate_skips_wellfound_senior_eu_remote_role(self) -> None:
        result = asyncio.run(
            extension_evaluate(
                ExtensionEvaluateIn(
                    title="Senior AI-Native Engineer | Remote",
                    company_name="360Dialog",
                    location="Remote (Spain • Turkey)",
                    remote_type="remote",
                    hires_in="Spain - Turkey - Romania - Poland - Ukraine - Serbia",
                    relocation="Not Allowed",
                    visa_sponsorship="Not Available",
                    jd_text="We build AI agents using Python, Node.js, and React in the WhatsApp Business ecosystem.",
                )
            )
        )
        self.assertEqual(result["verdict"], "SKIP")
        self.assertFalse(result["passed"])
        self.assertTrue(any("Senior" in r for r in result["reasons"]))
        self.assertTrue(any("Spain" in r for r in result["reasons"]))
        self.assertTrue(any("Visa" in w for w in result["warnings"]))
        self.assertTrue(any("Relocation" in w for w in result["warnings"]))
        self.assertIn("Python", result["matched_skills"])


if __name__ == "__main__":
    unittest.main()
