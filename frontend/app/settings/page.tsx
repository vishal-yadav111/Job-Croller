"use client";

import { useEffect, useState } from "react";
import { CriteriaCard } from "@/components/CriteriaCard";
import { JobAlertsCard } from "@/components/JobAlertsCard";
import { Icon } from "@/components/Icon";
import { useToast } from "@/components/Toast";
import { Badge, Banner, Card, PageHead } from "@/components/ui";
import { api, ApiError, DEFAULT_API_URL, getApiUrl, getToken, saveConnection } from "@/lib/api";
import { useEvents } from "@/lib/events";
import { providerChain } from "@/lib/format";
import type { Dashboard, Health } from "@/lib/types";

type Check = { health?: Health; auth?: "ok" | "unauthorized" | "error"; error?: string; dash?: Dashboard };

export default function SettingsPage() {
  const [url, setUrl] = useState("");
  const [token, setToken] = useState("");
  const [show, setShow] = useState(false);
  const [check, setCheck] = useState<Check | null>(null);
  const [testing, setTesting] = useState(false);
  const toast = useToast();
  const { state } = useEvents();

  useEffect(() => {
    setUrl(getApiUrl());
    setToken(getToken());
  }, []);

  const test = async () => {
    setTesting(true);
    const result: Check = {};
    try {
      result.health = await api<Health>("/health");
      try {
        result.dash = await api<Dashboard>("/api/dashboard");
        result.auth = "ok";
      } catch (e) {
        result.auth = e instanceof ApiError && e.status === 401 ? "unauthorized" : "error";
        if (result.auth === "error") result.error = (e as Error).message;
      }
    } catch (e) {
      result.error = (e as Error).message;
    }
    setCheck(result);
    setTesting(false);
  };

  const save = async () => {
    saveConnection(url, token);
    toast("good", "Connection saved");
    await test();
  };

  return (
    <>
      <PageHead title="Settings" sub="Connect this dashboard to your JobPilot backend." />
      <div className="grid-2">
        <Card title="Backend connection">
          <div className="stack-sm">
            <label className="field">
              <span>API URL</span>
              <input className="input mono" value={url} onChange={(e) => setUrl(e.target.value)} placeholder={DEFAULT_API_URL} />
            </label>
            <label className="field">
              <span>API token <span className="faint">(the API_TOKEN value from .env; leave empty if unset)</span></span>
              <div className="row" style={{ flexWrap: "nowrap" }}>
                <input className="input mono" type={show ? "text" : "password"} value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" />
                <button className="btn btn-sm btn-ghost" onClick={() => setShow(!show)}>{show ? "Hide" : "Show"}</button>
              </div>
            </label>
            <div className="row">
              <button className="btn btn-primary" onClick={() => void save()}><Icon name="check" /> Save & test</button>
              <button className="btn" disabled={testing} onClick={() => void test()}>{testing ? <span className="spinner" /> : <Icon name="refresh" />} Test</button>
            </div>
            <p className="tiny faint">Stored in this browser only (localStorage). The backend and this dashboard are bound to localhost.</p>
          </div>
        </Card>

        <Card title="Status">
          {!check ? (
            <p className="small muted">Press Test to check the connection.</p>
          ) : check.error && !check.health ? (
            <Banner tone="critical" title="Backend unreachable">{check.error}</Banner>
          ) : (
            <dl className="kv small">
              <dt>API</dt><dd><Badge tone={check.health?.status === "ok" ? "good" : "warning"} icon={check.health?.status === "ok" ? "check" : "alert"}>{check.health?.status}</Badge></dd>
              <dt>Database</dt><dd>{check.health?.database ? <Badge tone="good" icon="check">Connected</Badge> : <Badge tone="critical" icon="x">Down</Badge>}</dd>
              <dt>Redis</dt><dd>{check.health?.redis ? <Badge tone="good" icon="check">Connected</Badge> : <Badge tone="critical" icon="x">Down</Badge>}</dd>
              <dt>Token</dt>
              <dd>
                {check.auth === "ok" ? <Badge tone="good" icon="check">Accepted</Badge> : check.auth === "unauthorized" ? <Badge tone="critical" icon="key">Rejected: check API_TOKEN</Badge> : <Badge tone="warning" icon="alert">{check.error}</Badge>}
              </dd>
              <dt>Live updates</dt><dd>{state === "live" ? <Badge tone="good" icon="check">Connected</Badge> : <Badge icon="clock">{state}</Badge>}</dd>
              {check.dash && (
                <>
                  <dt>Mode</dt><dd>{check.dash.dry_run ? <Badge tone="info" icon="shield">Dry run</Badge> : <Badge tone="warning" icon="send">Live sending</Badge>}</dd>
                  <dt>Decision layer</dt><dd>{check.dash.decision_backend}</dd>
                  <dt>LLM chain</dt><dd>{providerChain(check.dash.llm_providers)}</dd>
                  <dt>Reply detection</dt><dd>{check.dash.reply_detection}</dd>
                </>
              )}
            </dl>
          )}
        </Card>

        <div className="span-2">
          <CriteriaCard />
          <JobAlertsCard />
        </div>

        <div className="span-2">
          <Card title="Where things are configured">
            <div className="table-wrap">
              <table className="table">
                <tbody>
                  <tr><td className="strong">Your profile & projects</td><td className="small muted">data/candidate_profile.json (identity block, evidence bank, banned phrases)</td></tr>
                  <tr><td className="strong">Keys, limits, send window</td><td className="small muted">.env (GOOGLE_API_KEY, DAILY_SEND_CAP, SEND_WINDOW_*, DRY_RUN_MODE; search criteria: CAREER_START_DATE, EXPERIENCE_STRETCH_YEARS, MAX_JOB_AGE_DAYS). Restart the backend after changes.</td></tr>
                  <tr><td className="strong">Job sources</td><td className="small muted">.env GREENHOUSE_BOARDS / LEVER_BOARDS / ASHBY_BOARDS / WORKABLE_BOARDS / RSS_FEEDS, REMOTIVE_CATEGORIES, HN_WHOS_HIRING, ADZUNA_APP_ID / ADZUNA_APP_KEY, SERPAPI_API_KEY. Use Research → Board discovery to find company boards.</td></tr>
                  <tr><td className="strong">Gmail</td><td className="small muted">secrets/credentials.json + token.json (OAuth). See README.</td></tr>
                </tbody>
              </table>
            </div>
          </Card>
        </div>
      </div>
    </>
  );
}
