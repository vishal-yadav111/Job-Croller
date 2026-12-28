// Shapes returned by the FastAPI backend (backend/app/main.py).

export type PipelineStatus =
  | "discovered"
  | "rejected"
  | "drafted"
  | "qa_failed"
  | "awaiting_approval"
  | "sent"
  | "followup_scheduled"
  | "replied"
  | "closed";

export type FitTier = "TIER_1_MUST_APPLY" | "TIER_2_BACKUP" | "REJECT";
export type ApprovalStatus = "pending" | "approved" | "edited_and_approved" | "rejected" | "expired";
export type ApprovalType = "send_email" | "send_followup" | "fit_review" | "contact_needed";
export type ThreadStatus = "active" | "replied" | "closed";
export type ReplyClass =
  | "INTERVIEW_INVITE"
  | "TECHNICAL_ASSIGNMENT"
  | "REQUEST_FOR_INFO"
  | "REJECTION"
  | "AUTO_REPLY_OOO"
  | "OTHER";

export interface Health {
  status: "ok" | "degraded";
  database: boolean;
  redis: boolean;
  dry_run: boolean;
}

export interface Dashboard {
  funnel: Partial<Record<PipelineStatus, number>>;
  fit_tiers: Partial<Record<FitTier, number>>;
  sent_last_30d: number;
  reply_rate_30d: number | null;
  pending_approvals: number;
  scheduled_emails: number;
  sends_today: number;
  daily_cap: number;
  outbound_paused: boolean;
  dry_run: boolean;
  decision_backend: "typesafe" | "llm" | "none";
  llm_providers: ("gemini" | "groq" | "ollama")[];
  reply_detection: "poll" | "push";
  send_window: string;
}

export interface JobRow {
  id: number;
  title: string;
  company: string;
  company_id?: number;
  company_domain: string | null;
  location: string | null;
  remote_type: string;
  source: string;
  source_url: string;
  apply_url: string | null;
  status: PipelineStatus;
  fit_tier: FitTier | null;
  fit_probability: number | null;
  deterministic_reject_reason: string | null;
  tech_stack: string[];
  posted_at: string | null;
  created_at: string | null;
  has_pipeline: boolean;
  outreach_mode?: "direct" | "referral";
}

export interface QAAuditRow {
  attempt: number;
  reviewer: "jev" | "adk" | "human";
  passed: boolean;
  fulfillment: number | null;
  language: number | null;
  hallucination_risk: number | null;
  spam_risk: number | null;
  critique: string | null;
  unsupported_claims: string[];
}

export interface OutreachRow {
  id: number;
  step: "initial" | "followup_day4" | "final_day10";
  status: string;
  subject: string;
  body: string;
  word_count: number;
  evidence: string[];
  dry_run: boolean;
  scheduled_for: string | null;
  sent_at: string | null;
  gmail_draft_id: string | null;
  cancelled_reason: string | null;
  error: string | null;
  contact: { email: string; full_name: string | null; role_title: string | null } | null;
  qa: QAAuditRow[];
}

export interface JevDecisionRow {
  gate: string;
  question: string;
  result: Record<string, unknown>;
  confidence: number;
  threshold: number;
  escalated: boolean;
  model_version: string;
  latency_ms: number;
}

export interface JobRationale {
  jev_fit?: FitDecision | null;
  years_evidence?: string | null;
  years_preferred_only?: boolean;
  outreach_mode?: "direct" | "referral";
  applied_manually?: boolean;
  applied_at?: string | null;
  raw_title?: string | null;
  domain_found?: { domain: string; source: string; confidence?: number } | null;
  hiring_team?: HiringPerson[];
}

export interface HiringPerson { name: string; title?: string; profile_url?: string; email?: string }

export interface PersonFound {
  email: string;
  full_name: string | null;
  first_name?: string | null;
  role_title: string | null;
  contact_type?: string | null;
  source?: string | null;
  verification_status?: string | null;
  linkedin_url?: string | null;
  do_not_contact?: boolean;
}

