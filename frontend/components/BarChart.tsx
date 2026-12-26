"use client";

// Single-series horizontal bar chart (palette slot 1). Thin bars anchored at the baseline with a 4px rounded
// data end, a per-bar hover tooltip with a hit target wider than the mark, and a table view toggle.

import { useState, type ReactNode } from "react";

export interface BarDatum {
  label: string;
  value: number;
  /** Sample size, shown next to the value and in the tooltip. */
  n?: number;
  /** Rendered de-emphasised (e.g. too few samples), with `dimNote` in the tooltip. */
  dim?: boolean;
  extra?: { label: string; value: string }[];
}

interface Props {
  data: BarDatum[];
  format?: (v: number) => string;
  /** Fixed scale maximum (e.g. 1 for rates); defaults to the data maximum. */
  max?: number;
  valueLabel?: string;
  dimNote?: string;
  empty?: ReactNode;
  caption?: string;
}

export function BarChart({ data, format = (v) => String(v), max, valueLabel = "Value", dimNote, empty, caption }: Props) {
  const [view, setView] = useState<"chart" | "table">("chart");
  const [tip, setTip] = useState<{ x: number; y: number; d: BarDatum } | null>(null);

  if (!data.length) return <div className="small faint" style={{ padding: "12px 0" }}>{empty ?? "No data yet."}</div>;

  const top = max ?? Math.max(...data.map((d) => d.value), 0);
  const scale = top > 0 ? top : 1;
  const ticks = [0, scale / 2, scale];

  return (
    <figure className="chart" style={{ margin: 0 }}>
      <div className="row-between" style={{ marginBottom: 8 }}>
        {caption ? <figcaption className="small muted">{caption}</figcaption> : <span />}
        <div className="seg" role="group" aria-label="View">
          <button className={view === "chart" ? "on" : ""} onClick={() => setView("chart")}>Chart</button>
          <button className={view === "table" ? "on" : ""} onClick={() => setView("table")}>Table</button>
        </div>
      </div>

      {view === "table" ? (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th>Item</th>
                <th className="num">{valueLabel}</th>
                {data.some((d) => d.n !== undefined) && <th className="num">n</th>}
                {data[0]?.extra?.map((e) => <th key={e.label} className="num">{e.label}</th>)}
              </tr>
            </thead>
            <tbody>
              {data.map((d) => (
                <tr key={d.label}>
                  <td>{d.label}{d.dim && dimNote ? <span className="faint tiny"> · {dimNote}</span> : null}</td>
                  <td className="num">{format(d.value)}</td>
                  {data.some((x) => x.n !== undefined) && <td className="num">{d.n ?? "—"}</td>}
                  {d.extra?.map((e) => <td key={e.label} className="num">{e.value}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div onMouseLeave={() => setTip(null)}>
          {data.map((d) => (
            <div
              key={d.label}
              className="hbar"
              onMouseMove={(e) => setTip({ x: e.clientX, y: e.clientY, d })}
              tabIndex={0}
              onFocus={(e) => {
                const r = e.currentTarget.getBoundingClientRect();
                setTip({ x: r.left + r.width / 2, y: r.top, d });
              }}
              onBlur={() => setTip(null)}
              aria-label={`${d.label}: ${format(d.value)}${d.n !== undefined ? `, n=${d.n}` : ""}`}
            >
              <span className="lbl" title={d.label}>{d.label}</span>
              <span className="track">
                <span className={`bar ${d.dim ? "dim" : ""}`} style={{ width: `${Math.max(0, (d.value / scale) * 100)}%` }} />
              </span>
              <span className="val">
                {format(d.value)}
                {d.n !== undefined && <span className="n">n={d.n}</span>}
              </span>
            </div>
          ))}
          <div className="chart-axis" aria-hidden="true">
            <span />
            <span className="ticks">
              {ticks.map((t, i) => <span key={i}>{format(t)}</span>)}
            </span>
            <span />
          </div>
        </div>
      )}

      {tip && view === "chart" && (
        <div className="tooltip" style={{ left: Math.min(tip.x + 14, window.innerWidth - 220), top: tip.y + 14 }}>
          <div className="tt-title">{tip.d.label}</div>
          <div className="tt-row"><span>{valueLabel}</span><b>{format(tip.d.value)}</b></div>
          {tip.d.n !== undefined && <div className="tt-row"><span>Sample</span><b>{tip.d.n}</b></div>}
          {tip.d.extra?.map((e) => (
            <div key={e.label} className="tt-row"><span>{e.label}</span><b>{e.value}</b></div>
          ))}
          {tip.d.dim && dimNote && <div className="tiny faint" style={{ marginTop: 4 }}>{dimNote}</div>}
        </div>
      )}
    </figure>
  );
}
