# JobPilot OS — Chrome Extension Copilot

Safe, user-triggered Manifest V3 extension that connects your browser to your local **JobPilot OS** backend (`http://localhost:8000`).

## What it does
1. **Save & Draft Referral Email (1 click):** When *you* open a job posting (LinkedIn, Indeed, Naukri, Glassdoor, Greenhouse, Lever, Ashby, Workable, or any career page), click the extension icon to read that single visible tab and send it to `POST /api/jobs/manual` with `outreach_mode: "referral"`.
   - JobPilot automatically runs the pipeline: rule filter → fit scoring → contact lookup (JD emails / Hunter / Apollo) → RAG project matching → grounded referral email draft → QA guard → Approval Queue.
   - Also gives you a 1-click **Copy DM** for short referral messages.
2. **Autofill form (never auto-submits):** Fills standard application fields and tailored answers on Greenhouse, Lever, Ashby, Workable, and generic forms, highlights filled fields in green and missing required fields in amber, and leaves **Submit** for you.
3. **Read the job properly (v1.1):** pulls the real title, company, company LinkedIn page, location, posted date, applicants, workplace type, salary, "Meet the hiring team" names and any emails or company website on the page. Every page you open with the popup is saved under **Captured pages**; the server cleans titles such as "Hiring Full Time Remote Python Developers - Parsewave.ai" to "Python Developer" and finds the company website.
4. **Find people / send status:** *Find people* looks up people and work emails at the company (Hunter / GetProspect official APIs); the popup also shows why nothing can be sent yet (dry run, Gmail not connected, no contact).
5. **Resume match & tailored resume (v1.2):** on any job page the popup shows how many of the job's keywords your resume covers, and which ones you don't list. After saving a job, *Tailor resume* makes a version for that job from your own profile facts (fact-checked: no new numbers or tools) and *Download PDF* saves it. *Autofill form* attaches that PDF to the form's resume field. Settings shows what's missing from your profile; upload your resume on the dashboard's Profile & resume page.
6. **LinkedIn assist (v1.3, max 5 a day):** the LinkedIn tab lists today's drafted notes/messages. Open the person's message box (or Connect → Add a note), click *Fill* and the draft is typed in; you press Send and click *I sent it*. The server refuses to fill more than `LINKEDIN_DAILY_LIMIT` (default 5) per day. It never clicks, navigates or sends.
7. **Mark as Applied:** Logs your manual submission back to JobPilot so your dashboard and follow-ups stay accurate.

No background scraping, no automated browsing, no auto-submitting, and no bypassing platform checks.

## Install in Chrome
1. Start JobPilot OS (`start.bat`).
2. Open `chrome://extensions` in Chrome.
3. Enable **Developer mode** (top right).
4. Click **Load unpacked** and select this `extension/` folder.
5. Open the extension popup → **Settings**, verify `http://localhost:8000` (and paste `API_TOKEN` from `.env` if set), and click **Save & Test**.
