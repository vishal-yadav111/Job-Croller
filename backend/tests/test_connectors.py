"""Offline parser tests for The Muse, SmartRecruiters, Recruitee, Arbeitnow, Working Nomads, Jobicy, RemoteOK, and Himalayas."""

from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.services.ats_connectors import (  # noqa: E402
    ArbeitnowConnector,
    BoardSpec,
    HimalayasConnector,
    JobicyConnector,
    RecruiteeConnector,
    RemoteOkConnector,
    SmartRecruitersConnector,
    TheMuseConnector,
    WorkingNomadsConnector,
)


class ConnectorsParserTest(unittest.TestCase):
    def test_the_muse_connector(self) -> None:
        payload = {
            "results": [
                {
                    "id": 101,
                    "name": "Full Stack Engineer",
                    "company": {"name": "Acme Corp"},
                    "locations": [{"name": "Flexible / Remote"}],
                    "refs": {"landing_page": "https://www.themuse.com/jobs/acme/101"},
                    "contents": "<p>Build APIs with Python and React.</p>",
                    "publication_date": "2026-12-25T10:00:00Z",
                }
            ]
        }

        async def fake_get_json(client, url, **kwargs):  # noqa: ANN001
            return payload if kwargs.get("params", {}).get("page") == "1" else {"results": []}

        with patch("app.services.ats_connectors.get_json", fake_get_json):
            jobs = asyncio.run(TheMuseConnector(None).fetch(BoardSpec("Software Engineering")))  # type: ignore[arg-type]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].source.value, "themuse")
        self.assertEqual(jobs[0].company_name, "Acme Corp")
        self.assertIn("Python", jobs[0].tech_stack)

    def test_smartrecruiters_connector(self) -> None:
        payload = {
            "content": [
                {
                    "id": "abc123",
                    "name": "Python Backend Developer",
                    "company": {"name": "Publicis Sapient"},
                    "location": {"city": "Bengaluru", "region": "KA", "country": "in", "remote": False},
                    "department": {"label": "Engineering"},
                    "releasedDate": "2026-12-24T08:00:00Z",
                }
            ]
        }

        async def fake_get_json(client, url, **kwargs):  # noqa: ANN001
            return payload

        with patch("app.services.ats_connectors.get_json", fake_get_json):
            jobs = asyncio.run(SmartRecruitersConnector(None).fetch(BoardSpec("PublicisSapient", "publicissapient.com")))  # type: ignore[arg-type]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].source.value, "smartrecruiters")
        self.assertEqual(jobs[0].location, "Bengaluru, KA, in")
        self.assertEqual(jobs[0].company_domain, "publicissapient.com")

    def test_recruitee_connector(self) -> None:
        payload = {
            "offers": [
                {
                    "id": 9,
                    "title": "AI Engineer",
                    "company_name": "Delta AI",
                    "careers_url": "https://deltaai.recruitee.com/o/ai-engineer",
                    "location": "Remote",
                    "remote": True,
                    "description": "<p>Work on LLM pipelines with FastAPI.</p>",
                    "requirements": "<p>2+ years Python.</p>",
                    "published_at": "2026-12-25T12:00:00Z",
                }
            ]
        }

        async def fake_get_json(client, url, **kwargs):  # noqa: ANN001
            return payload

        with patch("app.services.ats_connectors.get_json", fake_get_json):
            jobs = asyncio.run(RecruiteeConnector(None).fetch(BoardSpec("deltaai", "delta.ai")))  # type: ignore[arg-type]
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].source.value, "recruitee")
        self.assertIn("FastAPI", jobs[0].tech_stack)

    def test_arbeitnow_workingnomads_jobicy_remoteok_himalayas(self) -> None:
        async def fake_get(client, url, **kwargs):  # noqa: ANN001
            if "arbeitnow" in url:
                return {"data": [{"slug": "1", "title": "React Dev", "company_name": "A", "url": "https://a.com/1", "remote": True, "location": "Remote", "description": "React", "created_at": 1766650000}]}
            if "workingnomads" in url:
                return [{"title": "Node Dev", "company_name": "B", "url": "https://b.com/2", "location": "Worldwide", "description": "Node.js", "pub_date": "2026-12-25T00:00:00Z"}]
            if "jobicy" in url:
                return {"jobs": [{"id": 3, "jobTitle": "Python Dev", "companyName": "C", "url": "https://c.com/3", "jobGeo": "Anywhere", "jobDescription": "Python", "pubDate": "2026-12-25T00:00:00Z"}]}
            if "remoteok" in url:
                return [{"legal": "notice"}, {"id": 4, "position": "Full Stack Dev", "company": "D", "url": "https://remoteok.com/4", "description": "TypeScript", "date": "2026-12-25T00:00:00Z"}]
            if "himalayas" in url:
                return {"jobs": [{"guid": "5", "title": "ML Engineer", "companyName": "E", "applicationLink": "https://e.com/5", "description": "PyTorch", "pubDate": 1766650000}]}
            return {}

        with patch("app.services.ats_connectors.get_json", fake_get):
            self.assertEqual(len(asyncio.run(ArbeitnowConnector(None).fetch(BoardSpec("global")))), 1)  # type: ignore[arg-type]
            self.assertEqual(len(asyncio.run(WorkingNomadsConnector(None).fetch(BoardSpec("dev")))), 1)  # type: ignore[arg-type]
            self.assertEqual(len(asyncio.run(JobicyConnector(None).fetch(BoardSpec("python")))), 1)  # type: ignore[arg-type]
            self.assertEqual(len(asyncio.run(RemoteOkConnector(None).fetch(BoardSpec("remote")))), 1)  # type: ignore[arg-type]
            self.assertEqual(len(asyncio.run(HimalayasConnector(None).fetch(BoardSpec("remote")))), 1)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