export interface DraftPreview {
  subject: string;
  body: string;
  evidence_slugs?: string[];
  model_version?: string | null;
  status?: string;
}

export interface JobDetail extends JobRow {
  jd_text: string;
  min_years_required: number | null;
  fit_rationale: JobRationale | null;
  people_found?: PersonFound[];
  enrichment_errors?: string[];
  draft_preview?: DraftPreview | null;
  outreach: OutreachRow[];
  approvals: Approval[];
  decisions: JevDecisionRow[];
}

export interface FitDecision {
  passed?: boolean | null;
  tier?: FitTier | null;
  match_probability?: number | null;
  escalate?: boolean;
  reason?: string | null;
}

export interface PipelineView {
  job_id: number;
  status: string | null;
  next: string[];
  waiting: boolean;
  interrupts: { id: string; value: Record<string, unknown> }[];
  errors: string[];
  reject_reason: string | null;
  qa_history: Record<string, unknown>[];
  selected_projects: { slug: string; name: string; relevance: number; matched_on: string[] }[] | null;
}

export interface JobRef {
  id: number;
  company: string;
  title: string;
  url: string;
}

export interface ContactRef {
  email: string;
  full_name: string | null;
  role_title: string | null;
  contact_type: string | null;
  verification_status: string | null;
}

export interface QASummary {
  passed: boolean | null;
  fulfillment_score: number | null;
  language_score: number | null;
  hallucination_risk: number | null;
  spam_risk: number | null;
  critique_text: string | null;
  attempt: number | null;
}

export interface EmailApprovalPayload {
  type: "send_email" | "send_followup";
  outreach_id: number;
  step?: string;
  dry_run: boolean;
  flags: string[];
  job: JobRef;
  contact: ContactRef;
  draft: { subject: string; body: string };
  evidence?: { slug: string; name: string; relevance: number; matched_on: string[] }[];
  previous_email?: { subject: string; body: string; sent_at: string };
  qa: QASummary;
  jev_fit_decision?: FitDecision;
}

export interface FitReviewPayload {
  type: "fit_review";
  job: JobRef;
  jev_fit_decision: FitDecision | null;
  question: string;
}

export interface ContactNeededPayload {
  type: "contact_needed";
  job: JobRef;
  apply_url: string;
  enrichment_errors: string[];
  draft?: { subject: string; body: string };
  question: string;
}

export type ApprovalPayload = EmailApprovalPayload | FitReviewPayload | ContactNeededPayload;

export interface Approval {
  id: number;
  kind: string;
  type: ApprovalType | null;
  status: ApprovalStatus;
  job_id: number | null;
  outreach_id: number | null;
  reason: string;
  payload: ApprovalPayload;
  edited_payload: { subject: string; body: string } | null;
  created_at: string | null;
  decided_at: string | null;
  decided_by: string | null;
  note: string | null;
}

export interface ThreadRow {
  id: number;
  status: ThreadStatus;
  job_id: number | null;
  job_title: string | null;
  company: string | null;
  reply_classification: ReplyClass | null;
  reply_received_at: string | null;
  kill_switch_triggered_at: string | null;
  next_followup_step: string | null;
  next_followup_due_at: string | null;
}

export interface ThreadDetail {
  id: number;
  status: ThreadStatus;
  job_id: number | null;
  reply_classification: ReplyClass | null;
  messages: {
    direction: "outbound" | "inbound";
    from: string | null;
    to: string | null;
    subject: string | null;
    body: string | null;
    at: string | null;
    classification: ReplyClass | null;
    confidence: number | null;
  }[];
}

export interface Recommendation {
  area: string;
  action: string;
  rationale: string;
  priority: "high" | "medium" | "low" | string;
}

export interface TrendItem {
  name: string;
  evidence: string;
  relevance_to_candidate: string;
}

