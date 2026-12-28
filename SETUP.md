# JobPilot OS — setup (Windows, no Docker)

You need **Python** (already installed), **Node.js** (already installed) and a few free accounts or keys.
Everything goes into one file: `.env` in this folder.

## 1. Create `.env`

```powershell
copy /Y .env.example .env
notepad .env
```

## 2. Postgres database: Neon (free)

1. Sign up at https://neon.tech and create a project. Pick the region closest to you (Singapore for India).
2. Open **Connect**, turn **Connection pooling off**, and copy the connection string.
3. Paste it into `.env` as-is:
   ```ini
   DATABASE_URL=postgresql://USER:PASSWORD@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
   ```
   pgvector is included; the tables are created automatically on first start.

## 3. Redis: Redis Cloud (free, 30 MB)

1. Sign up at https://redis.io/try-free and create the free database (pick AWS, Mumbai `ap-south-1`).
2. On the database page copy the **public endpoint** (`host:port`) and the **default user password**.
3. In `.env`:
   ```ini
   REDIS_URL=redis://default:PASSWORD@redis-12345.cXXX.ap-south-1-1.ec2.redns.redis-cloud.com:12345
   ```
   Prefer local? Install **Memurai Developer** (Redis for Windows) and use `REDIS_URL=redis://localhost:6379/0`.

## 4. Gemini key (free)

Create a key at https://aistudio.google.com/apikey and set `GOOGLE_API_KEY=...`.
It powers job scoring, email drafting, QA and research, plus the embeddings for evidence search (the
vector DB is pgvector inside your Neon database, so there is nothing extra to set up). Free-tier prompts
may be used by Google to improve its products.

### 4a. Groq fallback (free, recommended)

When Gemini hits its free quota or has an outage, the same request goes to Groq automatically.
Create a key at https://console.groq.com/keys and set:
```ini
GROQ_API_KEY=gsk_...
GROQ_MODEL=openai/gpt-oss-120b
```

### 4b. Local model fallback (optional, runs on your PC)

The last resort if both clouds fail. With 16 GB RAM an ~8B model fits (about 5–6 GB in memory); without a
GPU expect 1–5 minutes per answer, so it keeps the pipeline alive rather than fast.
```powershell
winget install Ollama.Ollama
ollama pull qwen3:8b
```
Then in `.env`: `OLLAMA_MODEL=qwen3:8b`. Ollama runs in the tray after install; the doctor checks it.
Smaller and faster: `qwen3:4b`. Leave `OLLAMA_MODEL` empty to skip this step.

The dashboard's **System** card shows the active chain, e.g. `Gemini → Groq → Local (Ollama)`, and every
decision log records which provider answered.

## 5. Optional but recommended

```ini
API_TOKEN=          # any long random string: py -c "import secrets; print(secrets.token_urlsafe(32))"
GREENHOUSE_BOARDS=gitlab
ASHBY_BOARDS=linear
```
Keep `DRY_RUN_MODE=true`: approved emails become Gmail drafts and nothing is sent.

## 6. Your profile

Fill the `identity` block (name, email, LinkedIn, GitHub, resume link) in `data\candidate_profile.json`.

## 7. Start

Double-click **`start.bat`**. The first run installs the Python and dashboard packages (a few minutes), checks
everything above, then opens five windows (API, Worker, Outbound worker, Scheduler, Dashboard) and your
browser at http://localhost:3000. If a check fails it tells you exactly which `.env` line to fix.

Stop with **`stop.bat`**. To re-check your `.env` any time: `backend\.venv\Scripts\python backend\doctor.py`.

## 8. Gmail (optional: drafts in Gmail + reply tracking)

1. https://console.cloud.google.com: create a project, enable the **Gmail API**.
2. **OAuth consent screen**: External, Testing, add yourself as a test user.
3. **Credentials** → Create OAuth client → **Desktop app** → download JSON → save as `secrets\credentials.json`.
4. Run `backend\.venv\Scripts\python scripts\gmail_authorize.py` and approve in the browser.
5. Set `GMAIL_SENDER_EMAIL=you@gmail.com` in `.env`, then `stop.bat` and `start.bat`.


## 9. Why nothing was sent yet: the Queue page tells you

Approving a job on the **Queue** sends nothing by itself. An email goes out only when all of these hold:

