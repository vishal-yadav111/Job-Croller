"use client";

import { useMemo, useState } from "react";
import { BarChart } from "@/components/BarChart";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Banner, Card, CopyButton, Empty, ErrorState, Loading, PageHead, Tabs } from "@/components/ui";
import { post } from "@/lib/api";
import { fmtDate, humanize } from "@/lib/format";
import type { BoardDiscoveryResult, Recommendation, ResearchReport, TrendItem } from "@/lib/types";
import { useApi } from "@/lib/useApi";

type Tab = "market" | "platform" | "boards";

function Recs({ items }: { items: Recommendation[] }) {
  if (!items.length) return <span className="small faint">No recommendations this period.</span>;
  const order = { high: 0, medium: 1, low: 2 } as Record<string, number>;
  return (
    <div className="stack-sm">
      {[...items].sort((a, b) => (order[a.priority] ?? 3) - (order[b.priority] ?? 3)).map((r, i) => (
        <div key={i} className="card card-pad" style={{ boxShadow: "none" }}>
          <div className="row">
            <Badge tone={r.priority === "high" ? "serious" : r.priority === "medium" ? "warning" : "neutral"} icon={r.priority === "high" ? "flag" : undefined}>
              {humanize(r.priority)} priority
            </Badge>
            <span className="chip">{humanize(r.area)}</span>
          </div>
          <div className="strong" style={{ marginTop: 6 }}>{r.action}</div>
          <div className="small muted" style={{ marginTop: 2 }}>{r.rationale}</div>
        </div>
      ))}
    </div>
  );
}

