"use client";

import { useState, type ReactNode } from "react";
import { Icon } from "./Icon";
import type { ApiError } from "@/lib/api";
import { humanize, TIER_LABEL } from "@/lib/format";

type Tone = "neutral" | "info" | "good" | "warning" | "serious" | "critical";

export function Badge({ tone = "neutral", icon, children, title }: { tone?: Tone; icon?: string; children: ReactNode; title?: string }) {
  return (
    <span className={`badge ${tone === "neutral" ? "" : tone}`} title={title}>
      {icon && <Icon name={icon} />}
      {children}
    </span>
  );
}

const STATUS_TONE: Record<string, [Tone, string?]> = {
  discovered: ["neutral"],
  rejected: ["neutral", "x"],
  drafted: ["info"],
  qa_failed: ["serious", "alert"],
  awaiting_approval: ["warning", "clock"],
  sent: ["info", "send"],
  followup_scheduled: ["info", "clock"],
  replied: ["good", "reply"],
  closed: ["neutral"],
  // outreach
  draft: ["neutral"],
  approved: ["info", "check"],
  scheduled: ["info", "clock"],
  dry_run_drafted: ["neutral", "doc"],
  cancelled: ["neutral", "x"],
  failed: ["critical", "alert"],
  // approvals
  pending: ["warning", "clock"],
  edited_and_approved: ["good", "check"],
  expired: ["neutral"],
  // threads
  active: ["info"],
};

/** Status colors always come with an icon and a text label, never color alone. */
export function StatusBadge({ status }: { status: string | null | undefined }) {
  if (!status) return <span className="faint">—</span>;
  const [tone, icon] = STATUS_TONE[status] ?? ["neutral"];
  return (
    <Badge tone={tone} icon={icon}>
      {humanize(status)}
    </Badge>
  );
}

export function TierBadge({ tier }: { tier: string | null | undefined }) {
  if (!tier) return <span className="faint">—</span>;
  const tone: Tone = tier === "TIER_1_MUST_APPLY" ? "good" : tier === "TIER_2_BACKUP" ? "info" : "neutral";
  const icon = tier === "TIER_1_MUST_APPLY" ? "flag" : tier === "REJECT" ? "x" : undefined;
  return (
    <Badge tone={tone} icon={icon}>
      {TIER_LABEL[tier] ?? tier}
    </Badge>
  );
}

const REPLY_TONE: Record<string, [Tone, string]> = {
  INTERVIEW_INVITE: ["good", "sparkle"],
  TECHNICAL_ASSIGNMENT: ["good", "doc"],
  REQUEST_FOR_INFO: ["info", "info"],
  REJECTION: ["neutral", "x"],
  AUTO_REPLY_OOO: ["neutral", "clock"],
  OTHER: ["neutral", "mail"],
};

export function ReplyBadge({ value }: { value: string | null | undefined }) {
  if (!value) return <span className="faint">—</span>;
  const [tone, icon] = REPLY_TONE[value] ?? ["neutral", "mail"];
  return (
    <Badge tone={tone} icon={icon}>
      {humanize(value)}
    </Badge>
  );
}

export function Banner({ tone = "info", title, children, action }: { tone?: Tone; title?: string; children?: ReactNode; action?: ReactNode }) {
  const icon = tone === "good" ? "check" : tone === "critical" || tone === "warning" ? "alert" : "info";
  return (
    <div className={`banner ${tone}`} role={tone === "critical" ? "alert" : "status"}>
      <Icon name={icon} />
      <div style={{ flex: 1, minWidth: 0 }}>
        {title && <div className="strong">{title}</div>}
        {children && <div className="small muted">{children}</div>}
      </div>
      {action}
    </div>
  );
}

export function Empty({ icon = "inbox", title, children }: { icon?: string; title: string; children?: ReactNode }) {
  return (
    <div className="empty">
      <Icon name={icon} />
      <div className="strong" style={{ color: "var(--text-primary)" }}>{title}</div>
      {children && <div className="small">{children}</div>}
    </div>
  );
}

export function Loading({ rows = 3, height = 18 }: { rows?: number; height?: number }) {
  return (
    <div className="stack-sm" aria-busy="true" aria-label="Loading">
      {Array.from({ length: rows }, (_, i) => (
        <div key={i} className="skeleton" style={{ height, width: `${92 - i * 11}%` }} />
      ))}
    </div>
  );
}