1. JobPilot knows the company's website (e.g. `acme.com`). It reads it from the job post or the page you
   saved, or tries `name.com` / `.ai` / `.in` ... and keeps one only if that site names the company.
   Guessed sites are marked **"found automatically: check it"** on the job page; fix them there.
2. A person with a work email was found at that site (step below), or you typed one in.
3. You approved the **email itself** (a "Send email" card). "Pursue this job?" cards are fit reviews only.
4. Gmail is connected (section 8) and `DRY_RUN_MODE=false`. With dry run on, approved emails become
   Gmail drafts you send yourself. Keep it on until you have read a few drafts.

The banner at the top of **Queue** (and **People found**) lists whichever of these is missing, with the fix.
A job card that says "No contact found" lists the people already found at that company: **Use** fills the
form, and nothing is sent until you approve the email it drafts.

### Finding people and emails at a company

- **Job page → Find people now** (or **Find people** in the extension) looks up that one company now.
- Free sources, tried together: emails printed in the job post; the LinkedIn "Meet the hiring team"
  names you saved with the extension (their email is looked up by name + company site); then Hunter and
  GetProspect people search.
- **GetProspect** (free plan): sign up at https://getprospect.com, copy the API key from the
  account's API settings, and add `GETPROSPECT_API_KEY=...` to `.env`. People search is free; each
  verified email it reveals uses 1 credit (`GETPROSPECT_MAX_EMAILS=3` per company), and not-found costs
  nothing. JobPilot uses GetProspect's official API, not its website.
- **Hunter**: `HUNTER_API_KEY` (small free monthly allowance). Emails Hunter marks as
  invalid are dropped because they would bounce, and the job says so.
- Everything found is saved: **People found** in the sidebar lists each person, role, email,
  verification and company. **Captured pages** keeps every job page you opened with the extension
  (raw page title, cleaned title, company, site, hiring team, full description), even ones you didn't save.


## 10. Your profile, resume and a tailored resume for each job

1. Sidebar → **Profile & resume** → choose your resume (PDF, .docx or .txt) → **Read resume**. The AI fills
   in your experience, education, projects and skills. Tick "use this PDF for application forms" to make
   it the file the extension attaches.
2. Check every section, fix anything wrong, then **Save profile**. Nothing changes until you save, and the
   old profile is backed up in `data/profile_backups/`. Everything saved there is treated as true: emails
   and resumes may only claim what's on that page.
3. Open any job → **Resume** tab:
   - **Keyword match**: the skills and tools the job asks for, which your resume shows, which are in your
     profile but not on the resume, and which you don't have (shown to you, never added).
   - **Tailor with AI**: re-orders and re-words your own lines for this job. A fact check drops any line
     with a number, tool or cliché that isn't in your profile (the card lists what it dropped).
     **Re-order only** does the same without AI.
   - **Download PDF**, and the preview on the right.
4. When the extension fills that job's application form, it attaches the tailored PDF (or your base
   resume) to the form's resume field. You still review and click Submit.

The extension shows the same **Resume match** on any job page you open, and has **Tailor resume** /
**Download PDF** buttons after you save a job. Its Settings tab shows what's missing from your profile.

People who can refer you: besides managers and recruiters, engineers on the team are now kept when Hunter
or GetProspect find them (ranked below managers and recruiters), so referral requests have someone to go to.


## Apply to jobs with the browser extension (you click Submit)

JobPilot decides which jobs you have a real chance at (your criteria + the AI fit check), opens each
application in your own browser, and fills it while you watch: your details, your resume, and answers
to the company's questions written from your verified projects. Salary, visa, notice-period, diversity
and consent questions are left for you. **You** review and click Submit; JobPilot records it.

1. Put your resume at `data/resume.pdf`.
2. Chrome/Edge → `chrome://extensions` → Developer mode → **Load unpacked** → the `extension` folder.
3. Extension Settings → API URL `http://localhost:8000` (+ `API_TOKEN` if set) → Save.
4. Dashboard → **Apply** → **Open & fill**.

Autofill works only on company application pages (Greenhouse, Lever, Ashby, Workable).
Reading a job works on LinkedIn, Naukri, Indeed, Glassdoor, Wellfound, Instahyre, foundit, Cutshort,
Hirist, iimjobs, Internshala and any career page: only the tab you're on, only when you click.
Titles like "Hiring Full Time Remote Python Developers - Parsewave.ai" are cleaned to
"Python Developer" before the fit check; the original stays on the job for reference.
After updating JobPilot, reload the extension at `chrome://extensions` (version 1.3.0). Company boards are
configured in `.env` (`GREENHOUSE_BOARDS`, `LEVER_BOARDS`, `ASHBY_BOARDS`, `WORKABLE_BOARDS`).
Details: `extension/README.md`.