export interface MarketFindings {
  trending_stacks?: TrendItem[];
  ai_agent_skills?: TrendItem[];
  salary_bands?: { market: string; role: string; yoe_band: string; range_text: string; source_note: string }[];
  skill_gaps?: string[];
  platform_postings?: JobMarketStats;
}

export interface JobMarketStats {
  postings_seen: number;
  top_stack_all: [string, number][];
  top_stack_in_fit_roles: [string, number][];
  top_locations: [string, number][];
  remote_mix: Record<string, number>;
  salary_midpoints: Record<string, { n: number; median: number; min: number; max: number }>;
}

export interface PlatformFindings {
  data_sufficiency?: string;
  findings?: string[];
  metrics?: PlatformStats;
}

export interface ResearchReport {
  id: number;
  type: "market_intelligence" | "platform_optimization";
  period_start: string;
  period_end: string;
  summary: string;
  findings: MarketFindings & PlatformFindings;
  recommendations: Recommendation[];
  sources: { title: string; uri: string }[];
  model_version: string;
  triggered_by: string;
  created_at: string | null;
}

export interface Breakdown {
  key: string;
  sent: number;
  replied: number;
  reply_rate: number | null;
  positive: number;
  positive_rate: number | null;
}

export interface PlatformStats {
  funnel: {
    jobs_discovered: number;
    passed_deterministic_filter: number;
    fit_tier_1: number;
    fit_tier_2: number;
    rejected: number;
    emails_sent: number;
    threads_started: number;
    threads_with_human_reply: number;
    threads_with_interview_or_assignment: number;
    reply_rate: number | null;
    interview_rate: number | null;
  };
  by_project_highlighted: Breakdown[];
  by_email_length_words: Breakdown[];
  by_send_hour_local: Breakdown[];
  by_fit_tier: Breakdown[];
  reply_after_step: Record<string, number>;
  note: string;
}

export interface WeeklyReport {
  days: number;
  platform: PlatformStats;
  qa: { reviewer: string; audits: number; passed: number }[];
  jev_escalations: number;
}

export interface Autofill {
  job: { id: number; title: string; company: string; apply_url: string };
  fields: Record<string, string>;
  answers: {
    why_this_role: string;
    relevant_projects: { name: string; summary: string; claims: string[] }[];
  };
  outreach_mode?: "direct" | "referral";
  dm_message?: string;
  referral_email?: { subject: string; body: string; status: string } | null;
  policy: { auto_submit: false; note: string };
}

export interface BoardDiscoveryResult {
  discovery: {
    boards: { company: string; ats: string; board_token: string; open_jobs: number; config_entry: string }[];
    not_found: string[];
  };
  model_version: string | null;
  latency_ms: number;
}

export interface LiveEvent {
  type: string;
  at: string;
  [key: string]: unknown;
}

export interface HuntSourceStatus {
  source: string;
  board: string;
  status: "running" | "ok" | "error" | "skipped";
  fetched: number;
  error: string | null;
}

export interface HuntAcceptedItem {
  title: string;
  company: string;
  source: string;
  location: string;
  url?: string;
}

export interface HuntRejectedItem {
  title: string;
  company: string;
  source: string;
  location: string;
  stage: string;
  reason: string;
}

export interface HuntStatus {
  running: boolean;
  trigger: string | null;
  started_at: string | null;
  finished_at: string | null;
  sources: Record<string, HuntSourceStatus>;
  totals: {
    fetched_total: number;
    new_jobs: number;
    already_known: number;
    filtered_out: number;
    too_old: number;
    duplicates_in_batch: number;
    errors: number;
  };
  accepted: HuntAcceptedItem[];
  rejected: HuntRejectedItem[];
  errors: { source: string; board: string; error: string }[];
  skipped_sources: string[];
}

