# JobPilot OS — Chrome Extension Copilot

Safe, user-triggered Manifest V3 extension that connects your browser to your local **JobPilot OS** backend (`http://localhost:8000`).

## What it does
1. **Save & Draft Referral Email (1 click):** When *you* open a job posting (LinkedIn, Indeed, Naukri, Glassdoor, Greenhouse, Lever, Ashby, Workable, or any career page), click the extension icon to read that single visible tab and send it to `POST /api/jobs/manual` with `outreach_mode: "referral"`.
   - JobPilot automatically runs the pipeline: rule filter → fit scoring → contact lookup (JD emails / Hunter / Apollo) → RAG project matching → grounded referral email draft → QA guard → Approval Queue.
   - Also gives you a 1-click **Copy DM** for short referral messages.
2. **Autofill form (never auto-submits):** Fills standard application fields and tailored answers on Greenhouse, Lever, Ashby, Workable, and generic forms, highlights filled fields in green and missing required fields in amber, and leaves **Submit** for you.
3. **Mark as Applied:** Logs your manual submission back to JobPilot so your dashboard and follow-ups stay accurate.

No background scraping, no automated browsing, no auto-submitting, and no bypassing platform checks.

## Install in Chrome
1. Start JobPilot OS (`start.bat`).
2. Open `chrome://extensions` in Chrome.
3. Enable **Developer mode** (top right).
4. Click **Load unpacked** and select this `extension/` folder.
5. Open the extension popup → **Settings**, verify `http://localhost:8000` (and paste `API_TOKEN` from `.env` if set), and click **Save & Test**.
