"use client";

import { Icon } from "@/components/Icon";
import { useAction } from "@/components/Toast";
import { Badge, Card, ErrorState, Loading } from "@/components/ui";
import { post } from "@/lib/api";
import { timeAgo } from "@/lib/format";
import type { SearchCriteria } from "@/lib/types";
import { useApi } from "@/lib/useApi";

function Chips({ items }: { items: string[] }) {
  return (
    <div className="chips">
      {items.map((x) => (
        <span key={x} className="chip">{x}</span>
      ))}
    </div>
  );
}

/** What the hunt looks for. Re-computed every week; "Refresh now" re-computes it immediately. */
export function CriteriaCard() {
  const { data, error, loading, reload } = useApi<SearchCriteria>("/api/criteria", { refreshOn: ["criteria_"] });
  const { busy, run } = useAction();

  const refresh = () =>
    void run("criteria", () => post<SearchCriteria>("/api/criteria/refresh"), (r) =>
      r.changes.length ? `Criteria updated: ${r.changes.join("; ")}` : "Criteria re-checked: no changes",
    ).then(() => reload());

  return (
    <Card
      title="Search criteria"
      hint={data?.updated_at ? `Updated ${timeAgo(data.updated_at)} · refreshes weekly` : "Refreshes weekly"}
      actions={
        <button className="btn btn-sm" disabled={busy !== null} onClick={refresh}>
          {busy === "criteria" ? <span className="spinner" /> : <Icon name="refresh" />} Refresh now
        </button>
      }
    >
      {loading && !data && <Loading rows={5} />}
      {error && <ErrorState error={error} onRetry={reload} />}
      {data && (
        <div className="stack-sm">
          {data.changes.length > 0 && (
            <div className="chips">
              {data.changes.map((c) => (
                <Badge key={c} tone="info" icon="bolt">{c}</Badge>
              ))}
            </div>
          )}
          <dl className="kv small">
            <dt>Experience</dt>
            <dd>
              {data.experience_years} years{" "}
              <span className="muted">
                ({data.career_start_date ? `since ${data.career_start_date.slice(0, 7)}, counts up by itself` : "fixed: set CAREER_START_DATE in .env to auto-update"})
              </span>
            </dd>
            <dt>Jobs asking up to</dt>
            <dd>
              <strong>{data.max_required_years} years</strong>{" "}
              <span className="muted">(your {data.experience_years} + {data.stretch_years})</span>
            </dd>
            <dt>Posted within</dt>
            <dd>the last {data.max_job_age_days} days</dd>
            <dt>Locations</dt>
            <dd>{data.locations}</dd>
            <dt>Roles</dt>
            <dd>
              <div className="stack-sm">
                {Object.entries(data.role_families).map(([family, roles]) => (
                  <div key={family}>
                    <span className="strong">{family}: </span>
                    <span className="muted">{roles.join(", ")}</span>
                  </div>
                ))}
              </div>
            </dd>
            <dt>Tech domains</dt>
            <dd>
              <div className="stack-sm">
                {Object.entries(data.stack_domains).map(([domain, stack]) => (
                  <div key={domain}>
                    <span className="strong">{domain}: </span>
                    <Chips items={stack} />
                  </div>
                ))}
              </div>
            </dd>
            <dt>Skipped</dt>
            <dd>
              <ul className="muted" style={{ margin: 0, paddingLeft: 18 }}>
                {data.excluded.map((x) => (
                  <li key={x}>{x}</li>
                ))}
              </ul>
            </dd>
            <dt>Job sources</dt>
            <dd>
              <Chips items={data.sources} />
            </dd>
          </dl>
        </div>
      )}
    </Card>
  );
}