export interface SearchCriteria {
  experience_years: number;
  experience_source: string;
  career_start_date: string | null;
  stretch_years: number;
  max_required_years: number;
  max_job_age_days: number;
  exclude_senior_titles: boolean;
  role_families: Record<string, string[]>;
  stack_domains: Record<string, string[]>;
  excluded: string[];
  locations: string;
  sources: string[];
  updated_at: string | null;
  changes: string[];
  previous_updated_at: string | null;
}

// --- Assisted applications (Apply page + Chrome extension) ---------------------------------------
export type ApplicationStatus = "ready" | "opened" | "filled" | "submitted" | "skipped";

export interface FitVerdict {
  label: string;
  tone: "good" | "info" | "warn" | "bad" | "neutral";
  tier: string | null;
  probability: number | null;
  reason: string | null;
  worth_applying: boolean;
}

export interface ApplicationRow {
  job_id: number;
  title: string;
  company: string;
  location: string | null;
  remote_type: string | null;
  source: string;
  tech_stack: string[];
  posted_at: string | null;
  fit: FitVerdict;
  open_url: string;
  can_autofill: boolean;
  ats: string | null;
  application: {
    status: ApplicationStatus;
    opened_at: string | null;
    filled_at: string | null;
    submitted_at: string | null;
    left_for_user: string[];
    skipped_reason: string | null;
  } | null;
}

export interface ApplicationList {
  items: ApplicationRow[];
  counts: Partial<Record<ApplicationStatus, number>>;
  supported_sites: string[];
  resume_available: boolean;
}

// --- LinkedIn outreach assistant (drafts + reminders; you send) ----------------------------------
export type LinkedInStatus = "suggested" | "note_sent" | "connected" | "messaged" | "replied" | "skipped";

export interface LinkedInTask {
  id: number;
  job: { id: number; title: string; company: string; location: string | null };
  target_role: string;
  why: string | null;
  search_url: string;
  person_name: string | null;
  profile_url: string | null;
  connection_note: string;
  message_after_accept: string;
  followup_message: string;
  status: LinkedInStatus;
  note_sent_at: string | null;
  messaged_at: string | null;
  followup_sent_at: string | null;
  replied_at: string | null;
  remind_at: string | null;
  due: boolean;
  next: { action: string; copy: "connection_note" | "message_after_accept" | "followup_message" | null };
  note_max_chars: number;
  model_version: string | null;
}

export interface LinkedInTaskList {
  items: LinkedInTask[];
  stats: { notes_sent_7d: number; notes_sent_30d: number; replies: number; by_status: Partial<Record<LinkedInStatus, number>> };
  note_max_chars: number;
}

// --- Job-alert emails ------------------------------------------------------------------------------
export interface AlertsStatus {
  enabled: boolean;
  gmail_connected: boolean;
  senders: string[];
  query: string;
  last_run: {
    emails?: number;
    jobs_found?: number;
    new_jobs?: number;
    already_known?: number;
    not_target_role?: number;
    too_old?: number;
    by_site?: Record<string, number>;
    skipped?: string;
    ran_at?: string;
  } | null;
}

// --- AI scout (Claude Code / Codex / Gemini CLI via the JobPilot connector) ------------------------
export interface ScoutAgent { agent: string; label: string; enabled: boolean; path: string | null; install: string }
export interface ScoutStatus {
  enabled: boolean;
  hour: number;
  timezone: string;
  max_new_jobs: number;
  agents: ScoutAgent[];
  running: boolean;
  snippets: Record<"claude_code" | "claude_desktop" | "codex" | "gemini", string>;
}
export interface ScoutRun {
  id: number;
  agent: string;
  trigger: string;
  status: "running" | "ok" | "failed" | "skipped";
  jobs_added: number;
  jobs_rejected: number;
  summary: string | null;
  error: string | null;
  cost_usd: number | null;
  started_at: string;
  finished_at: string | null;
  jobs: { job_id: number; title: string; company: string; status: string }[];
}