## Where JobPilot looks for jobs

These sources need no key. Each is an official API or a public feed the site publishes for this purpose:

| # | Website | What it adds | Setting |
|---|---|---|---|
| 1 | Greenhouse | company boards (MongoDB, Zscaler, Groww …) | `GREENHOUSE_BOARDS` |
| 2 | Lever | company boards (CRED, Meesho, Zeta …) | `LEVER_BOARDS` |
| 3 | Ashby | company boards (Atlan, Sarvam …) | `ASHBY_BOARDS` |
| 4 | Workable | apna, Leena AI | `WORKABLE_BOARDS` |
| 5 | SmartRecruiters | Swiggy, Freshworks, Bosch, NielsenIQ, Experian, Western Digital, Unacademy (India jobs only) | `SMARTRECRUITERS_BOARDS`, `SMARTRECRUITERS_COUNTRY` |
| 6 | Hasjob | Indian tech startups | `HASJOB_ENABLED` |
| 7 | Python.org Jobs | Python roles worldwide | `PYTHON_JOBS_ENABLED` |
| 8 | Hacker News | monthly "Who is hiring?" thread + job posts from YC startups | `HN_WHOS_HIRING`, `HN_JOBS_ENABLED` |
| 9 | We Work Remotely | remote full-stack and back-end jobs | `RSS_FEEDS` |
| 10 | Himalayas | remote jobs | `HIMALAYAS_ENABLED`, `RSS_FEEDS` |
| 11 | Jobicy | remote dev, Python and AI jobs | `JOBICY_TAGS`, `RSS_FEEDS` |
| 12 | Remotive | remote software jobs | `REMOTIVE_CATEGORIES` |
| 13 | RemoteOK | remote jobs | `REMOTEOK_ENABLED` |
| 14 | Arbeitnow | remote and global tech jobs | `ARBEITNOW_ENABLED` |
| 15 | Working Nomads | remote dev jobs | `WORKING_NOMADS_ENABLED` |
| 16 | Jobspresso | remote jobs | `RSS_FEEDS` |
| 17 | NoDesk | remote jobs | `RSS_FEEDS` |
| 18 | Real Work From Anywhere | remote jobs open worldwide (incl. India) | `RSS_FEEDS` |

With a free key, these are added (see the table below): 19 Google Jobs (SerpAPI), 20 JSearch, 21 Jooble and 22 Adzuna.
Job-alert emails cover LinkedIn, Naukri, Wellfound, Indeed, Instahyre, Foundit, Glassdoor, Cutshort, Hirist and iimjobs.
The AI scout finds jobs anywhere on the web.

To add a company, put its board name in the matching `*_BOARDS` list (for example `SMARTRECRUITERS_BOARDS=...,Visa`). Then restart.
The Muse's public API was retired (it answers 404), so `THE_MUSE_ENABLED` is off by default.

## More job sources (LinkedIn / Naukri listings without scraping)

| Source | What it covers | Key in `.env` | Where to get it (free) |
|---|---|---|---|
| Google Jobs (SerpAPI) | LinkedIn, Naukri, Indeed, Glassdoor, career pages | `SERPAPI_API_KEY` (64 hex chars) | serpapi.com/manage-api-key |
| JSearch (RapidAPI) | Google-for-Jobs data with direct apply links | `JSEARCH_API_KEY` | rapidapi.com → search "JSearch" → subscribe to the Basic (free) plan → copy `X-RapidAPI-Key` |
| Jooble | Thousands of boards, strong in India | `JOOBLE_API_KEY` (a UUID) | jooble.org/api/about → request a key (sent by email) |
| Adzuna | Indian job boards | `ADZUNA_APP_ID`, `ADZUNA_APP_KEY` | developer.adzuna.com |
| Job-alert emails | Your own LinkedIn / Naukri / Wellfound / Indeed alerts | none (needs Gmail connected) | turn on job alerts in each site |

Restart (`stop.bat`, `start.bat`) after adding keys. Quota-limited sources are throttled automatically
(`*_INTERVAL_HOURS`). When a listing offers a company application page, JobPilot keeps that link so the
extension can fill it.

## LinkedIn outreach (you send)

