export function fmtDate(iso: string | null | undefined, withTime = true): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString(undefined, {
    day: "numeric",
    month: "short",
    ...(withTime ? { hour: "2-digit", minute: "2-digit" } : { year: "numeric" }),
  });
}

export function timeAgo(iso: string | null | undefined): string {
  if (!iso) return "—";
  const diff = (Date.now() - new Date(iso).getTime()) / 1000;
  const future = diff < 0;
  const s = Math.abs(diff);
  const unit =
    s < 60 ? `${Math.round(s)}s` : s < 3600 ? `${Math.round(s / 60)}m` : s < 86400 ? `${Math.round(s / 3600)}h` : `${Math.round(s / 86400)}d`;
  return future ? `in ${unit}` : `${unit} ago`;
}

export const pct = (v: number | null | undefined, digits = 0) =>
  v === null || v === undefined ? "—" : `${(v * 100).toFixed(digits)}%`;

export const num = (v: number | null | undefined, digits = 2) =>
  v === null || v === undefined ? "—" : v.toFixed(digits);

export const humanize = (s: string | null | undefined) =>
  !s ? "—" : s.replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase());

export function countWords(text: string): number {
  return (text.match(/\b[\w'’-]+\b/g) || []).length;
}

export const TIER_LABEL: Record<string, string> = {
  TIER_1_MUST_APPLY: "Tier 1",
  TIER_2_BACKUP: "Tier 2",
  REJECT: "Reject",
};

export const STEP_LABEL: Record<string, string> = {
  initial: "Initial email",
  followup_day4: "Day 4 follow-up",
  final_day10: "Day 10 final nudge",
};

export const slugName = (s: string) => s.replace(/[-_]+/g, " ").replace(/^\w/, (c) => c.toUpperCase());

const PROVIDER_LABEL: Record<string, string> = { gemini: "Gemini", groq: "Groq", ollama: "Local (Ollama)" };

/** "Gemini → Groq → Local (Ollama)", or "none" */
export function providerChain(providers: string[] | undefined): string {
  return providers && providers.length ? providers.map((p) => PROVIDER_LABEL[p] ?? p).join(" → ") : "none";
}