function Trends({ items }: { items: TrendItem[] | undefined }) {
  if (!items?.length) return <span className="small faint">None reported.</span>;
  return (
    <div className="table-wrap">
      <table className="table">
        <thead><tr><th>Skill / stack</th><th>Evidence</th><th>You</th></tr></thead>
        <tbody>
          {items.map((t) => {
            const have = /^have/i.test(t.relevance_to_candidate);
            const missing = /^missing/i.test(t.relevance_to_candidate);
            return (
              <tr key={t.name}>
                <td className="title-cell">{t.name}</td>
                <td className="small muted">{t.evidence}</td>
                <td className="small" style={{ minWidth: 180 }}>
                  <Badge tone={have ? "good" : missing ? "serious" : "warning"} icon={have ? "check" : missing ? "x" : "alert"}>
                    {have ? "Have" : missing ? "Missing" : "Partial"}
                  </Badge>
                  <div className="tiny faint" style={{ marginTop: 2 }}>{t.relevance_to_candidate.replace(/^(have|partial|missing)[\s:,-]*/i, "")}</div>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Market({ r }: { r: ResearchReport }) {
  const f = r.findings;
  const pp = f.platform_postings;
  return (
    <div className="stack">
      <Card title="Summary" hint={`${fmtDate(r.period_start, false)} – ${fmtDate(r.period_end, false)} · ${r.model_version}`}>
        <p className="prose">{r.summary}</p>
      </Card>
      <div className="grid-2">
        <Card title="Trending stacks"><Trends items={f.trending_stacks} /></Card>
        <Card title="AI & agent skills in demand"><Trends items={f.ai_agent_skills} /></Card>
      </div>
      {pp && (
        <div className="grid-2">
          <Card title="Most requested in roles that fit you" hint={`From ${pp.postings_seen} real postings the hunter saw`}>
            <BarChart valueLabel="Postings" data={pp.top_stack_in_fit_roles.map(([k, v]) => ({ label: k, value: v }))} empty="No fit-scored postings yet." />
          </Card>
          <Card title="Most requested overall">
            <BarChart valueLabel="Postings" data={pp.top_stack_all.slice(0, 12).map(([k, v]) => ({ label: k, value: v }))} />
          </Card>
        </div>
      )}
      <div className="grid-2">
        <Card title="Salary bands" hint="As published by the sources; not averaged">
          {!f.salary_bands?.length ? (
            <span className="small faint">{r.sources.length === 0 ? "Web search is off (RESEARCH_WEB_SEARCH=false), so no external salary data." : "None found."}</span>
          ) : (
            <div className="table-wrap">
              <table className="table">
                <thead><tr><th>Market</th><th>Role</th><th>YOE</th><th>Range</th></tr></thead>
                <tbody>
                  {f.salary_bands.map((s, i) => (
                    <tr key={i}>
                      <td className="small">{s.market}</td>
                      <td className="small">{s.role}</td>
                      <td className="small">{s.yoe_band}</td>
                      <td className="small"><span className="strong">{s.range_text}</span><div className="tiny faint">{s.source_note}</div></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </Card>
        <Card title="Skill gaps to close">
          {f.skill_gaps?.length ? <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>{f.skill_gaps.map((g) => <li key={g}>{g}</li>)}</ul> : <span className="small faint">None identified.</span>}
        </Card>
      </div>
      <Card title="Recommendations"><Recs items={r.recommendations} /></Card>
      {r.sources.length > 0 && (
        <Card title={`Sources (${r.sources.length})`}>
          <ul className="small" style={{ margin: 0, paddingLeft: 18 }}>
            {r.sources.map((s) => <li key={s.uri}><a href={s.uri} target="_blank" rel="noreferrer">{s.title || s.uri}</a></li>)}
          </ul>
        </Card>
      )}
    </div>
  );
}

function Platform({ r }: { r: ResearchReport }) {
  const f = r.findings;
  return (
    <div className="stack">
      <Card title="Platform audit" hint={`${fmtDate(r.period_start, false)} – ${fmtDate(r.period_end, false)}`}>
        <p className="prose">{r.summary}</p>
        {f.data_sufficiency && <div style={{ marginTop: 12 }}><Banner tone="info" title="How much to trust this">{f.data_sufficiency}</Banner></div>}
      </Card>
      {f.findings && f.findings.length > 0 && (
        <Card title="Findings"><ul className="small" style={{ margin: 0, paddingLeft: 18, display: "grid", gap: 4 }}>{f.findings.map((x, i) => <li key={i}>{x}</li>)}</ul></Card>
      )}
      <Card title="What to change"><Recs items={r.recommendations} /></Card>
      <p className="small faint">Live numbers behind this audit are on the Reports page.</p>
    </div>
  );
}

function BoardDiscovery() {
  const [text, setText] = useState("");
  const [result, setResult] = useState<BoardDiscoveryResult | null>(null);
  const { busy, run } = useAction();
  const companies = text
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean)
    .map((l) => {
      const [name, domain] = l.split(",").map((s) => s.trim());
      return domain ? { name, domain } : { name };
    })
    .slice(0, 20);
  const byAts = useMemo(() => {
    const out: Record<string, string[]> = {};
    result?.discovery.boards.forEach((b) => (out[b.ats] ??= []).push(b.config_entry));
    return out;
  }, [result]);

  return (
    <div className="stack">
      <Card title="Find a company's public job board" hint="The Hunter agent guesses ATS slugs, then each one is checked against the real board API">
        <div className="stack-sm">
          <label className="field">
            <span>One company per line: <span className="mono">Name, domain</span> (max 20)</span>
            <textarea className="textarea" placeholder={"Razorpay, razorpay.com\nPostman, postman.com\nZepto"} value={text} onChange={(e) => setText(e.target.value)} />
          </label>
          <div>
            <button className="btn btn-primary" disabled={!companies.length || busy !== null} onClick={async () => setResult((await run("discover", () => post<BoardDiscoveryResult>("/api/hunter/discover-boards", { companies }))) ?? null)}>
              {busy ? <span className="spinner" /> : <Icon name="search" />} Discover boards ({companies.length})
            </button>
          </div>
        </div>
      </Card>
      {result && (
        <>
          <Card title={`Found ${result.discovery.boards.length} board(s)`} pad={false}>
            {result.discovery.boards.length === 0 ? (
              <Empty icon="search" title="No public boards found" />
            ) : (
              <div className="table-wrap">
                <table className="table">
                  <thead><tr><th>Company</th><th>ATS</th><th>Board</th><th className="num">Open jobs</th><th>.env entry</th></tr></thead>
                  <tbody>
                    {result.discovery.boards.map((b) => (
                      <tr key={`${b.ats}:${b.board_token}`}>
                        <td className="title-cell">{b.company}</td>
                        <td>{humanize(b.ats)}</td>
                        <td className="mono small">{b.board_token}</td>
                        <td className="num">{b.open_jobs}</td>
                        <td className="row"><code className="small">{b.config_entry}</code><CopyButton text={b.config_entry} label="" /></td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </Card>
          {Object.keys(byAts).length > 0 && (
            <Card title="Add to .env" hint="Append to the existing values, then restart the worker">
              <div className="pre">{Object.entries(byAts).map(([ats, entries]) => `${ats.toUpperCase()}_BOARDS=${entries.join(",")}`).join("\n")}</div>
            </Card>
          )}
          {result.discovery.not_found.length > 0 && <Banner tone="info" title="No public board found">{result.discovery.not_found.join(", ")}. They may use Workday or a custom site; add their jobs manually.</Banner>}
        </>
      )}
    </div>
  );
}

export default function ResearchPage() {
  const [tab, setTab] = useState<Tab>("market");
  const { data, error, loading, reload } = useApi<ResearchReport[]>("/api/research/reports?limit=20", { refreshOn: ["research_"] });
  const { busy, run } = useAction();
  const market = data?.filter((r) => r.type === "market_intelligence") ?? [];
  const platform = data?.filter((r) => r.type === "platform_optimization") ?? [];
  const [pick, setPick] = useState<number | null>(null);
  const list = tab === "market" ? market : platform;
  const current = list.find((r) => r.id === pick) ?? list[0];

  return (
    <>
      <PageHead
        title="Market research"
        sub="Weekly: what employers want, salary bands, and how your outreach is performing."
        actions={
          <button className="btn btn-primary" disabled={busy !== null} onClick={() => void run("run", () => post("/api/research/run"), "Research started. The report appears here in a few minutes.")}>
            {busy ? <span className="spinner" /> : <Icon name="sparkle" />} Run now
          </button>
        }
      />
      <Tabs
        tabs={[
          { id: "market", label: "Market intelligence", count: market.length },
          { id: "platform", label: "Platform audit", count: platform.length },
          { id: "boards", label: "Board discovery" },
        ]}
        value={tab}
        onChange={(t) => { setTab(t); setPick(null); }}
      />
      {tab === "boards" ? (
        <BoardDiscovery />
      ) : (
        <>
          {error && <ErrorState error={error} onRetry={reload} />}
          {loading && !data && <Loading rows={5} height={30} />}
          {data && !current && (
            <div className="card">
              <Empty icon="compass" title="No reports yet">The first report runs on the weekly schedule, or press Run now.</Empty>
            </div>
          )}
          {current && (
            <>
              {list.length > 1 && (
                <div className="toolbar">
                  <select className="select" value={current.id} onChange={(e) => setPick(Number(e.target.value))} aria-label="Report">
                    {list.map((r) => <option key={r.id} value={r.id}>{fmtDate(r.period_start, false)} – {fmtDate(r.period_end, false)} ({r.triggered_by})</option>)}
                  </select>
                </div>
              )}
              {tab === "market" ? <Market r={current} /> : <Platform r={current} />}
            </>
          )}
        </>
      )}
    </>
  );
}