Dashboard → **Apply** → **LinkedIn** on a job. JobPilot suggests who to contact (engineering manager, an
engineer on the team, a recruiter) with a LinkedIn people-search link, and drafts a connection note
(≤ `LINKEDIN_NOTE_MAX_CHARS`, 200 for free accounts), a message for after they accept, and a follow-up.
You open LinkedIn, pick the person, paste and send, then mark it in **LinkedIn outreach**; JobPilot reminds
you when a follow-up is due. The extension popup shows the same to-do list with Copy buttons, your profile
details, and an "Answer a question" box for forms you fill yourself (Easy Apply, Naukri). JobPilot never
logs in to, reads or automates LinkedIn.

## LinkedIn assist: 5 a day, you press Send

The extension's **LinkedIn** tab lists today's LinkedIn messages (drafted on the dashboard's LinkedIn
outreach page) and counts them against a daily limit: `LINKEDIN_DAILY_LIMIT=5` in `.env`.

1. Open the person's profile in Chrome (the tab's **Find person** / **Open profile** button helps).
2. Click **Message**, or **Connect → Add a note** for a connection note.
3. Click **Fill** in the extension. It types the draft (with their first name) into that box.
4. Read it, press **Send** on LinkedIn yourself, then click **I sent it** so JobPilot logs it and reminds
   you about the follow-up.

After 5 sends in a day, Fill is refused until midnight. JobPilot never opens LinkedIn pages, clicks Connect
or Send, or runs in the background. LinkedIn restricts accounts that use bots, whatever the volume.

## AI scout: Claude, ChatGPT and Gemini search for you (daily, automatic)

JobPilot includes an MCP connector, `backend/app/mcp_server.py`, that lets AI assistants read your
criteria, profile summary and jobs. Through it they can check fit, add jobs, draft LinkedIn notes, and save a report.
It has **no** tools for sending, submitting or approving anything, and it never shares your contact details.

**Automatic run.** Every day at `AI_SCOUT_HOUR` (default 08:05), and whenever you click **Run now** on the
**AI scout** page, JobPilot starts each assistant in `AI_SCOUT_AGENTS` that is installed. Each one runs
headless with the connector attached and a fixed brief: web-search postings from the last week, check
fit, add up to `AI_SCOUT_MAX_NEW_JOBS`, and write a report. New jobs appear under **Apply** with source
`ai_scout`.

| Assistant | Install, then sign in once | Runs on |
|---|---|---|
| Claude Code | already bundled with the Claude Code extension (or `npm i -g @anthropic-ai/claude-code`, then run `claude`) | your Claude plan or API key |
| ChatGPT → Codex CLI | `npm i -g @openai/codex`, then run `codex` and sign in with ChatGPT | your ChatGPT plan |
| Gemini CLI | `npm i -g @google/gemini-cli`, then run `gemini` and sign in with Google | your Google account (free tier available) |

The ChatGPT and Gemini web or phone apps can't reach a connector running on your PC, so JobPilot uses
their CLIs instead. If a CLI isn't on PATH, set its path in `CLAUDE_CLI_PATH`, `CODEX_CLI_PATH` or `GEMINI_CLI_PATH`.

Guard rails:
- Claude runs with `--strict-mcp-config` and permission mode `dontAsk`. It may use only JobPilot and web search; shell and file edits are denied.
- Fetching LinkedIn, Naukri, Indeed, Glassdoor or Wellfound pages is blocked.
- Gemini gets settings that exclude shell and file-writing tools. Codex runs in a read-only sandbox.
- `add_job` checks every job again: the rules, posting age, and that the link is live.
- `AI_SCOUT_MAX_BUDGET_USD` caps Claude's spend per run. One test run cost about $1.70 in API terms. On a subscription, runs count toward your usage limits.

**Use it yourself.** The **AI scout** page shows a ready-made config for Claude Code, Claude Desktop,
Codex and Gemini CLI. For example, `claude mcp add jobpilot ...` lets you ask "which of my jobs fit
best?" or "draft a LinkedIn note for job 574" from any Claude Code chat.

Settings: `AI_SCOUT_ENABLED`, `AI_SCOUT_AGENTS`, `AI_SCOUT_HOUR`, `AI_SCOUT_TIMEOUT_MINUTES`,
`AI_SCOUT_MAX_NEW_JOBS`, `AI_SCOUT_MAX_BUDGET_USD`. Logs are in `data/ai_scout/scout.log`.
