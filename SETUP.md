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