// --- People & pages (contacts found, extension page captures, send readiness) ----------------------
export interface ContactRow extends PersonFound {
  id: number;
  do_not_contact: boolean;
  company_id: number;
  company: string | null;
  company_domain: string | null;
  found_at: string | null;
  jobs: { job_id: number; title: string; status: string }[];
}
export interface ContactList { total: number; with_email: number; items: ContactRow[] }
export interface CaptureRow {
  id: number;
  url: string;
  site: string;
  title: string | null;
  title_raw: string | null;
  company_name: string | null;
  company_domain: string | null;
  location: string | null;
  jd_chars: number;
  jd_text: string;
  data: Record<string, unknown> & { hiring_team?: HiringPerson[]; posted?: string; applicants?: string; extracted_by?: string[] };
  job_id: number | null;
  captured_at: string | null;
}
export interface CaptureList { total: number; by_site: Record<string, number>; items: CaptureRow[] }
export interface Readiness {
  can_send: boolean;
  dry_run: boolean;
  gmail_connected: boolean;
  paused: boolean;
  daily_cap: number;
  sent_today: number | null;
  providers: Record<"hunter" | "apollo" | "getprospect", boolean>;
  waiting: Record<string, number>;
  outreach: Record<string, number>;
  contacts_with_email: number;
  blockers: { key: string; text: string; fix: string }[];
}
export interface FindPeopleResult { job_id: number; company_domain: string | null; domain_source: string | null; people: PersonFound[]; notes: string[] }

// ---- Profile, resume upload, keyword match, tailored resumes ------------------------------------
export interface WorkEntry { company: string; title: string; location: string; start: string; end: string; bullets: string[]; tech_stack: string[] }
export interface EducationEntry { school: string; degree: string; field: string; start: string; end: string; score: string }
export interface EvidenceEntry { slug: string; name: string; summary: string; tech_stack: string[]; problem_domains: string[]; verified_claims: string[] }
export interface CandidateProfileDoc {
  identity: { full_name: string; first_name: string; email: string; phone: string; linkedin_url: string; github_url: string; portfolio_url: string; resume_url?: string };
  headline: string;
  years_experience: number;
  location: { current?: string; open_to_relocation?: string; open_to_remote?: boolean; preferred_work_modes?: string[] } & Record<string, unknown>;
  target_roles: string[];
  skills: Record<string, string[]>;
  evidence_bank: EvidenceEntry[];
  summary?: string;
  experience?: WorkEntry[];
  education?: EducationEntry[];
  certifications?: string[];
  [key: string]: unknown;
}
export interface ChecklistItem { key: string; label: string; done: boolean; hint: string }
export interface ProfileResponse {
  profile: CandidateProfileDoc;
  checklist: ChecklistItem[];
  complete_pct: number;
  resume_file: { exists: boolean; name: string; size?: number; updated_at?: string };
  years_from_config: number | null;
}
export interface ResumeUploadResult {
  parsed_by: "ai" | "rules";
  proposed: CandidateProfileDoc;
  notes: string[];
  warnings: string[];
  text_chars: number;
  file: { kind: string; saved_as: string; used_for_applications: boolean };
}
export interface KeywordMatch { score: number | null; jd_chars?: number; wanted: string[]; matched: string[]; addable: string[]; missing: string[] }
export interface ResumeContent {
  name: string;
  headline: string;
  contact: string[];
  summary: string;
  skills: { group: string; items: string[] }[];
  experience: (Omit<WorkEntry, "tech_stack">)[];
  projects: { slug: string; name: string; tech_stack: string[]; bullets: string[] }[];
  education: EducationEntry[];
  certifications: string[];
  target: { job_id?: number; title: string; company: string } | null;
  tailored_by: "ai" | "rules" | null;
  changes: string[];
  removed: string[];
}
export interface TailoredResumeRow { id: number; job_id: number; content: ResumeContent; match_before: number | null; match_after: number | null; model_version: string | null; created_at: string | null }
export interface JobResume { job_id: number; base_match: KeywordMatch; tailored: TailoredResumeRow | null; tailored_match: KeywordMatch | null }
