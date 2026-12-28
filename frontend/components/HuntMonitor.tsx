"use client";

import { useState } from "react";
import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Card, Empty, ErrorState, Tabs } from "@/components/ui";
import { post } from "@/lib/api";
import { humanize, timeAgo } from "@/lib/format";
import type { HuntStatus } from "@/lib/types";
import { useApi } from "@/lib/useApi";

type View = "rejected" | "accepted" | "errors";

/** Live view of what the hunter is polling, accepting, and rejecting (with exact reasons). */
export function HuntMonitor() {
  const [view, setView] = useState<View>("rejected");
  const { data, error, reload } = useApi<HuntStatus>("/api/hunt/status", {
    refreshOn: ["hunt_", "pipeline_"],
    pollMs: 4000,
  });
  const catalog = useApi<{ total_boards: number; catalog_size: number; updated_at: string | null }>("/api/hunt/catalog", {
    refreshOn: ["hunt_catalog_"],
  });
  const { busy, run } = useAction();

  const sources = Object.values(data?.sources ?? {});
  const t = data?.totals;

  return (
    <Card
      title="Live hunt monitor"
      hint={
        data?.running
          ? "Hunting now across public job APIs & boards…"
          : data?.finished_at
            ? `Last hunt finished ${timeAgo(data.finished_at)}${catalog.data?.total_boards ? ` · ${catalog.data.total_boards} verified company boards loaded` : ""}`
            : catalog.data?.total_boards
              ? `${catalog.data.total_boards} verified company boards ready — click Hunt jobs now`
              : "Click Load 50+ boards once, then Hunt jobs now to poll all verified public ATS boards"
      }
      actions={
        <div className="row">
          {data?.running && (
            <Badge tone="info">
              <span className="spinner" style={{ width: 10, height: 10, marginRight: 4 }} /> Hunting
            </Badge>
          )}
          <button
            className="btn btn-sm"
            disabled={busy !== null}
            onClick={() => void run("catalog", () => post("/api/hunt/probe-catalog"), `Probing ${catalog.data?.catalog_size ?? 111} company boards (~45s). Results auto-load into every hunt.`)}
          >
            <Icon name="compass" /> {catalog.data?.total_boards ? `Refresh boards (${catalog.data.total_boards})` : `Probe ${catalog.data?.catalog_size ?? 111} boards`}
          </button>
          <button
            className="btn btn-sm btn-primary"
            disabled={busy !== null || data?.running}
            onClick={() => void run("hunt-live", () => post("/api/hunt/run"), "Job hunt started").then(() => void reload())}
          >
            <Icon name="search" /> Hunt jobs now
          </button>
        </div>
      }
    >
      {error && <ErrorState error={error} onRetry={reload} />}

      {data && (
        <div className="stack-sm">
          <div className="row" style={{ flexWrap: "wrap", gap: 8 }}>
            <span className="chip">Fetched: <strong>{t?.fetched_total ?? 0}</strong></span>
            <span className="chip">New saved: <strong>{t?.new_jobs ?? 0}</strong></span>
            <span className="chip">Already known: <strong>{t?.already_known ?? 0}</strong></span>
            <span className="chip">Rejected (role/fit): <strong>{t?.filtered_out ?? 0}</strong></span>
            <span className="chip">Too old: <strong>{t?.too_old ?? 0}</strong></span>
            <span className="chip">Duplicates: <strong>{t?.duplicates_in_batch ?? 0}</strong></span>
            {(t?.errors ?? 0) > 0 && <Badge tone="serious" icon="alert">Errors: {t?.errors}</Badge>}
          </div>

          {sources.length > 0 && (
            <div className="chips">
              {sources.map((s) => (
                <Badge
                  key={`${s.source}:${s.board}`}
                  tone={s.status === "ok" ? "good" : s.status === "error" ? "critical" : s.status === "running" ? "info" : "neutral"}
                  title={s.error || `${s.source} (${s.board})`}
                >
                  {humanize(s.source)} · {s.board}
                  {s.status === "ok" ? ` (${s.fetched})` : s.status === "running" ? "…" : " ✕"}
                </Badge>
              ))}
              {data.skipped_sources.map((src) => (
                <Badge key={`skip:${src}`} tone="neutral" title="Skipped this run (quota cooldown)">
                  {humanize(src)} (cooldown)
                </Badge>
              ))}
            </div>
          )}

          {!data.started_at && !data.running ? (
            <Empty icon="search" title="No hunt run yet">
              Click <strong>Hunt jobs now</strong> to poll all free public boards (Remotive, Arbeitnow, Working Nomads, Jobicy, HN, RSS) and see every accepted &amp; rejected job here.
            </Empty>
          ) : (
            <>
              <Tabs
                tabs={[
                  { id: "rejected", label: "Rejected", count: data.rejected.length },
                  { id: "accepted", label: "Accepted", count: data.accepted.length },
                  { id: "errors", label: "Source errors", count: data.errors.length },
                ]}
                value={view}
                onChange={setView}
              />

              {view === "rejected" && (
                data.rejected.length === 0 ? (
                  <p className="small muted">No rejected jobs recorded in the last hunt.</p>
                ) : (
                  <div className="table-wrap" style={{ maxHeight: 300, overflow: "auto" }}>
                    <table className="table">
                      <thead>
                        <tr><th>Role</th><th>Company</th><th>Source</th><th>Why rejected</th></tr>
                      </thead>
                      <tbody>
                        {data.rejected.map((r, i) => (
                          <tr key={i}>
                            <td className="small strong">{r.title}</td>
                            <td className="small muted">{r.company}</td>
                            <td className="small"><span className="chip">{humanize(r.source)}</span></td>
                            <td className="small">
                              <Badge tone={r.stage === "age_filter" ? "neutral" : "warning"}>{r.reason}</Badge>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )
              )}

              {view === "accepted" && (
                data.accepted.length === 0 ? (
                  <p className="small muted">No jobs passed the initial filters in the last hunt.</p>
                ) : (
                  <div className="table-wrap" style={{ maxHeight: 300, overflow: "auto" }}>
                    <table className="table">
                      <thead>
                        <tr><th>Role</th><th>Company</th><th>Source</th><th>Location</th></tr>
                      </thead>
                      <tbody>
                        {data.accepted.map((a, i) => (
                          <tr key={i}>
                            <td className="small strong">
                              {a.url ? <a href={a.url} target="_blank" rel="noreferrer">{a.title}</a> : a.title}
                            </td>
                            <td className="small muted">{a.company}</td>
                            <td className="small"><span className="chip">{humanize(a.source)}</span></td>
                            <td className="small muted">{a.location || "—"}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )
              )}

              {view === "errors" && (
                data.errors.length === 0 ? (
                  <p className="small muted">No source errors.</p>
                ) : (
                  <div className="table-wrap" style={{ maxHeight: 260, overflow: "auto" }}>
                    <table className="table">
                      <thead>
                        <tr><th>Source</th><th>Board / Query</th><th>Error</th></tr>
                      </thead>
                      <tbody>
                        {data.errors.map((e, i) => (
                          <tr key={i}>
                            <td className="small">{humanize(e.source)}</td>
                            <td className="small mono">{e.board}</td>
                            <td className="small muted">{e.error}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )
              )}
            </>
          )}
        </div>
      )}
    </Card>
  );
}
