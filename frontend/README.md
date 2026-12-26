# JobPilot OS — dashboard

Next.js 16 (App Router) + TypeScript. No UI or chart libraries: one hand-written stylesheet
(`app/globals.css`, light + dark) and a small accessible bar chart (`components/BarChart.tsx`).

## Run

```bash
npm install
cp .env.local.example .env.local     # NEXT_PUBLIC_API_URL=http://localhost:8000
npm run dev                          # http://localhost:3000
```

Or start everything (backend + dashboard) with `start.bat` in the repo root.

Open **Settings** first: set the API URL and the `API_TOKEN` from the backend's `.env`
(leave the token empty if you did not set one). Both are stored in this browser only.

## Pages

| Page | What it does |
|---|---|
| Dashboard | KPIs (approvals waiting, sends vs daily cap, reply rate), jobs by stage, quick actions, live activity feed |
| Approval queue | Approve / edit / reject drafts and follow-ups, review uncertain fit decisions, supply missing contacts; history |
| Jobs | Search and filter every job; add a job you found yourself |
| Job detail | JD, fit decision, pipeline state and QA attempts, emails with QA audit trail, decision log, autofill preview |
| Outbound | Global pause switch, limits, send queue |
| Threads & replies | Conversations, reply classification, kill-switch and next follow-up |
| Market research | Weekly market + platform reports, run on demand, ATS board discovery |
| Reports | Funnel and reply-rate breakdowns (project, length, send hour, tier), QA pass rates |
| Settings | Backend URL / token, connection and health check |

Live updates come from the backend websocket (`/ws/events`); pages refetch on relevant events and
also poll as a fallback. The dashboard never sends email itself — it only records your decisions.