export function ErrorState({ error, onRetry }: { error: ApiError | Error; onRetry?: () => void }) {
  const status = "status" in error ? (error as ApiError).status : undefined;
  return (
    <Banner
      tone="critical"
      title={status === 0 ? "Backend unreachable" : status === 401 ? "Not authorized" : "Something went wrong"}
      action={
        <div className="row">
          {status === 401 || status === 0 ? (
            <a className="btn btn-sm" href="/settings">Settings</a>
          ) : null}
          {onRetry && (
            <button className="btn btn-sm" onClick={onRetry}>
              <Icon name="refresh" /> Retry
            </button>
          )}
        </div>
      }
    >
      {error.message}
    </Banner>
  );
}

export function Card({ title, hint, actions, children, pad = true }: { title?: ReactNode; hint?: ReactNode; actions?: ReactNode; children: ReactNode; pad?: boolean }) {
  return (
    <section className="card">
      {(title || actions) && (
        <div className="card-head">
          <div>
            {title && <h2>{title}</h2>}
            {hint && <div className="hint">{hint}</div>}
          </div>
          {actions && <div className="row">{actions}</div>}
        </div>
      )}
      {pad ? <div className="card-body">{children}</div> : children}
    </section>
  );
}

export function Stat({ label, value, of, foot, href, meter }: { label: string; value: ReactNode; of?: ReactNode; foot?: ReactNode; href?: string; meter?: number }) {
  const body = (
    <>
      <div className="stat-label">{label}</div>
      <div className="stat-value">
        {value}
        {of !== undefined && <span className="of"> / {of}</span>}
      </div>
      {meter !== undefined && (
        <div className={`meter ${meter >= 1 ? "crit" : meter >= 0.8 ? "warn" : ""}`} role="meter" aria-valuenow={Math.round(meter * 100)} aria-valuemin={0} aria-valuemax={100}>
          <span style={{ width: `${Math.min(100, meter * 100)}%` }} />
        </div>
      )}
      {foot && <div className="stat-foot">{foot}</div>}
    </>
  );
  return (
    <div className="card">
      {href ? <a className="stat" href={href}>{body}</a> : <div className="stat">{body}</div>}
    </div>
  );
}

export function CopyButton({ text, label = "Copy" }: { text: string; label?: string }) {
  const [done, setDone] = useState(false);
  return (
    <button
      className="btn btn-sm btn-ghost"
      onClick={async () => {
        await navigator.clipboard.writeText(text);
        setDone(true);
        setTimeout(() => setDone(false), 1200);
      }}
      title={`Copy ${label.toLowerCase()}`}
    >
      <Icon name={done ? "check" : "copy"} /> {done ? "Copied" : label}
    </button>
  );
}

export function Modal({ title, onClose, children, footer }: { title: string; onClose: () => void; children: ReactNode; footer?: ReactNode }) {
  return (
    <div className="overlay" onMouseDown={(e) => e.target === e.currentTarget && onClose()} onKeyDown={(e) => e.key === "Escape" && onClose()}>
      <div className="modal" role="dialog" aria-modal="true" aria-label={title}>
        <div className="modal-head">
          <h2>{title}</h2>
          <button className="btn btn-ghost btn-sm" onClick={onClose} aria-label="Close">
            <Icon name="x" />
          </button>
        </div>
        <div className="modal-body">{children}</div>
        {footer && <div className="modal-foot">{footer}</div>}
      </div>
    </div>
  );
}

export function Tabs<T extends string>({ tabs, value, onChange }: { tabs: { id: T; label: string; count?: number }[]; value: T; onChange: (v: T) => void }) {
  return (
    <div className="tabs" role="tablist">
      {tabs.map((t) => (
        <button key={t.id} role="tab" aria-selected={value === t.id} className={`tab ${value === t.id ? "active" : ""}`} onClick={() => onChange(t.id)}>
          {t.label}
          {t.count !== undefined && <span className="count">{t.count}</span>}
        </button>
      ))}
    </div>
  );
}

export function PageHead({ title, sub, actions }: { title: string; sub?: ReactNode; actions?: ReactNode }) {
  return (
    <div className="page-head">
      <div>
        <h1>{title}</h1>
        {sub && <div className="sub">{sub}</div>}
      </div>
      {actions && <div className="row">{actions}</div>}
    </div>
  );
}
