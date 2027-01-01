/**
 * Typed REST API client for Latexy.
 * Handles job submission, state polling, result fetching, and PDF download.
 * All real-time updates come through the WebSocket (ws-client.ts).
 */

import { createTraceHeaders, trackBusinessEvent } from './telemetry'
import { captureAnalyticsEvent, readAnalyticsConsent } from './analytics/posthog'
import { currentUiLocale } from './ui-locale'
import type { ATSDeepAnalysis, RenderArtifact } from './event-types'
import { readEngineCapability } from './engine-capability'
import type { AdminPlanCatalogResponse, CatalogPlanUpdate, CatalogQuotaUpdate } from './plan-catalog'
import { fetchAcceptedArtifact } from './accepted-artifact-recovery'
import { buildAdminFeedbackQuery } from './admin-feedback'

const API_BASE =
  process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8030'

/**
 * Admin analytics endpoints exclude internal/test accounts by default. Only
 * send the override when the operator explicitly opts in, so existing requests
 * keep their historical default and cache keys.
 */
function applyCohortQuery(
  qs: URLSearchParams,
  includeInternal?: boolean,
): void {
  if (includeInternal) qs.set('include_internal', 'true')
}

// ------------------------------------------------------------------ //
//  Request / Response types                                           //
// ------------------------------------------------------------------ //

export type JobType =
  | 'latex_compilation'
  | 'auto_fit'
  | 'llm_optimization'
  | 'combined'
  | 'ats_scoring'
  | 'cover_letter_generation'

export type OptimizationLevel = 'conservative' | 'balanced' | 'aggressive'

export type LatexCompiler = 'pdflatex' | 'xelatex' | 'lualatex'

export const ALLOWED_LATEXMK_FLAGS = [
  '--synctex=1',
  '--file-line-error',
  '--interaction=nonstopmode',
  '--halt-on-error',
] as const

export type LatexmkFlag = typeof ALLOWED_LATEXMK_FLAGS[number]

export interface CompileSettings {
  compiler?: LatexCompiler
  texlive_version?: string | null
  main_file?: string
  latexmk_flags?: LatexmkFlag[]
  extra_packages?: string[]
  halt_on_error?: boolean
  draft_mode?: boolean
  tagged_pdf?: boolean
}

// ── Collaboration (Feature 40) ─────────────────────────────────────────────

export type CollabRole = 'editor' | 'commenter' | 'viewer'

export interface CollaboratorInfo {
  id: string
  resume_id: string
  user_id: string
  user_name: string | null
  user_email: string | null
  role: CollabRole
  invited_by: string | null
  joined_at: string | null
  created_at: string
}

export interface PresenceUser {
  name: string
  color: string
}

export interface JobSubmitRequest {
  job_type: JobType
  latex_content?: string
  job_description?: string
  optimization_level?: OptimizationLevel
  user_plan?: string
  device_fingerprint?: string
  industry?: string
  target_sections?: string[]
  custom_instructions?: string
  model?: string
  metadata?: Record<string, unknown>
  compiler?: LatexCompiler
  persona?: string
  // Guided-intake direction (input-driven optimization)
  seniority?: string
  tone?: string
  emphasize?: string[]
  downplay?: string[]
  auto_fit_intensity?: number
}

/** One discrete, independently-applicable change from /optimize/segment-changes. */
export interface ChangeHunk {
  id: string
  kind: 'modified' | 'added' | 'removed'
  original_text: string
  new_text: string
  before_context: string
  after_context: string
  section: string | null
  rationale: string | null
  original_start: number
  original_end: number
}

export interface SegmentChangesResponse {
  hunks: ChangeHunk[]
  summary: { total: number; added: number; modified: number; removed: number }
}

export interface OptimizationHistoryEntry {
  id: string
  created_at: string
  ats_score: number | null
  changes_count: number
  tokens_used: number | null
}

export interface BenchmarkResult {
  percentile: number | null
  sample_size: number
  cohort_median: number | null
  cohort_p25: number | null
  cohort_p75: number | null
  industry: string
  sufficient_data: boolean
  message?: string | null
  cohort_label?: string
  methodology?: string
}

export interface RecordOptimizationRequest {
  original_latex: string
  optimized_latex: string
  changes_made?: Array<{ section: string; change_type: string; reason: string }>
  ats_score?: number
  ats_score_before?: number
  ats_score_after?: number
  industry?: string
  profile?: string
  tokens_used?: number
  job_description?: string
}

export interface JobSubmitResponse {
  success: boolean
  job_id: string
  message: string
  estimated_time?: number
  /** True when an exact render cache hit avoided a compile-container spawn. */
  cached?: boolean | null
  /** Stable public manifest metadata for the cached artifact, when applicable. */
  cached_artifact?: RenderArtifact | null
}

export interface WebSocketTicketResponse {
  ticket: string
  expires_in: number
}

export interface JobStateResponse {
  artifact?: RenderArtifact | null
  job_id?: string
  job_type?: JobType
  status: 'queued' | 'processing' | 'completed' | 'failed' | 'cancelled'
  stage: string
  percent: number
  last_updated: number
  created_at?: number
  user_id?: string
  /** Short-lived owner-scoped PDF link, only while the terminal result is fresh. */
  pdf_url?: string | null
  /** Unix seconds at which the additive pdf_url expires. */
  pdf_url_expires_at?: number | null
}

export interface JobResultResponse {
  success: boolean
  job_id: string
  /** Durable completion is retained even when its generated output is unavailable. */
  recovery_complete?: boolean
  omitted_output_fields?: string[]
  error_code?: string
  error_class?: string
  /** Null is meaningful for jobs that complete without a PDF artifact. */
  pdf_job_id?: string | null
  ats_score?: number
  ats_details?: {
    category_scores: Record<string, number>
    recommendations: string[]
    strengths: string[]
    warnings: string[]
  }
  changes_made?: Array<{
    section: string
    change_type: string
    reason: string
  }>
  compilation_time?: number
  optimization_time?: number
  analysis_time?: number
  tokens_used?: number
  page_count?: number | null
  /** Plain text recovered from the compiled PDF by the backend extractor. */
  extracted_text?: string | null
  /** Short-lived owner-scoped PDF link emitted with the terminal result. */
  pdf_url?: string | null
  /** Unix seconds at which the additive pdf_url expires. */
  pdf_url_expires_at?: number | null
  /** Durable deep-ATS payload used when the event stream was missed. */
  deep_analysis?: ATSDeepAnalysis
  /** Durable generated cover-letter output used when the event stream was missed. */
  cover_letter_latex?: string
  auto_fit?: boolean
  fit_succeeded?: boolean
  fit_intensity?: number
  /** True when this result came from a draft-mode (typing preview) compile. */
  draft?: boolean
  fit_attempts?: number
  fitted_latex?: string
  error?: string
}

export interface TrialStatusResponse {
  usageCount: number
  remainingUses: number
  blocked: boolean
  canUse: boolean
  lastUsed: string | null
}

export interface HealthResponse {
  /** "healthy" or "degraded" — degraded when any backing service below is down. */
  status: string
  version: string
  latex_available: boolean
  database?: string
  redis?: string
  /** Object storage. Its absence from this type is how a 502-ing template
   *  gallery went unnoticed while /health still reported healthy. */
  storage?: string
  /** Exact revision of the backend process answering this request, when the
   *  runtime carries a validated value. Null means unattested, not healthy. */
  commit_sha?: string | null
  /** "modal" | "production" | "local" - descriptive observability metadata. */
  deployment_target?: string
  /** Server rollout capability for the opt-in LuaLaTeX tagged-PDF pilot. */
  tagged_pdf_available?: boolean
}

export interface BillingAvailability {
  provider?: 'dodo' | null
  featureEnabled: boolean
  mode: 'enabled' | 'disabled' | 'unconfigured'
  available: boolean
  reason: string | null
  message: string
}

export interface CurrentSubscriptionResponse {
  userId: string
  planId: string
  planName: string
  status: string
  features: {
    compilations: number | string
    optimizations: number | string
    historyRetention: number
    prioritySupport: boolean
    apiAccess: boolean
    apiDailyLimit?: number
    availabilityUnknown?: boolean
    customModels?: boolean
  }
  subscriptionId?: string
  currentPeriodEnd?: string
  storedPlanId?: string
  effectivePlanId?: string
  trial?: {
    active: boolean
    used: boolean
    eligible: boolean
    planId?: string | null
    startedAt?: string | null
    endsAt?: string | null
    daysRemaining?: number | null
    conversionPrompt: {
      visible: boolean
      reason?: string | null
      message: string
      cta: string
    }
  }
  dunning?: {
    visible: boolean
    reason?: string | null
    inGrace?: boolean
    graceEndsAt?: string | null
    message: string
    cta: string
  }
}

export interface SubscriptionReconciliationResponse {
  success: boolean
  status: 'reconciled' | 'pending' | 'closed' | 'unavailable'
  subscriptionId?: string
  planId?: string
  currentPeriodEnd?: string
  message?: string
}

export interface CouponValidationResponse {
  valid: boolean
  message: string
  discountPercent?: number | null
  code?: string | null
}

export interface SubscriptionCreateResponse {
  shortUrl?: string
  checkoutSessionId?: string
  subscriptionId?: string
  checkoutType?: 'hosted'
  message?: string
  verificationRequired?: boolean
  verificationPreviewUrl?: string | null
  coupon?: {
    code: string
    discount_percent: number
    message: string
  } | null
}

export interface DeveloperKey {
  id: string
  name: string
  key_prefix: string
  last_used_at: string | null
  request_count: number
  is_active: boolean
  scopes: string[]
  created_at: string
}

export interface DeveloperKeyCreateResponse extends DeveloperKey {
  full_key: string
}

export interface DeveloperUsagePoint {
  date: string
  count: number
}

export interface DeveloperUsageResponse {
  plan_id: string
  daily_limit: number
  history: DeveloperUsagePoint[]
}

export interface TeamSeat {
  id: string
  member_email: string
  member_user_id?: string | null
  status: string
  invited_at: string
  joined_at?: string | null
}

export interface TeamInviteResponse extends TeamSeat {
  invite_preview_url?: string | null
  message: string
}

function httpErrorStatus(error: unknown): number | undefined {
  const message = error instanceof Error ? error.message : String(error)
  const match = message.match(/^HTTP (\d{3}):/)
  return match ? Number(match[1]) : undefined
}

export interface ResumeBase {
  title: string
  latex_content: string
  is_template?: boolean
  tags?: string[]
}

export interface ResumeResponse extends ResumeBase {
  id: string
  user_id: string
  content_revision?: number
  access_role?: import('@/lib/resume-access').ResumeAccessRole
  parent_resume_id?: string | null
  variant_visibility?: VariantVisibility | null
  variant_count?: number
  selected_template_id?: string | null
  content_source?: string
  builder_status?: 'active' | 'detached'
  structured_content?: StructuredResume | null
  structured_version?: number
  metadata?: { compiler?: string; custom_flags?: string; pinned?: boolean; [key: string]: unknown } | null
  share_token?: string | null
  share_url?: string | null
  share_anonymous?: boolean
  share_review_comments?: boolean
  // GitHub sync (Feature 37)
  github_sync_enabled?: boolean
  github_repo_name?: string | null
  github_last_sync_at?: string | null
  // Dropbox sync (Feature 77)
  dropbox_sync_enabled?: boolean
  dropbox_folder_path?: string | null
  dropbox_last_sync_at?: string | null
  portfolio_visible?: boolean
  created_at: string
  updated_at: string
  // Archive / Pin / Tags (Feature 39)
  archived_at?: string | null
  pinned?: boolean
  // Freshness (Feature 48) — computed server-side from updated_at
  days_since_updated?: number
  freshness_status?: 'fresh' | 'stale' | 'very_stale'
  // Feature 86 — presentation support
  document_type?: string
}

export interface DiffWithParentResponse {
  parent_latex: string
  parent_title: string
  variant_latex: string
  variant_title: string
}

export interface ResumeCreate extends ResumeBase {
  document_type?: string
}

interface ResumeUpdateFields {
  title?: string
  is_template?: boolean
  tags?: string[]
  document_type?: string
  portfolio_visible?: boolean
}

interface ResumeUpdateMetadata extends ResumeUpdateFields {
  latex_content?: never
  expected_latex_content?: never
}

/**
 * Full-document writes require the source snapshot they were based on. This
 * keeps stale collaboration/autosave clients from silently clobbering newer
 * content while preserving metadata-only PATCH-like PUT compatibility.
 */
export type ResumeUpdate = ResumeUpdateMetadata | (ResumeUpdateFields & {
  latex_content: string
  expected_latex_content: string
})

export interface SuggestionDecisionRequest {
  suggestion_id: string
  status: 'accepted' | 'rejected' | 'conflicted'
  expected_content: string
  original_text: string
  replacement_text: string
  prefix?: string
  suffix?: string
}

export interface SuggestionDecisionResponse {
  suggestion_id: string
  status: 'accepted' | 'rejected' | 'conflicted'
  decided_by_role: 'owner' | 'editor'
  decided_at: string
  latex_content: string
  replayed: boolean
  replay_available: boolean
}

export interface ResumeStats {
  total_resumes: number
  total_templates: number
  last_updated: string | null
  avg_ats_score: number | null
  best_ats_score: number | null
  optimized_count: number
}

export interface UserPreferences {
  has_onboarded?: boolean
  theme?: 'light' | 'dark'
  spell_dictionary?: string[]
}

export interface MeResponse {
  id: string
  email: string
  plan: string
  role: UserRole
  preferences: UserPreferences
}

export type UserPreferencesUpdate = Partial<UserPreferences>

export interface AccountPreferenceRequestContext {
  authToken: string
  isCurrent: () => boolean
}

export interface AcademicCVReport {
  is_academic_cv: boolean
  detected_sections: string[]
  estimated_pages: number
  confidence: number
  reasons: string[]
}

export interface AcademicCVConvertRequest {
  target_industry: 'tech' | 'data_science' | 'finance' | 'consulting' | 'product' | 'other'
  target_role_description?: string
  title?: string
  force?: boolean
}

export interface AcademicCVConvertResponse {
  success: boolean
  variant_resume_id: string
  job_id: string
  report: AcademicCVReport
}

export interface StructuredResume {
  section_titles?: Record<string, string>
  basics: {
    name: string
    label: string
    email: string
    phone: string
    location: string
    website: string
    linkedin: string
    github: string
    summary: string
  }
  experience: Array<{
    id: string
    title: string
    company: string
    location: string
    start_date: string
    end_date: string
    current: boolean
    summary: string
    bullets: string[]
    bullet_ids: string[]
    technologies: string[]
  }>
  education: Array<{
    id: string
    institution: string
    degree: string
    field: string
    location: string
    start_date: string
    end_date: string
    gpa: string
    highlights: string[]
  }>
  projects: Array<{
    id: string
    name: string
    role: string
    url: string
    start_date: string
    end_date: string
    description: string
    bullets: string[]
    bullet_ids: string[]
    technologies: string[]
  }>
  skills: Array<{
    id: string
    name: string
    keywords: string[]
  }>
  certifications: Array<{
    id: string
    name: string
    issuer: string
    date: string
    url: string
  }>
  awards: Array<{ id: string; name: string; detail: string }>
  languages: Array<{ id: string; name: string; detail: string }>
  interests: Array<{ id: string; name: string; detail: string }>
  section_order: string[]
  hidden_sections: string[]
}

export interface VariantVisibility {
  hidden_sections: string[]
  hidden_entries: Record<string, string[]>
  hidden_list_items: Record<string, Record<string, VariantListItemSelector[]>>
}

export interface VariantListItemSelector {
  index: number
  value: string
}

export interface VariantVisibilityResponse {
  resume: ResumeResponse
  source_resume_id: string
  source_title: string
  source_content: StructuredResume
  effective_content: StructuredResume
  visibility: VariantVisibility
  metrics: BuilderMetricsResponse
  preview: BuilderPreviewResponse
  template_family: string
}

export interface BuilderCapabilitiesResponse {
  guided_builder_version: number
}

export interface BuilderTemplateResponse {
  id: string
  name: string
  description: string | null
  category: string
  category_label: string
  sort_order: number
  thumbnail_url: string | null
  pdf_url: string | null
  template_family: string
}

export interface BuilderMetricsResponse {
  completeness_score: number
  page_estimate: number
  warnings: string[]
  missing_sections: string[]
}

export interface BuilderPreviewResponse {
  template_family: string
  sections: Array<{
    key: string
    title: string
    items: unknown[]
  }>
}

export interface BuilderResumeResponse {
  resume: ResumeResponse
  metrics: BuilderMetricsResponse
  preview: BuilderPreviewResponse
  template_family: string
  ats_profile: CanonicalATSResume
}

export interface ATSPartialDate {
  value: string | null
  is_current: boolean
  found_year: boolean
  found_month: boolean
  found_day: boolean
}

export interface CanonicalATSResume {
  identity: { given_name: string; family_name: string }
  contact: { email: string; phone: string; city: string; region: string; country: string }
  links: { linkedin: string; personal_site: string }
  work: Array<{
    employer: string
    job_title: string
    start_date: ATSPartialDate
    end_date: ATSPartialDate
    is_current: boolean
    description: string
  }>
  education: Array<{
    institution: string
    degree: string
    field: string
    start_date: ATSPartialDate
    end_date: ATSPartialDate
  }>
  skills: string[]
}

export interface BuilderSeedUploadResponse {
  success: boolean
  filename: string
  format: string
  structured_content: StructuredResume
  metrics: BuilderMetricsResponse
  interchange_warnings?: string[]
}

export interface ResumeValidationIssue {
  path: string
  message: string
  line: number | null
  column: number | null
}

export class BuilderSeedValidationError extends Error {
  constructor(message: string, public readonly issues: ResumeValidationIssue[]) {
    super(message)
    this.name = 'BuilderSeedValidationError'
  }
}

export interface ScoreHistoryPoint {
  timestamp: string
  ats_score: number
  label: string | null
}

export interface PaginatedResumesResponse {
  resumes: ResumeResponse[]
  total: number
  page: number
  limit: number
  pages: number
}

export interface UserAnalyticsResponse {
  user_id: string
  period_days: number
  total_compilations: number
  successful_compilations: number
  success_rate: number
  total_optimizations: number
  avg_compilation_time: number
  feature_usage: Record<string, number>
  daily_activity: Record<string, number>
  most_active_day: string | null
}

export interface AnalyticsTimeseriesPoint {
  date: string
  events: number
  compile_events: number
  optimize_events: number
  feature_events: number
}

export interface CompilationTimeseriesPoint {
  date: string
  total: number
  completed: number
  failed: number
  cancelled: number
  avg_latency: number
}

export interface OptimizationTimeseriesPoint {
  date: string
  total: number
  avg_tokens: number
  avg_ats_score: number
}

export interface FeatureSeriesPoint {
  feature: string
  count: number
  last_used_at: string | null
}

export interface UserAnalyticsTimeseriesResponse {
  user_id: string
  period_days: number
  activity_series: AnalyticsTimeseriesPoint[]
  compilation_series: CompilationTimeseriesPoint[]
  optimization_series: OptimizationTimeseriesPoint[]
  feature_series: FeatureSeriesPoint[]
  status_distribution: Record<string, number>
}

export interface AdminAnalyticsTimeseriesPoint {
  date: string
  new_users: number
  active_users: number
  compilations: number
  completed_compilations: number
  failed_compilations: number
  optimizations: number
  events: number
  chargebacks_inr?: number
  revenue_inr: number
}

export interface AdminFeatureUsage {
  feature: string
  count: number
  last_used_at: string | null
}

export interface AdminRecentEvent {
  id: string
  action: string
  user_id: string | null
  metadata: Record<string, unknown>
  created_at: string | null
}

export type AdminActivityCategory = 'signup' | 'payment' | 'compile' | 'optimize' | 'error'

export interface AdminActivityEvent {
  id: string
  category: AdminActivityCategory
  event: string
  created_at: string
  href: string | null
}

export interface AdminActivityFeedResponse {
  items: AdminActivityEvent[]
  next_cursor: string | null
  has_more: boolean
  mode: 'live' | 'fallback'
  degraded: boolean
  detail: string | null
  generated_at: string
}

export type AdminHogQLTemplateId =
  | 'activation_funnel'
  | 'event_trends'
  | 'weekly_retention'
  | 'replay_health'
  | 'replay_errors'

export interface AdminHogQLQueryRequest {
  template: AdminHogQLTemplateId | string
  params?: Record<string, string | number>
}

export interface AdminHogQLSuppressionMetadata {
  min_cohort_size: number
  suppressed_rows: number
  suppressed_cells: number
  primary_suppressed_cells: number
  complementary_suppressed_cells: number
  rule: string
}

export interface AdminHogQLQueryResponse {
  status: 'ok'
  template: AdminHogQLTemplateId | string
  label: string
  description: string
  category: 'funnel' | 'trends' | 'retention' | 'replay' | string
  params: Record<string, string | number>
  params_hash: string
  columns: string[]
  rows: Array<Record<string, string | number | boolean | null>>
  row_count: number
  suppressed_count: number
  suppressed_rows: number
  suppressed_cells: number
  suppression: AdminHogQLSuppressionMetadata
  truncated: boolean
  limit: number
  min_cohort_size: number
  read_only: boolean
  aggregate_only: boolean
  generated_at: string
}

export interface AdminOperationsSummary {
  queued_jobs: number
  processing_jobs: number
  failed_jobs_24h: number
  completed_jobs_24h: number
  webhook_failures_24h: number
  active_users_24h: number
}

export type AdminAttentionSeverity = 'critical' | 'high' | 'medium' | 'low'

export interface AdminAttentionItem {
  key: string
  title: string
  severity: AdminAttentionSeverity
  owner: string
  count: number
  oldest_at: string | null
  href: string
  detail: string
  source_status: 'ok' | 'partial' | 'unavailable'
  next_expiry_at?: string | null
  days_until_expiry?: number | null
  metadata_status?: 'complete' | 'partial' | 'unknown'
}

export interface AdminAttentionSource {
  key: string
  status: 'ok' | 'partial' | 'unavailable'
  count?: number
  detail?: string
  metadata_status?: 'complete' | 'partial' | 'unknown'
  domain_expiring?: number
  certificate_expiring?: number
  unverified?: number
  unknown_domain_expiry?: number
  unknown_certificate_expiry?: number
}

export interface AdminAttentionResponse {
  generated_at: string
  overall: 'attention' | 'clear'
  partial: boolean
  items: AdminAttentionItem[]
  sources: AdminAttentionSource[]
}

export type AdminOperationsStatus = 'healthy' | 'degraded' | 'unhealthy'

export interface AdminOperationsHealthSection {
  status: AdminOperationsStatus
  observed_at: string
  detail?: string
  [metric: string]: string | number | boolean | null | undefined
}

export interface AdminWorkerHealthComponent {
  worker_id: string
  kind: 'celery' | 'modal'
  status: AdminOperationsStatus
  last_seen: string
  age_seconds: number
  cpu_percent: number | null
  memory_percent: number | null
  memory_mb: number | null
  queues: string[]
  missing_metrics: boolean
  missing_queue_ownership: boolean
}

export interface AdminWorkerProviderLink {
  name: string
  console_url: string
}

export interface AdminWorkerHealth {
  status: AdminOperationsStatus
  observed_at: string
  last_check_at: string
  read_ok: boolean
  detail?: string | null
  stale_after_seconds: number
  ttl_seconds: number
  active_workers: number
  stale_workers: number
  missing_metrics: number
  components: AdminWorkerHealthComponent[]
  queue_ownership: Record<string, number>
  unowned_queues: string[]
  providers: AdminWorkerProviderLink[]
}

export interface AdminOperationsHealthResponse {
  generated_at: string
  status: AdminOperationsStatus
  sections: Record<string, AdminOperationsHealthSection>
  workers?: AdminWorkerHealth
}

export type AdminProviderStatusValue =
  | 'operational'
  | 'degraded'
  | 'outage'
  | 'maintenance'
  | 'unknown'

export interface AdminProviderIncident {
  title: string
  url: string
  status: string
  updated_at: string | null
}

export interface AdminProviderStatusEntry {
  key: string
  name: string
  status: AdminProviderStatusValue
  last_checked: string
  last_success: string | null
  source_url: string
  incidents: AdminProviderIncident[]
  scheduled_maintenances?: AdminProviderIncident[]
  detail?: string | null
}

export interface AdminProviderStatusResponse {
  generated_at: string
  cached: boolean
  providers: AdminProviderStatusEntry[]
}

export type AdminRateLimitWindow = 'minute' | 'hour'

export type AdminRateLimitStatus = 'ok' | 'partial' | 'unavailable'

export interface AdminRateLimitFreshness {
  available: boolean
  bucket_start: string
  bucket_end: string
  age_seconds: number
  ttl_seconds: number
  generated_at: string
}

export interface AdminRateLimitCategoryTotals {
  allowed: number
  blocked: number
}

export interface AdminRateLimitTotals {
  allowed: number
  blocked: number
  total: number
  rate_429: number
  http: AdminRateLimitCategoryTotals
  byok: AdminRateLimitCategoryTotals
}

export interface AdminRateLimitRouteRow {
  route_bucket: string
  category: 'http' | 'byok'
  allowed: number
  blocked: number
  total: number
  rate_429: number
}

export interface AdminRateLimitClientRow {
  client_hash: string
  blocked: number
  allowed: number
  total: number
}

export interface AdminRateLimitByokConfigured {
  calls: number
  window_seconds: number
  route_bucket: string
}

export interface AdminRateLimitByokObserved {
  allowed: number
  blocked: number
  total: number
  rate_429: number
}

export interface AdminRateLimitByok {
  configured: Record<string, AdminRateLimitByokConfigured>
  observed: Record<string, AdminRateLimitByokObserved> | null
  observed_available: boolean
}

export interface AdminRateLimitRecent429 {
  request_id: string
  log_url: string | null
}

export interface AdminRateLimitLogLinks {
  available: boolean
  configured: boolean
  detail?: string | null
}

export interface AdminRateLimitSuppression {
  applied: boolean
  reason: string | null
  minimum_cohort_size: number
  distinct_clients: number | null
  visible_clients: number
  max_top_clients: number
}

export interface AdminRateLimitGap {
  detected: boolean
  reason: string | null
  detail?: string | null
}

export interface AdminRateLimitDashboardResponse {
  generated_at: string
  window: AdminRateLimitWindow
  window_seconds: number
  bucket_start: string
  bucket_end: string
  status: AdminRateLimitStatus
  fail_open: boolean
  degraded: boolean
  degrade_reason?: string | null
  detail?: string | null
  partial: boolean
  gap: AdminRateLimitGap
  freshness: AdminRateLimitFreshness
  totals: AdminRateLimitTotals | null
  by_route: AdminRateLimitRouteRow[]
  top_clients: AdminRateLimitClientRow[]
  byok: AdminRateLimitByok
  recent_429: AdminRateLimitRecent429[]
  log_links: AdminRateLimitLogLinks
  allowed_route_buckets: string[]
  suppression: AdminRateLimitSuppression
  privacy?: Record<string, unknown>
  notes?: string[]
}

export type AdminRateLimitDashboard = AdminRateLimitDashboardResponse

export type AdminRateLimitReviewDecision = 'false_positive' | 'expected'

export interface AdminRateLimitReview {
  id: string
  action: string
  target_type: string
  target_id: string | null
  client_hash: string | null
  actor_user_id: string | null
  decision: AdminRateLimitReviewDecision | null
  route_bucket: string | null
  window: AdminRateLimitWindow | null
  bucket_start: string | null
  observed: boolean
  observed_client: boolean
  observed_route: boolean
  observation: string | null
  reason: string | null
  request_id: string | null
  advisory_only: boolean
  limiter_mutated: boolean
  created_at: string | null
}

export interface AdminRateLimitReviewList {
  items: AdminRateLimitReview[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  action: string
  advisory_only: boolean
  notes: string[]
}

export interface AdminRateLimitReviewInput {
  client_hash: string
  route_bucket: string
  window: AdminRateLimitWindow
  bucket_start: string
  decision: AdminRateLimitReviewDecision
  reason: string
  confirm: boolean
}

export interface AdminArtifactCountBytes {
  count: number
  bytes: number
}

export interface AdminArtifactKeySummary {
  key: string
  bytes: number
  last_modified: string | null
  age_seconds: number | null
}

export interface AdminArtifactManifestReport {
  total: AdminArtifactCountBytes
  states: Record<string, AdminArtifactCountBytes>
  age_buckets: Record<string, AdminArtifactCountBytes>
  references: {
    live_finalizations: number
    accepted_canonical_paths: number
    unaccepted_canonical_paths: number
    legal_hold_manifests: number
    legal_hold_compilations: number
  }
  oldest_created_at: string | null
  newest_created_at: string | null
}

export interface AdminArtifactStorageReport {
  status: 'ok' | 'refused'
  prefix: string
  complete: boolean
  pages_scanned: number
  next_cursor: string | null
  scanned: AdminArtifactCountBytes
  states: Record<string, AdminArtifactCountBytes>
  age_buckets: Record<string, AdminArtifactCountBytes>
  orphan_candidates: AdminArtifactCountBytes & { keys: AdminArtifactKeySummary[] }
  detail?: string
}

export interface AdminArtifactGrowthReport {
  basis: string
  added_24h: AdminArtifactCountBytes
  added_7d: AdminArtifactCountBytes
  added_30d: AdminArtifactCountBytes
  last_sweep_manifest_bytes: number | null
  change_since_last_sweep_bytes: number | null
  last_sweep_at: string | null
}

export interface AdminArtifactTelemetry {
  at?: string
  scanned?: number
  deleted?: number
  protected?: number
  failed?: number
  failed_keys?: string[]
  manifest_count?: number
  manifest_bytes?: number
  candidate_count?: number
  candidate_bytes?: number
  deleted_bytes?: number
  duration_ms?: number
  next_cursor_present?: boolean
  dry_run?: boolean
  skipped?: string
}

export interface AdminArtifactLifecycleReport {
  generated_at: string
  aggregate_only: boolean
  minimum_cohort_size: number
  suppression: {
    applied: boolean
    suppressed_groups: number
    aggregate_only: boolean
    minimum_cohort_size: number
    detail: string
  }
  grace_seconds: number
  manifests: AdminArtifactManifestReport
  storage: AdminArtifactStorageReport
  growth: AdminArtifactGrowthReport
  last_sweep: AdminArtifactTelemetry | null
  last_manual_cleanup: AdminArtifactTelemetry | null
  failed_deletions: {
    last_20_sweeps_failed: number
    failed_last_7d: number
    failed_keys: string[]
    events: Array<{ at?: string; failed: number; action: string }>
  }
  safety: {
    protects_referenced: boolean
    protects_unaccepted: boolean
    protects_legal_hold: boolean
    reads_object_contents: boolean
    scheduled_sweep_telemetry: boolean
  }
}

export interface AdminArtifactCleanupRequest {
  reason: string
  dry_run: boolean
  confirm?: true
  cursor?: string
  limit?: number
  min_age_hours?: number
}

export interface AdminArtifactCleanupResponse {
  dry_run: boolean
  generated_at: string
  scanned: AdminArtifactCountBytes
  candidates: AdminArtifactCountBytes & { keys: AdminArtifactKeySummary[] }
  would_delete: AdminArtifactCountBytes
  deleted: AdminArtifactCountBytes
  failed: AdminArtifactCountBytes & { keys: string[] }
  protected: Record<string, AdminArtifactCountBytes>
  next_cursor: string | null
  grace_seconds: number
  min_age_hours: number
  duration_ms?: number
  safety: {
    protects_referenced: boolean
    protects_unaccepted: boolean
    protects_legal_hold: boolean
    reads_object_contents: boolean
    database_bound: boolean
  }
}

export type AdminQueueStatus = 'healthy' | 'backlogged' | 'stale'

export type AdminRetentionDataClass =
  | 'pdfs'
  | 'job_finalizations'
  | 'analytics'
  | 'audit'
  | 'exports'

export interface AdminRetentionCounts {
  total: number
  older_than_policy: number
  eligible: number
  protected_active_jobs: number
  protected_legal_hold: number
  protected_immutable: number
  already_scrubbed: number
  recent: number
  inside_24h: number
  outside_24h: number
}

export interface AdminRetentionRun {
  id: string
  data_class: AdminRetentionDataClass
  mode: 'dry_run' | 'purge'
  status: 'running' | 'completed' | 'refused' | 'failed'
  dry_run: boolean
  retention_hours: number
  effective_hours: number
  cutoff_at: string
  started_at: string
  finished_at: string | null
  counts: {
    scanned: number
    eligible: number
    protected_active_jobs: number
    protected_legal_hold: number
    protected_immutable: number
    recent: number
  }
  affected: number
  would_affect: number
  limit: number
  has_more: boolean
  detail: Record<string, unknown>
  replayed: boolean
}

export interface AdminRetentionClass {
  data_class: AdminRetentionDataClass
  label: string
  description: string
  configured_hours: number
  effective_hours: number
  floor_hours: number
  schedule_hours: number
  enabled: boolean
  version: number
  purge_mode: 'delete' | 'scrub' | 'immutable'
  purge_supported: boolean
  policy_updated_at: string
  exceptions: string[]
  counts: AdminRetentionCounts
  boundary: {
    cutoff_at: string
    boundary_age_hours: number
    inside_24h: number
    outside_24h: number
  }
  next_run_at: string | null
  schedule_due: boolean
  last_run: AdminRetentionRun | null
}

export interface AdminRetentionOverview {
  generated_at: string
  aggregate_only: boolean
  per_user_breakdown: boolean
  minimum_cohort_size: number
  boundary_window_hours: number
  classes: AdminRetentionClass[]
}

export interface AdminRetentionPolicyUpdate {
  retention_hours: number
  schedule_hours: number
  enabled: boolean
  expected_version: number
  reason: string
  confirm: true
}

export interface AdminRetentionRunRequest {
  reason: string
  limit?: number
  idempotency_key?: string
}



export interface AdminQueueThroughputPoint {
  sampled_at: string
  depth: number
  oldest_age_seconds: number | null
  enqueue_rate_per_minute: number | null
  completion_rate_per_minute: number | null
}

export interface AdminQueueMetricsEntry {
  queue: string
  depth: number
  oldest_age_seconds: number | null
  enqueue_rate_per_minute: number | null
  completion_rate_per_minute: number | null
  sampled_at: string
  status: AdminQueueStatus
}

export interface AdminQueueMetricsResponse {
  generated_at: string
  queues: AdminQueueMetricsEntry[]
  throughput: Record<string, AdminQueueThroughputPoint[]>
}

export interface AdminDlqEntry {
  task_name: string
  task_id: string | null
  job_id: string | null
  retries: number | null
  max_retries: number | null
  exception_type: string | null
  error: string
  timestamp: number | null
  args: string | null
  kwargs: string | null
  retryable: boolean
  retry_kwargs?: Record<string, string | number>
}

export interface AdminDlqTask {
  task_name: string
  depth: number
  retryable_entries: number
}

export interface AdminDlqResponse {
  sampled_at: string
  entries: AdminDlqEntry[]
  tasks: AdminDlqTask[]
  total_tasks: number
  total_entries: number
}

export interface AdminDlqMutationResponse {
  success: boolean
  retried?: boolean
  resolved: boolean
  task_name: string
  task_id: string
}

export type AdminStuckJobAction = 'retry' | 'cancel' | 'fence'

export interface AdminStuckJobItem {
  job_id: string
  job_type: string
  owner: string | null
  owner_user_id: string | null
  owner_kind: 'user' | 'anonymous'
  resume_id: string | null
  queue: string
  status: string
  stage: string | null
  finalization_state: string | null
  compilation_status: string | null
  created_at: string | null
  updated_at: string | null
  age: string
  age_seconds: number
  heartbeat_age_seconds: number | null
  lease_expires_at: string | null
  lease_expired: boolean | null
  lease_active: boolean
  lease_state: 'none' | 'missing' | 'active' | 'expired'
  worker: string | null
  worker_epoch: number | null
  cancel_requested: boolean
  reason_code: string
  reason: string
  terminal: boolean
  retry_supported: boolean
  recommended_actions: AdminStuckJobAction[]
  source: 'finalization' | 'compilation' | 'finalization+compilation'
}

export interface AdminStuckJobList {
  generated_at: string
  min_age_minutes: number
  stale_after_seconds: number
  total: number
  truncated: boolean
  summary: {
    total: number
    queued: number
    processing: number
    stale: number
    oldest_age_seconds: number
    retry_supported: number
  }
  items: AdminStuckJobItem[]
}

export interface AdminStuckJobActionResponse {
  success: boolean
  action: AdminStuckJobAction
  job_id: string
  changed: boolean
  idempotent: boolean
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  reason: string | null
  audit_id: string | null
  new_job_id: string | null
  dispatch_status: string | null
}

export interface AdminAlert {
  id: string
  kind: string
  severity: 'critical' | 'high' | 'medium' | 'low'
  owner: string
  title: string
  dedupe_key: string
  payload: Record<string, unknown>
  runbook_url: string | null
  state: 'open' | 'acknowledged' | 'snoozed' | 'resolved'
  occurrence_count: number
  first_seen_at: string | null
  last_seen_at: string | null
  acknowledged_by: string | null
  acknowledged_at: string | null
  acknowledgement_note: string | null
  snoozed_by: string | null
  snoozed_at: string | null
  snooze_until: string | null
  resolved_at: string | null
  resolution: string | null
  created_at: string | null
  updated_at: string | null
}

export interface AdminAlertList {
  items: AdminAlert[]
  total: number
  limit: number
  offset: number
}

export type AdminIncidentSeverity = 'critical' | 'high' | 'medium' | 'low'
export type AdminIncidentStatus = 'open' | 'resolved'

export interface AdminIncidentRelatedAlert {
  id: string
  dedupe_key: string
  kind: string
  severity: AdminIncidentSeverity
  owner: string
  title: string
  state: 'open' | 'acknowledged' | 'snoozed' | 'resolved'
  occurrence_count: number
  last_seen_at: string | null
}

export interface AdminIncident {
  id: string
  status: AdminIncidentStatus
  severity: AdminIncidentSeverity
  title: string
  summary: string
  services: string[]
  owner: string
  links: string[]
  related_alert_keys: string[]
  related_alerts: AdminIncidentRelatedAlert[]
  deploy_sha: string | null
  deploy_url: string | null
  started_at: string
  ended_at: string | null
  duration_seconds: number | null
  created_by: string | null
  updated_by: string | null
  created_at: string | null
  updated_at: string | null
}

export interface AdminIncidentList {
  generated_at: string
  items: AdminIncident[]
  total: number
  limit: number
  offset: number
  active_count: number
  filters: {
    service: string[]
    severity: string | null
    status: string | null
    start_date: string | null
    end_date: string | null
  }
}

export interface AdminIncidentInput {
  title?: string
  summary: string
  severity: AdminIncidentSeverity
  services: string[]
  owner: string
  links?: string[]
  related_alert_keys?: string[]
  deploy_sha?: string | null
  deploy_url?: string | null
  started_at?: string | null
  reason?: string
}

export interface AdminIncidentUpdateInput {
  title?: string
  summary?: string
  severity?: AdminIncidentSeverity
  services?: string[]
  owner?: string
  links?: string[]
  related_alert_keys?: string[]
  deploy_sha?: string | null
  deploy_url?: string | null
  started_at?: string | null
  status?: AdminIncidentStatus | 'active'
  reason?: string
}

export interface AdminKpiTrendPoint {
  date: string
  value: number
}

export interface AdminKpiTrend {
  key: string
  label: string
  unit: 'count' | 'currency' | 'percent'
  current: number
  previous: number
  absolute_delta: number
  percent_delta: number | null
  baseline_zero: boolean
  sparkline: AdminKpiTrendPoint[]
}

export type AdminSavedViewScope =
  | 'analytics'
  | 'operations'
  | 'quality'
  | 'billing'
  | 'subscriptions'
  | 'email'
  | 'growth'
  | 'customers'

export type AdminSavedViewVisibility = 'all' | 'owned' | 'shared'

export interface AdminSavedViewSort {
  field: string
  direction: 'asc' | 'desc'
}

export interface AdminSavedView {
  id: string
  name: string
  scope: AdminSavedViewScope
  filters: Record<string, unknown>
  columns: string[]
  sort: AdminSavedViewSort | null
  range_days: number | null
  shared: boolean
  is_default: boolean
  is_owner: boolean
  version: number
  created_at: string | null
  updated_at: string | null
}

export interface AdminSavedViewList {
  items: AdminSavedView[]
  total: number
  limit: number
  offset: number
  scopes: AdminSavedViewScope[]
}

export interface AdminSavedViewInput {
  name: string
  scope: AdminSavedViewScope
  filters?: Record<string, unknown>
  columns?: string[]
  sort?: AdminSavedViewSort | null
  range_days?: number | null
  shared?: boolean
  is_default?: boolean
}

export interface AdminSavedViewUpdateInput {
  expected_version: number
  name?: string
  scope?: AdminSavedViewScope
  filters?: Record<string, unknown>
  columns?: string[]
  sort?: AdminSavedViewSort | null
  range_days?: number | null
  shared?: boolean
  is_default?: boolean
}

export interface AdminSavedViewScopeCatalogEntry {
  scope: AdminSavedViewScope
  filters: string[]
  columns: string[]
  sort_fields: string[]
}

export interface AdminSavedViewCatalog {
  schema_version: number
  scopes: AdminSavedViewScopeCatalogEntry[]
}

export interface AdminSegmentField {
  field: string
  label: string
  type: string
  operators: string[]
  values?: string[]
}

export interface AdminSegmentFieldsResponse {
  schema_version: number
  minimum_cohort: number
  max_conditions: number
  max_values: number
  fields: AdminSegmentField[]
  group_by: string[]
}

export interface AdminSegmentCondition {
  field: string
  operator: string
  value: unknown
}

export interface AdminSegmentDefinition {
  match: 'all' | 'any'
  conditions: AdminSegmentCondition[]
}

export interface AdminSegment {
  id: string
  name: string
  description: string | null
  definition: AdminSegmentDefinition
  condition_count: number
  match: 'all' | 'any'
  shared: boolean
  is_owner: boolean
  version: number
  created_at: string | null
  updated_at: string | null
}

export interface AdminSegmentList {
  items: AdminSegment[]
  total: number
  limit: number
  offset: number
}

export interface AdminSegmentInput {
  name: string
  description?: string | null
  definition: AdminSegmentDefinition
  shared?: boolean
}

export interface AdminSegmentUpdateInput {
  expected_version: number
  name?: string
  description?: string | null
  definition?: AdminSegmentDefinition
  shared?: boolean
}

export interface AdminSegmentPreviewGroup {
  value: string
  count: number
}

export interface AdminSegmentPreview {
  segment_id?: string
  segment_version?: number
  count: number | null
  suppressed: boolean
  minimum_cohort: number
  match: 'all' | 'any'
  condition_count: number
  group_by: string | null
  groups: AdminSegmentPreviewGroup[]
  suppressed_groups: number
  data_source: string
}

export interface AdminDailyMetricsFreshness {
  fresh: boolean
  source: 'rollup' | 'base_tables'
  last_refreshed_at: string | null
  age_seconds: number | null
  stale_after_seconds: number
  refresh_interval_seconds: number
  coverage_start: string | null
  coverage_end: string | null
  rollup_rows: number
  reason: 'fresh' | 'stale' | 'no_rollup' | 'insufficient_coverage'
  fallback_reason: string | null
}

export interface AdminDailyMetricsPoint {
  date: string
  new_users: number
  active_users: number
  compilations: number
  completed_compilations: number
  failed_compilations: number
  optimizations: number
  events: number
  gross_revenue_inr: number
  refunds_inr: number
  chargebacks_inr?: number
  revenue_inr: number
  payments_count: number
  refunds_count: number
  sparse: boolean
}

export interface AdminDailyMetricsTotals {
  new_users: number
  compilations: number
  completed_compilations: number
  failed_compilations: number
  optimizations: number
  events: number
  active_user_days: number
  peak_active_users: number
  payments_count: number
  refunds_count: number
  gross_revenue_inr: number
  refunds_inr: number
  chargebacks_inr?: number
  revenue_inr: number
  sparse_days: number
}

export interface AdminDailyMetricsResponse {
  days: number
  window: { start: string; end: string; timezone: string }
  source: 'rollup' | 'base_tables'
  freshness: AdminDailyMetricsFreshness
  rollup: {
    table: string
    refresh_interval_seconds: number
    stale_after_seconds: number
    default_refresh_days: number
    max_refresh_ms: number
  }
  minimum_cohort_users: number
  suppression: {
    minimum_users: number
    cohort_rows_returned: number
    rule: string
    sparse_days: number
  }
  series: AdminDailyMetricsPoint[]
  totals: AdminDailyMetricsTotals
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

export interface AdminAnalyticsCohort {
  include_test_accounts: boolean
  excluded_test_accounts: number
  filter: string
}

export interface AdminReleaseEvent {
  id: string
  commit_sha: string
  environment: string
  deployed_at: string
  release_label: string | null
  source: 'deploy_hook' | 'admin_manual'
  idempotency_key: string
  recorded_at: string
}

export interface AdminReleaseWindow {
  start: string
  end: string
  timezone: 'UTC'
}

export interface AdminReleasesResponse {
  days: number
  window: AdminReleaseWindow
  events: AdminReleaseEvent[]
  count: number
  empty: boolean
  empty_state: { code: string; message: string } | null
  read_only: boolean
  generated_at: string
}

export interface AdminReleaseCreateInput {
  commit_sha: string
  environment: 'production'
  deployed_at: string
  release_label?: string | null
  idempotency_key?: string
  reason: string
}

export interface AdminAnalyticsOverviewResponse {
  period_days: number
  system: {
    period_days: number
    total_users: number
    new_users: number
    total_compilations: number
    successful_compilations: number
    success_rate: number
    total_optimizations: number
    active_subscriptions: number
    total_revenue_inr: number
    chargebacks_inr?: number
    chargebacks_count?: number
    trial_users: number
    conversion_rate: number
    paid_conversions?: number
    comped_subscriptions?: number
    trial_conversions?: number
    eligible_trials?: number
    trial_conversion_rate?: number
    new_users_per_trial_device?: number
    cohort?: AdminAnalyticsCohort
    definitions?: Record<string, string>
    real_time_metrics: Record<string, unknown>
  }
  conversion_funnel: {
    period_days: number
    funnel_steps: Record<string, number>
    conversion_rates: Record<string, number>
    paid_conversions?: number
    comped_subscriptions?: number
    paid_basis?: string
    cohort?: AdminAnalyticsCohort
  }
  timeseries: AdminAnalyticsTimeseriesPoint[]
  top_features: AdminFeatureUsage[]
  recent_events: AdminRecentEvent[]
  operations: AdminOperationsSummary
  kpi_trends: AdminKpiTrend[]
  metrics_freshness?: AdminDailyMetricsFreshness
  generated_at: string
}

export interface AdminCompileLatencyBucket {
  value: string
  label: string
  samples: number
  p50_seconds: number | null
  p95_seconds: number | null
  p99_seconds: number | null
  mean_seconds: number | null
  max_seconds: number | null
  sparse: boolean
  sample_status: 'ok' | 'insufficient_samples'
}

export interface AdminCompileLatencySlowestBucket extends AdminCompileLatencyBucket {
  dimension: 'plan' | 'compiler' | 'template'
}

export interface AdminCompileLatencyResponse {
  days: number
  window: { start: string; end: string }
  filters: { plan: string | null; compiler: string | null; template: string | null }
  duration_unit: 'seconds'
  sparse_threshold: number
  slowest_limit: number
  overall: Omit<AdminCompileLatencyBucket, 'value' | 'label'>
  by_plan: AdminCompileLatencyBucket[]
  by_compiler: AdminCompileLatencyBucket[]
  by_template: AdminCompileLatencyBucket[]
  slowest: AdminCompileLatencySlowestBucket[]
  missing_dimensions: { plan: number; compiler: number; template: number }
  totals: {
    completed_compilations: number
    timed_compilations: number
    missing_dimension_fields: number
  }
  generated_at: string
}

export interface AdminAiLatencyRetrySummary {
  attempts: number
  runs: number
  successes: number
  errors: number
  timeouts: number
  cancelled: number
  retried_attempts: number
  first_attempt_successes: number
  retry_rate_pct: number
  success_rate_pct: number
  error_rate_pct: number
  timeout_rate_pct: number
  failure_rate_pct: number
  first_attempt_success_rate_pct: number
  latency_samples: number
  p50_ms: number | null
  p95_ms: number | null
  p99_ms: number | null
  mean_ms: number | null
  max_ms: number | null
  sparse: boolean
  sample_status: 'ok' | 'insufficient_samples'
}

export interface AdminAiLatencyRetryBucket extends AdminAiLatencyRetrySummary {
  dimension: 'provider' | 'model' | 'feature' | 'plan'
  value: string
  label: string
  provider?: string
  model?: string
}

export interface AdminAiLatencyRetryDimensionCardinality {
  groups: number
  returned_groups: number
  returned_attempts: number
  truncated_groups: number
  truncated_attempts: number
  truncated: boolean
  max_groups: number
}

export interface AdminAiLatencyRetryResponse {
  days: number
  window: { start: string; end: string }
  filters: {
    plan: string | null
    feature: string | null
    provider: string | null
    model: string | null
  }
  duration_unit: 'milliseconds'
  sparse_threshold: number
  max_groups: number
  overall: AdminAiLatencyRetrySummary
  by_provider: AdminAiLatencyRetryBucket[]
  by_model: AdminAiLatencyRetryBucket[]
  by_feature: AdminAiLatencyRetryBucket[]
  by_plan: AdminAiLatencyRetryBucket[]
  retry_reasons: Array<{
    reason: string
    label: string
    attempts: number
    runs: number
    share_pct: number
  }>
  statuses: Array<{
    status: string
    attempts: number
    runs: number
    share_pct: number
  }>
  missing_dimensions: { provider: number; model: number; feature: number; plan: number }
  cardinality: Record<
    'provider' | 'model' | 'feature' | 'plan',
    AdminAiLatencyRetryDimensionCardinality
  >
  totals: {
    attempts: number
    runs: number
    latency_samples: number
    retried_attempts: number
    errors: number
    timeouts: number
    successes: number
  }
  reconciliation: {
    total_attempts: number
    dimension_attempts: Record<'provider' | 'model' | 'feature' | 'plan', number>
    dimension_reconciled: Record<'provider' | 'model' | 'feature' | 'plan', boolean>
    retry_reason_attempts: number
    retried_attempts: number
    retry_reasons_reconcile: boolean
    status_attempts: number
    statuses_reconcile: boolean
    all_dimensions_reconcile: boolean
    note: string
  }
  suppression: {
    minimum_group_size: number
    user_dimension_included: boolean
    user_suppression_applicable: boolean
    suppressed_groups: number
    rule: string
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    per_row_records: boolean
    content_fields_read: string[]
    fields_excluded: string[]
  }
  generated_at: string
}

export interface AdminAiFallbacksSummary {
  attempts: number
  runs: number
  successes: number
  errors: number
  timeouts: number
  cancelled: number
  attributed_attempts: number
  legacy_unattributed_attempts: number
  fallback_attempts: number
  attributed_fallback_attempts: number
  fallback_rate: number
  fallback_rate_pct: number
  success_rate: number
  success_rate_pct: number
  error_rate: number
  error_rate_pct: number
  timeout_rate: number
  timeout_rate_pct: number
  failure_rate: number
  failure_rate_pct: number
  sparse: boolean
  sample_status: 'ok' | 'insufficient_samples'
}

export interface AdminAiFallbacksBucket extends AdminAiFallbacksSummary {
  dimension: 'provider' | 'model' | 'feature' | 'requested_model' | 'route'
  value: string
  label: string
  provider?: string
  model?: string
  requested_provider?: string
  route_kind?: 'legacy_unattributed' | 'direct' | 'provider_fallback'
}

export interface AdminAiFallbacksResponse {
  days: number
  window: { start: string; end: string }
  filters: {
    plan: string | null
    feature: string | null
    provider: string | null
    model: string | null
  }
  duration_unit: 'milliseconds'
  sparse_threshold: number
  max_groups: number
  overall: AdminAiFallbacksSummary & { legacy_unattributed?: number }
  by_provider: AdminAiFallbacksBucket[]
  by_model: AdminAiFallbacksBucket[]
  by_feature: AdminAiFallbacksBucket[]
  by_requested_model: AdminAiFallbacksBucket[]
  by_route: AdminAiFallbacksBucket[]
  fallback_reasons: Array<{
    reason: string
    label: string
    attempts: number
    runs: number
    share_pct: number
    share_of_attempts_pct?: number
  }>
  missing_dimensions: {
    provider: number
    model: number
    feature: number
    plan: number
    requested_provider: number
    requested_model: number
    legacy_unattributed: number
  }
  cardinality: Record<
    'provider' | 'model' | 'feature' | 'requested_model' | 'route',
    AdminAiLatencyRetryDimensionCardinality
  >
  totals: {
    attempts: number
    runs: number
    attributed_attempts: number
    legacy_unattributed_attempts: number
    fallback_attempts: number
    attributed_fallback_attempts: number
    successes: number
    errors: number
    timeouts: number
    cancelled: number
  }
  reconciliation: {
    total_attempts: number
    attributed_attempts: number
    legacy_unattributed_attempts: number
    attributed_reconcile: boolean
    fallback_attempts: number
    attributed_fallback_attempts: number
    fallback_reason_attempts: number
    fallback_reasons_reconcile: boolean
    dimension_attempts: Record<string, number>
    dimension_reconciled: Record<string, boolean>
    all_dimensions_reconcile: boolean
    note: string
  }
  suppression: {
    minimum_group_size: number
    user_dimension_included: boolean
    user_suppression_applicable: boolean
    suppressed_groups: number
    rule: string
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    per_row_records: boolean
    content_fields_read: string[]
    fields_excluded: string[]
  }
  alert: {
    kind: string
    signal: string
    owner: string
    dedupe_key: string
    threshold_pct: number
    min_attempts: number
    window_hours: number
    schedule_minutes: number
    uses_existing_alert_schedule: boolean
    auto_disable: boolean
    auto_disable_providers: boolean
  }
  alert_metadata: {
    kind: string
    signal: string
    owner: string
    dedupe_key: string
    threshold_pct: number
    min_attempts: number
    window_hours: number
    schedule_minutes: number
    uses_existing_alert_schedule: boolean
    auto_disable: boolean
    auto_disable_providers: boolean
  }
  generated_at: string
}

export interface AdminAiPromptVersionSummary {
  attempts: number
  volume: number
  runs: number
  successes: number
  errors: number
  timeouts: number
  cancelled: number
  success_rate: number
  success_rate_pct: number
  error_rate: number
  error_rate_pct: number
  timeout_rate: number
  timeout_rate_pct: number
  failure_rate: number
  failure_rate_pct: number
  latency_samples: number
  p50_ms: number | null
  p95_ms: number | null
  mean_ms: number | null
  input_tokens: number
  output_tokens: number
  tokens: number
  cost_usd: number
  recorded_cost_usd: number
  estimated_cost_usd: number
  recorded_cost_attempts: number
  estimated_cost_attempts: number
  unknown_pricing_attempts: number
  estimated: boolean
  unknown_pricing: boolean
  pricing_status: string
  sparse: boolean
  sample_status: 'ok' | 'insufficient_samples'
  prompt_id?: string
  prompt_version?: string
  found?: boolean
}

export interface AdminAiPromptVersionRollup extends AdminAiPromptVersionSummary {
  prompt_id: string
  prompt_version: string
}

export interface AdminAiPromptVersionComparison {
  version_a: string
  version_b: string
  a: AdminAiPromptVersionSummary
  b: AdminAiPromptVersionSummary
  deltas: Record<string, number | null>
  comparable: boolean
}

export interface AdminAiPromptVersionsResponse {
  days: number
  window: { start: string; end: string }
  filters: {
    prompt_id: string | null
    version: string | null
    feature: string | null
    provider: string | null
    model: string | null
    plan: string | null
    version_a: string | null
    version_b: string | null
  }
  duration_unit: 'milliseconds'
  sparse_threshold: number
  overall: AdminAiPromptVersionSummary
  by_version: AdminAiPromptVersionRollup[]
  versions: AdminAiPromptVersionRollup[]
  prompt_ids: string[]
  ab_comparison: AdminAiPromptVersionComparison | null
  comparison: AdminAiPromptVersionComparison | null
  missing_versions: {
    prompt_id: number
    prompt_version: number
    total: number
    unknown_bucket_attempts: number
    has_unknown_bucket: boolean
    unknown_bucket: { prompt_id: string; prompt_version: string }
  }
  totals: {
    attempts: number
    versions: number
    missing_version_attempts: number
    tokens: number
    cost_usd: number
    unknown_pricing_attempts: number
  }
  reconciliation: {
    total_attempts: number
    version_attempts: number
    versions_reconcile: boolean
    latency_samples: number
    overall_latency_samples: number
    latency_samples_reconcile: boolean
    missing_versions: number
    unknown_bucket_attempts: number
    sparse_groups: number
    note: string
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    per_row_records: boolean
    prompt_text_stored: boolean
    content_fields_read: string[]
    fields_excluded: string[]
  }
  generated_at: string
}

export type AdminCompileErrorClassKey =
  | 'syntax'
  | 'missing_package'
  | 'timeout'
  | 'engine'
  | 'storage'
  | 'pdf_limit'
  | 'unknown'

export interface AdminCompileErrorTemplate {
  template_id: string
  template_name: string | null
  count: number
  latest_at: string | null
  href: string
  sparse: boolean
}

export interface AdminCompileErrorBucket {
  error_class: AdminCompileErrorClassKey
  label: string
  count: number
  share: number
  latest_at: string | null
  affected_templates: AdminCompileErrorTemplate[]
  unattributed_templates: number
  sparse: boolean
}

export interface AdminCompileErrorTrendPoint {
  date: string
  failed_compilations: number
  by_class: Partial<Record<AdminCompileErrorClassKey, number>>
}

export interface AdminCompileErrorsResponse {
  days: number
  window: { start: string; end: string }
  filters: {
    plan: string | null
    compiler: string | null
    template: string | null
    error_class: AdminCompileErrorClassKey | null
  }
  classes: Array<{
    error_class: AdminCompileErrorClassKey
    label: string
    count: number
    share: number
    sparse: boolean
  }>
  top_errors: AdminCompileErrorBucket[]
  trend: AdminCompileErrorTrendPoint[]
  totals: {
    failed_compilations: number
    classified_compilations: number
    unknown_compilations: number
    class_total: number
    reconciled: boolean
    classes_with_errors: number
    templates_with_errors: number
  }
  suppression: {
    minimum_sample_size: number
    user_dimension_included: false
    detail: string
  }
  generated_at: string
}

export interface AdminErrorGroup {
  id: string
  source: 'frontend' | 'backend'
  route: string
  release: string
  error_class: string
  occurrence_count: number
  window_events: number
  window_started_at: string | null
  first_seen_at: string | null
  last_seen_at: string | null
  last_alerted_at: string | null
  alert_count: number
}

export interface AdminErrorFeedResponse {
  generated_at: string
  days: number
  window: { start: string; end: string }
  filters: {
    source: 'frontend' | 'backend' | null
    route: string | null
    error_class: string | null
  }
  threshold: {
    occurrences: number
    window_minutes: number
    cooldown_minutes: number
  }
  groups: AdminErrorGroup[]
  totals: {
    events: number
    groups: number
    visible_groups: number
    routes: number
    releases: number
    suppressed_groups: number
    suppressed_events: number
  }
  suppression: {
    minimum_cohort_size: number
    user_dimension_included: false
    messages_included: false
  }
  delivery: {
    configured: boolean
    channels: string[]
  }
  runbook_url: string
}

export interface AdminErrorAlertEvaluation {
  dry_run: boolean
  threshold: {
    occurrences: number
    window_minutes: number
    cooldown_minutes: number
  }
  candidate_count: number
  selected_count: number
  skipped_cooldown: number
  delivery_configured: boolean
  runbook_url: string
  alerts: Array<{
    kind: 'error_threshold'
    source: 'frontend' | 'backend'
    route: string
    release: string
    error_class: string
    window_events: number
    total_events: number
    threshold: number
    window_minutes: number
    first_seen_at: string | null
    last_seen_at: string | null
    environment: string
    runbook_url: string
  }>
  delivery: {
    attempted: boolean
    delivered: boolean
    channels: Array<{ channel: string; status: string }>
  }
  alerted: number
}

export interface AdminDocumentComplexityBucket {
  bucket: string
  lower_bound: number | null
  upper_bound: number | null
  count: number
  pct: number
}

export interface AdminDocumentComplexityPageSummary {
  samples: number
  missing: number
  mean: number | null
  p50: number | null
  p90: number | null
  p95: number | null
  p99: number | null
  max: number | null
  buckets: AdminDocumentComplexityBucket[]
}

export interface AdminDocumentComplexitySectionSummary {
  samples: number
  missing: number
  mean: number | null
  p50: number | null
  p90: number | null
  p95: number | null
  p99: number | null
  max: number | null
  buckets: AdminDocumentComplexityBucket[]
}

export interface AdminDocumentComplexityLatencySummary {
  samples: number
  missing: number
  mean_seconds: number | null
  p50_seconds: number | null
  p95_seconds: number | null
  p99_seconds: number | null
  max_seconds: number | null
  buckets: AdminDocumentComplexityBucket[]
}

export interface AdminDocumentComplexityFailureClass {
  error_class: AdminCompileErrorClassKey
  label: string
  count: number
  share: number
  sparse: boolean
}

export interface AdminDocumentComplexityFailureSummary {
  failed_compilations: number
  class_total: number
  reconciled: boolean
  classes: AdminDocumentComplexityFailureClass[]
}

export interface AdminDocumentComplexityOverflowThreshold {
  pages: number
  label: string
  count: number
  share: number
}

export interface AdminDocumentComplexityOverflowSummary {
  page_samples: number
  max_pages: number | null
  thresholds: AdminDocumentComplexityOverflowThreshold[]
  pdf_limit_failures: number
}

export interface AdminDocumentComplexitySegment {
  dimension: 'plan' | 'compiler' | 'template'
  value: string
  label: string
  users: number
  compilations: number
  completed_compilations: number
  failed_compilations: number
  other_compilations: number
  page_count: AdminDocumentComplexityPageSummary
  sections: AdminDocumentComplexitySectionSummary
  latency: AdminDocumentComplexityLatencySummary
  failure_classes: AdminDocumentComplexityFailureSummary
  overflow: AdminDocumentComplexityOverflowSummary
  sparse: boolean
}

export interface AdminDocumentComplexityResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  presets: number[]
  window: { start: string; end: string }
  timezone: string
  filters: {
    plan: string | null
    compiler: string | null
    template: string | null
  }
  minimum_users: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    rule: string
    filtered_suppressed: boolean
    hidden_by_dimension: { plan: number; compiler: number; template: number }
    by_dimension: { plan: number; compiler: number; template: number }
  }
  totals: {
    compilations: number
    completed_compilations: number
    failed_compilations: number
    other_compilations: number
    distinct_users: number
    page_count_samples: number
    page_count_missing: number
    section_count_samples: number
    section_count_missing: number
    latency_samples: number
    latency_missing: number
  }
  page_count: AdminDocumentComplexityPageSummary
  sections: AdminDocumentComplexitySectionSummary
  latency: AdminDocumentComplexityLatencySummary
  failure_classes: AdminDocumentComplexityFailureSummary
  overflow: AdminDocumentComplexityOverflowSummary
  by_plan: AdminDocumentComplexitySegment[]
  by_compiler: AdminDocumentComplexitySegment[]
  by_template: AdminDocumentComplexitySegment[]
  segmentation: {
    dimensions: Array<'plan' | 'compiler' | 'template'>
    maximum_segment_rows: number
    omitted_by_dimension: { plan: number; compiler: number; template: number }
  }
  missing_dimensions: { plan: number; compiler: number; template: number }
  reconciliation: {
    source_rows: number
    authenticated_compilations: number
    completed_compilations: number
    failed_compilations: number
    other_compilations: number
    reconciled: boolean
    anonymous_excluded: number
    failure_classes_reconciled: boolean
    hidden_by_suppression: boolean
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

export interface AdminAccessReviewAccount {
  user_id: string
  email_masked: string | null
  name_masked: string | null
  role: 'admin' | 'legal' | 'support'
  two_factor_enabled: boolean
  passkey_count: number
  strong_auth: boolean
  missing_two_factor: boolean
  missing_strong_auth: boolean
  last_login_at: string | null
  last_activity_at: string | null
  last_session_expires_at: string | null
  session_count: number
  active_sessions: number
  account_age_days: number | null
  stale: boolean
  never_used: boolean
  flags: string[]
}

export interface AdminAccessReviewFlag {
  code: string
  label: string
  severity: 'high' | 'medium' | 'low'
  count: number
  account_ids: string[]
  truncated: boolean
}

export interface AdminAccessReviewSummary {
  total: number
  admins: number
  legal: number
  support: number
  two_factor_enabled: number
  without_two_factor: number
  admins_without_2fa: number
  legal_without_2fa: number
  support_without_2fa: number
  strong_auth_enabled: number
  without_strong_auth: number
  admins_without_strong_auth: number
  legal_without_strong_auth?: number
  support_without_strong_auth?: number
  stale: number
  stale_admins: number
  stale_legal: number
  stale_support: number
  never_used: number
  never_used_admins: number
  never_used_legal: number
  never_used_support: number
  active_sessions: number
  flagged: number
  two_factor_coverage_pct: number
  strong_auth_coverage_pct: number
}

export type AdminAccessReviewDecision = 'attested' | 'follow_up_required'

export interface AdminAccessReviewAttestation {
  audit_id: string
  quarter: string | null
  decision: AdminAccessReviewDecision | null
  note: string | null
  attested_at: string | null
  attested_by_user_id: string | null
  attested_by_email_masked: string | null
  roster_size: number | null
  admins: number | null
  legal?: number | null
  support: number | null
  admins_without_2fa: number | null
  legal_without_2fa?: number | null
  support_without_2fa: number | null
  stale: number | null
  never_used: number | null
  active_sessions: number | null
  snapshot_hash: string | null
  automatic_demotion: boolean
}

export interface AdminAccessReviewAttestationState {
  quarter: string
  required: boolean
  current: boolean
  latest: AdminAccessReviewAttestation | null
  roster_changed_since_attestation: boolean
  history: AdminAccessReviewAttestation[]
}

export interface AdminAccessReviewResponse {
  quarter: string
  quarter_bounds: { start: string; end: string; timezone: 'UTC' }
  generated_at: string
  stale_after_days: number
  review_policy: {
    read_only: boolean
    automatic_demotion: boolean
    quarterly_attestation: boolean
    requires_confirmation: boolean
    requires_reason: boolean
    minimum_note_length: number
    role_change_detection: string
    attestation_store: string
    attestation_retention: string
  }
  summary: AdminAccessReviewSummary
  flags: AdminAccessReviewFlag[]
  accounts: AdminAccessReviewAccount[]
  snapshot_hash: string
  attestation: AdminAccessReviewAttestationState
  privacy: {
    admin_only: boolean
    read_only: boolean
    scope: string
    minimum_user_suppression: boolean
    suppression_exception: string
    per_user_histories: boolean
    fields_read: string[]
    fields_excluded: string[]
  }
  notes: string[]
}

export interface AdminAccessReviewAttestRequest {
  quarter: string
  expected_snapshot_hash: string
  expected_accounts: Array<{ user_id: string; role: 'admin' | 'legal' | 'support' }>
  decision: AdminAccessReviewDecision
  note: string
  confirm: boolean
  idempotency_key?: string
}

export interface AdminAccessReviewAttestResponse {
  quarter: string
  duplicate: boolean
  automatic_demotion: boolean
  attestation: AdminAccessReviewAttestation
}

export interface AdminTemplatePerformanceRow {
  rank: number
  template_id: string
  template_name: string | null
  category: string | null
  deleted: boolean
  active: boolean
  users: number
  views: number
  selects: number
  uses: number
  exports: number
  usage_events: number
  compile_success: number
  compile_failed: number
  compile_attempts: number
  success_rate: number
  failure_rate: number
  p50_compile_seconds: number | null
  p95_compile_seconds: number | null
  latency_samples: number
  latency_sparse: boolean
  regression: boolean
  regression_reason: string | null
  recent_failure_rate: number | null
  previous_failure_rate: number | null
  last_used_at: string | null
}

export interface AdminTemplatePerformanceTrendPoint {
  date: string
  views: number
  selects: number
  uses: number
  exports: number
  compile_success: number
  compile_failed: number
}

export interface AdminTemplatePerformanceResponse {
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    template: string | null
    timezone: 'UTC'
  }
  minimum_users: number
  candidate_templates: number
  suppressed: boolean
  suppressed_templates: number
  ranking: AdminTemplatePerformanceRow[]
  trend: AdminTemplatePerformanceTrendPoint[]
  totals: {
    templates: number
    suppressed_templates: number
    views: number
    selects: number
    uses: number
    exports: number
    usage_events: number
    compile_success: number
    compile_failed: number
    compile_attempts: number
    failure_rate: number
    latency_samples: number
    regressions: number
  }
  reconciliation: {
    source: 'compilations'
    attributed_compile_success: number
    attributed_compile_failed: number
    ranked_compile_success: number
    ranked_compile_failed: number
    suppressed_compile_success: number
    suppressed_compile_failed: number
    unattributed_compile_success: number
    unattributed_compile_failed: number
    compilation_success: number
    compilation_failed: number
    reconciled: boolean
  }
  generated_at: string
}

export type AdminTemplateHealthStatus = 'pass' | 'fail' | 'unknown'

export interface AdminTemplateHealthEvidence {
  ci_url: string
  log_url: string | null
  commit_url: string | null
  runbook_url: string
}

export interface AdminTemplateHealthRow {
  template_id: string
  template_name: string
  category: string
  active: boolean
  template_url: string
  status: AdminTemplateHealthStatus
  recorded_status: AdminTemplateHealthStatus | null
  stale: boolean
  status_reason: string
  status_detail: string | null
  error_class: string | null
  visual_test: AdminTemplateHealthStatus
  commit_sha: string | null
  ci_run_id: string | null
  source: string | null
  evidence_present: boolean
  last_verified_at: string | null
  evidence: AdminTemplateHealthEvidence
  recent_compile_success: number
  recent_compile_failed: number
  recent_compile_samples: number
  recent_failure_rate: number
  last_compile_at: string | null
}

export interface AdminTemplateHealthResponse {
  timezone: 'UTC'
  stale_after_hours: number
  recent_compile_days: number
  minimum_compile_samples: number
  filters: {
    status: AdminTemplateHealthStatus | null
    template: string | null
    include_inactive: boolean
  }
  summary: {
    templates: number
    pass: number
    fail: number
    unknown: number
    stale: number
    without_evidence: number
  }
  templates: AdminTemplateHealthRow[]
  evidence_contract: {
    ci_workflow_url: string
    runbook_url: string
    repository: string
  }
  generated_at: string
}

export interface AdminTemplateHealthRetryResponse {
  id: string
  template_id: string
  status: AdminTemplateHealthStatus
  error_class: string | null
  visual_test: AdminTemplateHealthStatus
  commit_sha: string | null
  ci_run_id: string | null
  source: string
  assets_present: boolean | null
  compile_samples: number | null
  compile_failures: number | null
  status_detail: string | null
  checked_at: string | null
  evidence: AdminTemplateHealthEvidence
  duplicate: boolean
}

export interface AdminContentLibraryRow {
  rank: number
  snippet_id: string
  title: string | null
  category: string | null
  is_official: boolean
  deleted: boolean
  deleted_at: string | null
  created_at: string | null
  age_days: number
  users: number
  active_users: number
  installers: number
  inserts: number
  uses: number
  upvotes: number
  upvote_ratio: number
  lifetime_installs: number
  lifetime_upvotes: number
  last_used_at: string | null
  active: boolean
  stale: boolean
  unused: boolean
}

export interface AdminContentLibraryMacroSummary {
  total_macros: number
  script_macros: number
  recorded_macros: number
  owners: number
  created_in_range: number
  updated_in_range: number
  used_macros: number
  use_events: number
  active_owners: number
  unused_macros: number
  stale_macros: number
  last_used_at: string | null
}

export type AdminContentLibraryStatus = 'all' | 'active' | 'stale' | 'unused' | 'deleted'

export interface AdminContentLibraryResponse {
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    category: string[] | null
    status: AdminContentLibraryStatus
    official: boolean | null
    snippet: string | null
    timezone: 'UTC'
  }
  minimum_users: number
  stale_after_days: number
  candidate_snippets: number
  suppressed: boolean
  suppressed_snippets: number
  ranking: AdminContentLibraryRow[]
  macro_summary: AdminContentLibraryMacroSummary | null
  macro_suppressed: boolean
  totals: {
    snippets: number
    suppressed_snippets: number
    installs: number
    uses: number
    upvotes: number
    lifetime_installs: number
    lifetime_upvotes: number
    active_snippets: number
    stale_snippets: number
    unused_snippets: number
    deleted_snippets: number
    official_snippets: number
    upvote_ratio: number
  }
  reconciliation: {
    source: string
    candidate_snippets: number
    visible_snippets: number
    suppressed_snippets: number
    source_installs: number
    visible_installs: number
    suppressed_installs: number
    source_uses: number
    visible_uses: number
    suppressed_uses: number
    source_upvotes: number
    visible_upvotes: number
    suppressed_upvotes: number
    counter_installs: number
    lifetime_install_rows: number
    counter_upvotes: number
    lifetime_upvote_rows: number
    counter_install_drift: number
    counter_upvote_drift: number
    reconciled: boolean
    macro_source: string
    macro_values_suppressed: boolean
  }
  definitions: Record<string, string>
  generated_at: string
}

export type AdminChangelogEntryState = 'visible' | 'suppressed' | 'no_activity'

export type AdminChangelogFeatureStatus = 'instrumented' | 'not_instrumented' | 'not_mapped'

export interface AdminChangelogFeatureAdoption {
  status: AdminChangelogFeatureStatus
  adopted_visitors: number | null
  adoption_rate: number | null
  suppressed: boolean
  reason: string | null
}

export interface AdminChangelogEntryRow {
  entry_id: string
  title: string
  release_date: string
  feature_keys: string[]
  feature_labels: string[]
  state: AdminChangelogEntryState
  suppressed: boolean
  suppression_reason: string | null
  views: number | null
  unique_visitors: number | null
  clicks: number | null
  unique_clickers: number | null
  click_through_rate: number | null
  last_event_at: string | null
  feature_adoption: AdminChangelogFeatureAdoption
}

export interface AdminChangelogAdoptionResponse {
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    include_internal: boolean
    timezone: 'UTC'
  }
  cohort: {
    include_test_accounts: boolean
    excluded_test_accounts: number
    filter: string
  }
  minimum_cohort_size: number
  minimum_users: number
  suppressed: boolean
  suppressed_entries: number
  entries: AdminChangelogEntryRow[]
  totals: {
    entries: number
    reported_entries: number
    suppressed_entries: number
    no_activity_entries: number
    views: number
    clicks: number
  }
  reconciliation: {
    source: string
    actions: string[]
    candidate_entries: number
    reported_entries: number
    suppressed_entries: number
    reported_views: number
    reported_clicks: number
    unmatched_views: number
    unmatched_clicks: number
  }
  definitions: Record<string, string>
  privacy: {
    aggregate_only: boolean
    pii_returned: boolean
    stored_event_fields: string[]
    stores_network_metadata: boolean
    stores_browser_agent: boolean
    stores_free_form_text: boolean
  }
  generated_at: string
}

export interface AdminReferralFunnelStage {
  key: string
  label: string
  count: number | null
}

export interface AdminReferralFunnel {
  captured: number | null
  qualified: number | null
  paid: number | null
  currently_qualified: number | null
  reversed: number | null
  qualified_conversion_pct: number | null
  paid_conversion_pct: number | null
  paid_conversion_rate: number | null
  reversal_pct: number | null
  suppressed: boolean
  stages: AdminReferralFunnelStage[]
}

export interface AdminReferralRewardStatusRow {
  status: string
  label: string
  rewards: number
  value_days: number
  suppressed: boolean
}

export interface AdminReferralRewardSummary {
  statuses: AdminReferralRewardStatusRow[]
  total_rewards: number | null
  total_value_days: number | null
  issued: number | null
  pending: number | null
  reversed: number | null
  unavailable: number | null
  issued_value_days: number | null
  pending_value_days: number | null
  reversed_value_days: number | null
  payout_status: string
  payout_basis: string
  suppressed_statuses: number
  suppressed: boolean
}

export interface AdminReferralRejectionReason {
  reason: string
  label: string
  count: number
  suppressed: boolean
}

export interface AdminReferralRejectionReasons {
  items: AdminReferralRejectionReason[]
  suppressed_reasons: number
  suppressed: boolean
  basis: string
}

export interface AdminReferralQualifyBucket {
  key: string
  label: string
  count: number
  suppressed: boolean
}

export interface AdminReferralTimeToQualify {
  basis: string
  sample_size: number | null
  average_hours: number | null
  median_hours: number | null
  p90_hours: number | null
  average_days: number | null
  median_days: number | null
  p90_days: number | null
  buckets: AdminReferralQualifyBucket[]
  suppressed_buckets?: number
  suppressed: boolean
}

export interface AdminReferralFraudSignal {
  key: string
  label: string
  priority: string
  threshold: string
  referrers: number
  captured: number
  qualified: number
  reversed: number
  refunded: number
  suppressed: boolean
}

export interface AdminReferralFraudQueueItem {
  signal: string
  label: string
  priority: string
  referrers: number
  recommended_action: string
  automatic_action: boolean
}

export interface AdminReferralFraudReview {
  method: string
  signals: AdminReferralFraudSignal[]
  queue: AdminReferralFraudQueueItem[]
  signal_count: number | null
  suppressed_signals: number
  may_overlap: boolean
  manual_review_required: boolean
  automatic_payout: boolean
  automatic_punishment: boolean
  suppressed: boolean
}

export interface AdminReferralPlanRow {
  plan: string
  captured: number
  qualified: number
  paid: number
  reversed: number
  rewards: number
  paid_conversion_pct: number
}

export interface AdminReferralSummaryResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    timezone: 'UTC'
  }
  minimum_users: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    applied: boolean
    distinct_referred_users: number | null
    suppressed_groups: number
    rule: string
  }
  funnel: AdminReferralFunnel
  reward_summary: AdminReferralRewardSummary
  rejection_reasons: AdminReferralRejectionReasons
  time_to_qualify: AdminReferralTimeToQualify
  fraud_review: AdminReferralFraudReview
  by_plan: AdminReferralPlanRow[]
  activity: {
    captured_in_range: number | null
    qualified_in_range: number | null
    reversed_in_range: number | null
    rewards_issued_in_range: number | null
    rewards_reversed_in_range: number | null
  }
  reconciliation: {
    source: string
    counts: Record<string, number>
    qualified_without_qualified_at: number | null
    qualified_without_reward: number | null
    missing_payments: number | null
    invalid_time_to_qualify: number | null
    reconciled: boolean | null
  }
  payout: {
    status: string
    basis: string
    automatic_payout: boolean
  }
  programme_issue: number
  data_sources: string[]
  privacy: {
    aggregate_only: boolean
    minimum_users: number
    excluded_fields: string[]
    reads_consent_gated_analytics: boolean
  }
  automation: {
    automatic_payout: boolean
    automatic_punishment: boolean
    manual_review_required: boolean
  }
  notes: string[]
  generated_at: string
}

export type AdminPathAnalysisNodeKind = 'route' | 'outcome' | 'missing'

export interface AdminPathAnalysisNode {
  id: string
  label: string
  kind: AdminPathAnalysisNodeKind
  count: number
  users: number
  incoming: number
  outgoing: number
  route?: string
  outcome?: 'upgrade' | 'churn'
  missing?: boolean
  filter?: { route?: string; outcome?: 'upgrade' | 'churn'; missing?: boolean }
}

export interface AdminPathAnalysisEdge {
  source: string
  target: string
  source_label: string
  target_label: string
  label: string
  count: number
  users: number
}

export interface AdminPathAnalysisPath {
  path: string[]
  node_ids: string[]
  label: string
  count: number
  users: number
  missing: boolean
}

export interface AdminPathAnalysisSection {
  key: 'upgrade' | 'churn'
  label: string
  status: 'visible' | 'empty' | 'suppressed'
  total_outcomes: number | null
  missing_path_outcomes: number | null
  route_path_outcomes: number | null
  route_coverage_pct: number | null
  missing_path_suppressed: boolean
  nodes: AdminPathAnalysisNode[]
  edges: AdminPathAnalysisEdge[]
  top_paths: AdminPathAnalysisPath[]
  suppressed_edges: number
  thresholded_edges: number
  suppressed_paths: number
  visible_paths: number
  top_paths_truncated: boolean
  raw: {
    outcomes: number
    paths: number
    transitions: number
    route_paths: number | null
    missing_path_outcomes: number | null
  } | null
  reconciliation: {
    reconciled: boolean
    checks: Array<{ key: string; ok: boolean; detail: string }>
  }
  notes: string[]
}

export interface AdminPathAnalysisResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  period: { start: string; end: string; timezone: string }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    cohort: 'all' | 'new' | 'established'
    min_edge_count: number
    timezone: 'UTC'
  }
  minimum_cohort_size: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    applied: boolean
    rule: string
    upgrade_suppressed: boolean
    churn_suppressed: boolean
    suppressed_edges: number
    thresholded_edges: number
    suppressed_paths: number
  }
  summary: {
    outcomes: number | null
    upgrade_outcomes: number | null
    churn_outcomes: number | null
    paths_with_route_data: number | null
    paths_without_route_data: number | null
    route_coverage_pct: number | null
    visible_edges: number
  }
  upgrade: AdminPathAnalysisSection
  churn: AdminPathAnalysisSection
  reconciliation: {
    reconciled: boolean
    checks: Array<{ key: string; ok: boolean; detail: string }>
  }
  data_source: {
    kind: 'first_party_event_sequences'
    pageview_action: string
    route_field: string
    outcome_source: string
    posthog_paths_queried: boolean
    path_lookback_days: number
    max_route_steps: number
    upgrade_rule: string
    churn_rule: string
  }
  data_quality: {
    outcome_rows_truncated: boolean
    pageviews_truncated: boolean
    max_outcome_rows: number
    max_pageview_rows: number
    missing_path_label: string
    missing_path_imputed: boolean
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    minimum_users: number
    route_sanitization: string
    excluded_fields: string[]
  }
  automation: {
    automatic_refund: boolean
    automatic_grant: boolean
    automatic_enforcement: boolean
    read_only: boolean
  }
  notes: string[]
  generated_at: string
}

export interface AdminOptimizationAcceptanceMetrics {
  candidates_shown: number
  decided: number
  accepted: number
  rejected: number
  discarded: number
  undecided: number
  acceptance_rate_pct: number
  decision_rate_pct: number
  accepted_of_shown_pct: number
  users: number
}

export interface AdminOptimizationAcceptanceDayRow extends AdminOptimizationAcceptanceMetrics {
  date: string
}

export interface AdminOptimizationAcceptanceFeatureRow extends AdminOptimizationAcceptanceMetrics {
  feature: string
}

export interface AdminOptimizationAcceptancePersonaRow extends AdminOptimizationAcceptanceMetrics {
  persona: string
}

export interface AdminOptimizationAcceptancePlanRow extends AdminOptimizationAcceptanceMetrics {
  plan: string
}

export interface AdminOptimizationAcceptanceSourceRow extends AdminOptimizationAcceptanceMetrics {
  source: string
}

export interface AdminAtsScoreDistributionMetrics {
  runs: number
  users: number
  mean_before: number | null
  mean_after: number | null
  median_before: number | null
  median_after: number | null
  mean_delta: number | null
  median_delta: number | null
  median_improvement: number | null
  median_positive_delta: number | null
  p25_delta: number | null
  p75_delta: number | null
  improved: number
  unchanged: number
  declined: number
  improvement_rate_pct: number
}

export interface AdminAtsScoreDistributionBucket {
  bucket: string
  lower_bound: number
  upper_bound: number
  upper_inclusive: boolean
  before_count: number
  before_pct: number
  after_count: number
  after_pct: number
}

export interface AdminAtsScoreIndustryRow extends AdminAtsScoreDistributionMetrics {
  industry: string
}

export interface AdminAtsScoreProfileRow extends AdminAtsScoreDistributionMetrics {
  profile: string
}

export interface AdminAtsScorePlanRow extends AdminAtsScoreDistributionMetrics {
  plan: string
}

export interface AdminAtsScoreDistributionResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    industry: string[] | null
    profile: string[] | null
    plan: string[] | null
    timezone: 'UTC'
  }
  minimum_users: number
  minimum_runs: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    rule: string
    filtered_suppressed: boolean
    suppressed_rows: number
    by_dimension: Record<'industry' | 'profile' | 'plan', number>
  }
  totals: AdminAtsScoreDistributionMetrics
  distribution: AdminAtsScoreDistributionBucket[]
  by_industry: AdminAtsScoreIndustryRow[]
  by_profile: AdminAtsScoreProfileRow[]
  by_plan: AdminAtsScorePlanRow[]
  excluded: {
    missing_baseline: number
    invalid_scores: number
    auto_save_rows_excluded: boolean
  }
  reconciliation: {
    source: 'optimizations'
    rows_scanned: number
    baseline_runs: number
    missing_baseline: number
    invalid_scores: number
    reconciled: boolean
    hidden_by_suppression: boolean
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

export interface AdminAtsCoverageCatalogEntry {
  key: string
  label: string
  keyword_count: number
  total_weight: number
  supported: boolean
  keyword_instrumented: boolean
}

export interface AdminAtsCoverageBucket {
  bucket: string
  lower_bound: number
  upper_bound: number
  upper_inclusive: boolean
  count: number
  pct: number
}

export type AdminAtsCoverageStatus =
  | 'measured'
  | 'insufficient_sample'
  | 'not_instrumented'
  | 'no_analyses'

export interface AdminAtsCoverageMetrics {
  analyses: number | null
  distinct_users: number | null
  mean_score: number | null
  median_score: number | null
  score_distribution: AdminAtsCoverageBucket[]
  keyword_hits: number | null
  keyword_misses: number | null
  keyword_total: number | null
  keyword_hit_rate_pct: number | null
  keyword_sample_runs: number | null
  keyword_sample_users: number | null
  keyword_jd_runs: number | null
  suppressed: boolean
  suppression_reasons: string[]
}

export interface AdminAtsCoverageIndustryRow extends AdminAtsCoverageMetrics {
  industry: string
  label: string
  supported: boolean
  keyword_instrumented: boolean
  coverage_status: AdminAtsCoverageStatus
}

export interface AdminAtsCoverageProfileRow extends AdminAtsCoverageMetrics {
  profile: string
  label: string
  supported: boolean
  keyword_instrumented: boolean
  coverage_status: AdminAtsCoverageStatus
}

export interface AdminAtsCoverageResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    industry: string[] | null
    profile: string[] | null
    plan: string[] | null
    timezone: 'UTC'
  }
  minimum_users: number
  minimum_keyword_runs: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    minimum_keyword_runs: number
    rule: string
    filtered_suppressed: boolean
    complementary_suppression: boolean
    filter_complement_suppression: boolean
    profile_complement_suppression: boolean
    plan_complement_suppression: boolean
    joint_complement_suppression: boolean
    industry_complement_suppression: boolean
    suppressed_industry_rows: number
    suppressed_profile_rows: number
  }
  catalog: AdminAtsCoverageCatalogEntry[]
  totals: AdminAtsCoverageMetrics
  by_industry: AdminAtsCoverageIndustryRow[]
  by_profile: AdminAtsCoverageProfileRow[]
  excluded: {
    invalid_scores: number | null
    auto_save_rows_excluded: boolean
    unlinked_keyword_events: number | null
    suppressed: boolean
  }
  reconciliation: {
    source: string
    rows_scanned: number | null
    included: number | null
    excluded_invalid: number | null
    excluded_filtered: number | null
    unknown_industry: number | null
    unknown_industry_keyword_events: number | null
    keyword_events: number | null
    keyword_events_scanned: number | null
    keyword_events_unlinked: number | null
    keyword_events_invalid: number | null
    keyword_events_filtered: number | null
    keyword_events_truncated: boolean
    reconciled: boolean
    suppressed: boolean
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
    stored_keyword_event_fields: string[]
    accepted_residual_risks?: string[]
  }
  notes: string[]
  generated_at: string
}

export interface AdminOptimizationAcceptanceResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: 'UTC'
  date_range: { start: string; end: string; days: number; timezone: 'UTC' }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    feature: string | null
    persona: string | null
    timezone: 'UTC'
  }
  minimum_users: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    rule: string
    filtered_suppressed: boolean
    suppressed_rows: number
    by_dimension: Record<'date' | 'feature' | 'persona' | 'plan' | 'source', number>
  }
  totals: AdminOptimizationAcceptanceMetrics
  by_day: AdminOptimizationAcceptanceDayRow[]
  by_feature: AdminOptimizationAcceptanceFeatureRow[]
  by_persona: AdminOptimizationAcceptancePersonaRow[]
  by_plan: AdminOptimizationAcceptancePlanRow[]
  by_source: AdminOptimizationAcceptanceSourceRow[]
  reconciliation: {
    tables: string[]
    run_rows_scanned: number
    run_expired_rows_excluded: number
    run_candidates_shown: number
    run_decision_keys: number
    run_unmatched_decisions: number
    run_invalid_decisions: number
    run_duplicate_patch_ids: number
    suggestion_rows_scanned: number
    suggestion_accepted: number
    suggestion_rejected: number
    suggestion_discarded: number
    suggestion_invalid_status: number
    suggestion_filtered_out: number
    candidates_shown: number
    decided: number
    accepted: number
    rejected: number
    discarded: number
    undecided: number
    reconciled: boolean
    hidden_by_suppression: boolean
  }
  retention: {
    run_decisions: string
    suggestion_decisions: string
  }
  persona_source: string
  feature_source: string
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

export interface AdminPdfAccessibilityFailureReason {
  reason: string
  label: string
  count: number
}

export interface AdminPdfAccessibilityTaggingFallbackReason {
  reason: string
  label: string
  count: number
}

export interface AdminPdfAccessibilityCompilerIdentity {
  compiler: string
  compiler_version: string | null
  engine_fingerprint: string | null
  compilations: number
  label?: string
}

export interface AdminPdfAccessibilityMetrics {
  compilations: number
  tagged: { yes: number; no: number; unknown: number }
  structure_tree: { present: number; missing: number; unknown: number }
  pdfua_status: { pass: number; fail: number; not_validated: number; unavailable: number }
  validator: { verapdf: number; none: number }
  language: {
    present: number
    missing: number
    languages: Array<{ language: string; compilations: number; label?: string }>
  }
  failure_reasons: AdminPdfAccessibilityFailureReason[]
  tagging_status: { not_requested: number; applied: number; fallback: number }
  tagging_fallback_reasons: AdminPdfAccessibilityTaggingFallbackReason[]
  compiler_versions: AdminPdfAccessibilityCompilerIdentity[]
}

export interface AdminPdfAccessibilityGroup extends AdminPdfAccessibilityMetrics {
  template_id: string | null
  template_label: string
  plan: string
}

export interface AdminPdfAccessibilityTemplateRow extends AdminPdfAccessibilityMetrics {
  template_id: string | null
  template_label: string
}

export interface AdminPdfAccessibilityPlanRow extends AdminPdfAccessibilityMetrics {
  plan: string
}

export interface AdminPdfAccessibilityResponse {
  schema_version: number
  cohort?: AdminAnalyticsCohort
  days: number
  period: {
    start: string
    end: string
    days: number
    timezone: 'UTC'
    half_open: boolean
  }
  filters: {
    days: number
    start_date: string | null
    end_date: string | null
    template_id: string | null
    plan: string | null
    include_internal: boolean
  }
  minimum_compilations: number
  suppressed: boolean
  suppression: {
    minimum_compilations: number
    rule: string
    filtered_suppressed: boolean
    complementary_suppressed?: boolean
    folded_bucket_threshold?: number
    folded_bucket_label?: string
    hidden_groups: number
    hidden_templates: number
    hidden_plans: number
    by_dimension: {
      template: number
      plan: number
      template_plan: number
    }
  }
  experimental: boolean
  pdfua_compliance_claimed: boolean
  pdfua_validator_evidence_required: boolean
  issue_url: string
  issue_reference: string
  disclosure: string
  labels: {
    experimental: string
    unvalidated: string
    not_validated: string
  }
  definitions: Record<string, string>
  retention?: {
    source: string
    durable_with_compilation: boolean
    max_query_days: number
    pre_migration_rows: string
    note: string
  }
  totals: AdminPdfAccessibilityMetrics
  groups: AdminPdfAccessibilityGroup[]
  by_template: AdminPdfAccessibilityTemplateRow[]
  by_plan: AdminPdfAccessibilityPlanRow[]
  reconciliation: {
    rows_scanned: number | null
    rows_truncated: boolean
    joined_finalizations: number | null
    missing_reports: number | null
    invalid_reports: number | null
    missing_or_invalid_reports: number | null
    invalid_records: number | null
    hidden_by_suppression: boolean
    source: string
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    document_content_stored: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

// ------------------------------------------------------------------ //
//  Entitlements / Admin Control Plane                                 //
// ------------------------------------------------------------------ //

/** Per-user effective feature map from GET /config/entitlements. */
export interface EntitlementsResponse {
  features: Record<string, boolean>
  /** Effective plan family (free/basic/pro/byok/team) for analytics. */
  plan?: string
  plan_family?: string
  /** Concrete billing SKU, authenticated callers only. */
  plan_sku?: string | null
}

/** A single toggleable product feature from the code-defined registry. */
export interface EntitlementFeatureDef {
  key: string
  label: string
  category: string
  gateable: boolean
  description?: string | null
  parent_key?: string | null
  inventory_id?: string | null
  control_kind?: 'parent' | 'product' | 'subfeature'
  product_inventory_id?: string | null
  always_on_reason?: string | null
}

/** Full admin entitlements state from GET /admin/entitlements. */
export interface AdminEntitlementsState {
  registry: EntitlementFeatureDef[]
  /** Canonical kill-switch map: true means killed/disabled. */
  global_disabled: Record<string, boolean>
  matrix: Record<string, Record<string, boolean>>
  matrix_baseline?: Record<string, Record<string, boolean>>
  plan_families: string[]
  plan_keys?: string[]
  plan_family_by_key?: Record<string, string>
  roles?: EntitlementRole[]
  role_matrix?: Record<string, Record<string, boolean>>
}

export type UserRole = 'user' | 'support' | 'admin' | 'legal'
export type AccountRole = UserRole
export type EntitlementRole = 'anonymous' | 'user' | 'support' | 'admin'

export interface AdminUser {
  id: string
  email: string
  name: string | null
  /** Always true on list responses; reveal one field through the audited endpoint. */
  pii_masked: boolean
  role: UserRole
  subscription_plan: string | null
  email_verified: boolean
  created_at: string
}

export interface AdminUsersResponse {
  users: AdminUser[]
  total: number
}

export interface AdminBillingPlanMix {
  plan_id: string
  subscriptions: number
  mrr: number
  mrr_minor: number
  interval: string
  revenue: number
  revenue_minor: number
  refunded: number
  refunded_minor: number
  net_revenue: number
  net_revenue_minor: number
  payments_count: number
  refunds_count: number
  share_percent: number
}

export interface AdminBillingMrrInterval {
  interval: string
  subscriptions: number
  mrr_minor: number
  mrr: number
}

export interface AdminBillingMrrNormalization {
  basis: string
  annual_divisor: number
  weekly_weeks_per_month: number
  lifetime_policy: string
  active_subscriptions: number
  recurring_subscriptions: number
  by_interval: AdminBillingMrrInterval[]
}

export interface AdminBillingRevenuePoint {
  bucket: string
  label: string
  gross_revenue_minor: number
  refunds_minor: number
  chargebacks_minor: number
  net_revenue_minor: number
  net_revenue_after_chargebacks_minor: number
  payments_count: number
  refunds_count: number
  chargebacks_count: number
}

export interface AdminBillingRefundStatus {
  status: string
  count: number
  amount_minor: number
}

export interface AdminBillingRecentRefund {
  id: string
  payment_id: string
  amount_minor: number
  currency: string
  status: string
  created_at: string | null
}

export interface AdminBillingRefundView {
  currency: string
  total_minor: number
  total: number
  count: number
  succeeded_minor: number
  succeeded: number
  succeeded_count: number
  failed_minor: number
  failed_count: number
  pending_minor: number
  pending_count: number
  by_status: AdminBillingRefundStatus[]
  recent: AdminBillingRecentRefund[]
}

export interface AdminBillingChargebackItem {
  id: string
  event_type: string
  status: string
  amount_minor: number | null
  currency: string | null
  payment_id: string | null
  payment_linked: boolean
  bucket: string
  event_at: string | null
  received_at: string | null
}

export interface AdminBillingChargebackStatus {
  status: string
  count: number
  amount_minor: number
  events: number
}

export interface AdminBillingChargebackView {
  currency: string
  total_minor: number
  total: number
  count: number
  events_count: number
  open_count: number
  resolved_count: number
  lost_count: number
  won_count: number
  open_minor: number
  resolved_minor: number
  lost_minor: number
  won_minor: number
  unlinked_count: number
  amount_unavailable_count: number
  by_status: AdminBillingChargebackStatus[]
  items: AdminBillingChargebackItem[]
}

export interface AdminBillingReconciliationCheck {
  key: string
  label: string
  ok: boolean
  expected_minor: number
  actual_minor: number
  difference_minor: number
}

export interface AdminBillingRevenueReconciliation {
  currency: string
  gross_from_payments_minor: number
  refunded_from_payment_refunds_minor: number
  net_revenue_minor: number
  expected_net_minor: number
  difference_minor: number
  balanced: boolean
  payments_count: number
  refunds_count: number
  chargebacks_from_events_minor: number
  net_after_chargebacks_minor: number
  plan_mix_attributed_revenue_minor: number
  plan_mix_attributed_refunds_minor: number
  plan_mix_attributed_net_minor: number
  plan_mix_revenue_difference_minor: number
  test_mode_excluded: boolean
  test_mode_policy: string
  checks: AdminBillingReconciliationCheck[]
}

export interface AdminRefundRequest {
  id: string
  payment_id: string
  status: 'pending' | 'approved' | 'rejected' | 'executing' | 'executed' | 'failed' | 'cancelled'
  request_kind: 'refund' | 'goodwill'
  amount: number | null
  currency: string | null
  provider_item_id: string | null
  tax_inclusive: boolean
  reason: string
  evidence: string | null
  decision_note: string | null
  requested_by: string
  requested_email: string | null
  approved_by: string | null
  approved_email: string | null
  executed_by: string | null
  provider_refund_id: string | null
  last_error: string | null
  requested_at: string | null
  decided_at: string | null
  executed_at: string | null
  updated_at: string | null
}

export interface AdminBillingSummary {
  period_days: number
  period_start: string
  period_end: string
  generated_at: string
  currency: string
  granularity: 'day' | 'month'
  mrr: number
  arr: number
  mrr_minor: number
  arr_minor: number
  arpu: number
  arpu_minor: number
  active_subscriptions: number
  active_recurring_subscriptions: number
  past_due_subscriptions: number
  gross_revenue: number
  refunded: number
  net_revenue: number
  chargebacks: number
  net_revenue_after_chargebacks: number
  gross_revenue_minor: number
  refunded_minor: number
  net_revenue_minor: number
  chargebacks_minor: number
  chargebacks_count: number
  net_revenue_after_chargebacks_minor: number
  payments_count: number
  refunds_count: number
  open_refund_requests: number
  unacknowledged_webhook_failures: number
  webhooks_24h: number
  webhook_failures_24h: number
  mrr_normalization: AdminBillingMrrNormalization
  revenue_series: AdminBillingRevenuePoint[]
  refund_view: AdminBillingRefundView
  chargeback_view: AdminBillingChargebackView
  reconciliation: AdminBillingRevenueReconciliation
  plan_mix: AdminBillingPlanMix[]
  recent_refund_requests: AdminRefundRequest[]
}

export interface AdminRevenueGeoBreakdownFilters {
  days: number
  start: string
  end: string
  currency: string | null
  country: string | null
  payment_method: string | null
  include_internal: boolean
}

export interface AdminRevenueGeoSlice {
  country?: string
  country_label?: string
  currency: string
  payment_method?: string
  payment_method_label?: string
  gross_minor: number | null
  refunds_minor: number | null
  net_minor: number | null
  payments_count: number | null
  refunds_count: number | null
  distinct_payers: number | null
  suppressed: boolean
}

export interface AdminRevenueGeoCurrencySummary {
  currency: string
  gross_minor: number | null
  refunds_minor: number | null
  net_minor: number | null
  payments_count: number | null
  refunds_count: number | null
  distinct_payers: number | null
  visible_gross_minor: number | null
  visible_refunds_minor: number | null
  visible_net_minor: number | null
  suppressed_rows: number
  suppressed_gross_minor: number | null
  suppressed_refunds_minor: number | null
  suppressed_net_minor: number | null
  suppressed_payments_count: number | null
  suppressed_refunds_count: number | null
  totals_suppressed?: boolean
  residual_suppressed?: boolean
  suppressed?: boolean
}

export interface AdminRevenueGeoSuppressionResidual {
  currency: string
  suppressed_rows: number
  suppressed_gross_minor: number | null
  suppressed_refunds_minor: number | null
  suppressed_net_minor: number | null
  suppressed_payments_count: number | null
  suppressed_refunds_count: number | null
  residual_suppressed?: boolean
}

export interface AdminRevenueGeoReconciliationCurrency {
  currency: string
  summary_supported: boolean
  matched: boolean | null
  summary_gross_minor: number | null
  summary_refunds_minor: number | null
  summary_net_minor: number | null
  breakdown_gross_minor: number | null
  breakdown_refunds_minor: number | null
  breakdown_net_minor: number | null
  gross_difference_minor: number | null
  refunds_difference_minor: number | null
  net_difference_minor: number | null
  suppressed?: boolean
  note: string | null
}

export interface AdminRevenueGeoBreakdown {
  generated_at: string
  period_start: string
  period_end: string
  filters: AdminRevenueGeoBreakdownFilters
  minimum_cohort: number
  suppressed: boolean
  suppression: {
    minimum_cohort: number
    applied: boolean
    suppressed_rows: number
    suppressed_currencies?: string[]
    rule: string
    residuals: AdminRevenueGeoSuppressionResidual[]
  }
  by_currency: AdminRevenueGeoCurrencySummary[]
  by_country: AdminRevenueGeoSlice[]
  by_payment_method: AdminRevenueGeoSlice[]
  rows: AdminRevenueGeoSlice[]
  reconciliation: {
    balanced: boolean
    dimension_filtered: boolean
    basis: string
    supported_currencies: string[]
    unsupported_currencies: string[]
    suppressed_currencies?: string[]
    currencies: AdminRevenueGeoReconciliationCurrency[]
  }
  caveats: string[]
}

export interface AdminCheckoutFunnelStep {
  key: 'checkout_started' | 'checkout_completed' | 'checkout_paid'
  label: string
  count: number
  from_previous: number
  from_start: number
  drop_off: number
  drop_off_pct: number
}

export interface AdminCheckoutFailureBucket {
  bucket: 'provider_declined' | 'validation' | 'abandoned' | 'unavailable' | 'unknown'
  label: string
  description: string
  count: number
  share: number
}

export interface AdminCheckoutFunnelPlan {
  plan_id: string
  started: number
  completed: number
  paid: number
  failed: number
  conversion_pct: number
}

export interface AdminCheckoutFunnelPaidAmount {
  currency: string
  amount_minor: number
  checkouts: number
}

export interface AdminCheckoutFunnelReconciliation {
  started: number
  completed: number
  paid: number
  failed: number
  completed_not_paid: number
  failure_bucket_sum: number
  started_equals_paid_plus_failed: boolean
  completed_at_least_paid: boolean
  failure_buckets_match: boolean
}

export interface AdminCheckoutFunnel {
  range_days: number
  period_start: string
  period_end: string
  generated_at: string
  billing_mode: string
  currency: string
  minimum_segment_size: number
  abandonment_hours: number
  steps: AdminCheckoutFunnelStep[]
  conversion: {
    started_to_completed: number
    completed_to_paid: number
    started_to_paid: number
  }
  failures: {
    total: number
    buckets: AdminCheckoutFailureBucket[]
  }
  reconciliation: AdminCheckoutFunnelReconciliation
  paid_amounts: AdminCheckoutFunnelPaidAmount[]
  by_plan: AdminCheckoutFunnelPlan[]
  suppressed_segments: number
  excluded_other_mode_attempts: number
  definitions: Record<string, string>
  notes: string[]
}

export interface AdminRevenueReviewFlag {
  flag_id: string
  kind: string
  severity: 'high' | 'medium' | 'low'
  title: string
  detail: string
  coupon_id: string | null
  coupon_code: string | null
  affected_count: number
  requires_human_review: boolean
  automated_action: 'none'
}

export interface AdminCouponPerformanceTotals {
  coupons: number
  active_coupons: number
  expired_coupons: number
  exhausted_coupons: number
  reservations: number
  redemptions: number
  released: number
  paid_redemptions: number
  unlinked_redemptions: number
  expired_redemptions: number
  repeated_reservation_events: number
  repeated_reservation_users: number
  used_count_total: number
  capacity_total: number
  redemption_rate_pct: number
  conversion_pct: number
  capacity_used_pct: number
  distinct_users: number
}

export interface AdminCouponPerformanceRow {
  coupon_id: string
  code: string | null
  discount_percent: number | null
  applicable_plans: string[]
  distinct_users: number
  reservations: number
  redemptions: number
  released: number
  paid_redemptions: number
  expired_redemptions: number
  repeated_reservation_users: number
  repeated_reservation_events: number
  redemption_rate_pct: number
  conversion_pct: number
}

export interface AdminCouponReconciliationCheck {
  key: string
  label: string
  ok: boolean
  expected: number
  actual: number
  difference: number
}

export interface AdminCouponPerformance {
  totals: AdminCouponPerformanceTotals
  by_coupon: AdminCouponPerformanceRow[]
  suppressed_coupons: number
  review_flags: AdminRevenueReviewFlag[]
  suppressed_review_flags: number
  reconciliation: {
    balanced: boolean
    redemption_rows: number
    reserved_rows: number
    redeemed_rows: number
    released_rows: number
    active_redemptions: number
    used_count_total: number
    used_count_difference: number
    missing_subscription_count: number
    window_unlinked_redemptions: number
    checks: AdminCouponReconciliationCheck[]
  }
}

export interface AdminStudentFunnelStep {
  key: 'student_requested' | 'student_verified' | 'student_paid'
  label: string
  count: number
  from_previous: number
  from_start: number
}

export interface AdminStudentPerformance {
  applicable: boolean
  requested_users: number
  verified_users: number
  paid_users: number
  steps: AdminStudentFunnelStep[]
  conversion: {
    requested_to_verified: number
    verified_to_paid: number
    requested_to_paid: number
  }
  failures: {
    total_events: number
    distinct_users: number
    by_reason: { reason: string; label: string; count: number }[]
    repeated_failure_users: number | null
    repeated_failure_users_suppressed: boolean
  }
  by_plan: { plan_id: string; users: number; conversion_pct: number }[]
  suppressed_segments: number
  review_flags: AdminRevenueReviewFlag[]
  reconciliation: {
    requested_at_least_verified: boolean
    verified_at_least_paid: boolean
    paid_without_verification: number
    checks: AdminCouponReconciliationCheck[]
  }
}

export interface AdminCouponStudentPerformance {
  cohort?: AdminAnalyticsCohort
  generated_at: string
  period: { days: number; start: string; end: string; timezone: string }
  filters: {
    days: number
    start: string | null
    end: string | null
    plan: string | null
    timezone: string
  }
  minimum_segment_size: number
  coupon: AdminCouponPerformance
  student: AdminStudentPerformance
  review_flags: AdminRevenueReviewFlag[]
  suppressed_review_flags: number
  privacy: {
    aggregate_only: boolean
    student_emails_returned: boolean
    verification_tokens_returned: boolean
    account_ids_returned: boolean
    documents_returned: boolean
    event_metadata_returned: boolean
    minimum_segment_size: number
  }
  definitions: Record<string, string>
  notes: string[]
}

export interface AdminSharePortfolioShareSummary {
  active_share_links: number
  viewed_share_links: number | null
  views: number | null
  unique_viewers: number | null
  repeat_views: number | null
  repeat_view_rate_pct: number | null
  share_link_view_rate_pct: number | null
  views_per_viewed_link: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminSharePortfolioSharePayload {
  summary: AdminSharePortfolioShareSummary
  conversion: {
    definition: string
    numerator: number | null
    denominator: number
    rate_pct: number | null
    suppressed: boolean
  }
  by_referrer: Array<{ referrer: string; views: number; unique_viewers: number }>
  by_country: Array<{ country_code: string; views: number; unique_viewers: number }>
  by_resume: Array<{ resume_id: string; views: number; unique_viewers: number }>
  suppressed_groups: { referrer: number; country: number; resume: number }
  truncated_groups: { referrer: number; country: number; resume: number }
  truncated_events: boolean
}

export interface AdminSharePortfolioFunnelStep {
  step: 'portfolio_views' | 'contact' | 'signup'
  label: string
  count: number | null
  unique_viewers: number | null
  denominator: string
  denominator_value: number | null
  conversion_from_previous_pct: number | null
  conversion_from_start_pct: number | null
  suppressed: boolean
}

export interface AdminSharePortfolioPortfolioSummary {
  views: number | null
  unique_viewers: number | null
  contact_events: number | null
  unique_contact_viewers: number | null
  signups: number | null
  unique_signup_viewers: number | null
  contact_rate_pct: number | null
  signup_rate_pct: number | null
  view_to_signup_rate_pct: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminSharePortfolioPortfolioRow {
  portfolio_username: string
  views: number
  unique_viewers: number
  contact_events: number | null
  unique_contact_viewers: number | null
  signups: number | null
  unique_signup_viewers: number | null
  contact_rate_pct: number | null
  signup_rate_pct: number | null
  suppressed_cells: string[]
}

export interface AdminSharePortfolioPortfolioPayload {
  summary: AdminSharePortfolioPortfolioSummary
  funnel: {
    steps: AdminSharePortfolioFunnelStep[]
    denominators: Record<string, { label: string; value: number | null }>
    definition: string
  }
  by_referrer: Array<{ referrer: string; views: number; unique_viewers: number }>
  by_country: Array<{ country_code: string; views: number; unique_viewers: number }>
  by_portfolio: AdminSharePortfolioPortfolioRow[]
  suppressed_groups: { referrer: number; country: number; portfolio: number }
  truncated_groups: { referrer: number; country: number; portfolio: number }
  truncated_events: boolean
}

export interface AdminSharePortfolioResponse {
  cohort?: AdminAnalyticsCohort
  period: { start: string; end: string; days: number; timezone: string }
  filters: { plan: string | null; portfolio: string | null; resume_id: string | null }
  minimum_cohort_size: number
  share: AdminSharePortfolioSharePayload
  portfolio: AdminSharePortfolioPortfolioPayload | null
  notes: Record<string, string>
  generated_at: string
}

export interface AdminSharePortfolioResumeResponse {
  cohort?: AdminAnalyticsCohort
  period: { start: string; end: string; days: number; timezone: string }
  filters: { plan: string | null; portfolio: string | null; resume_id: string | null }
  minimum_cohort_size: number
  resume_id: string
  share: AdminSharePortfolioSharePayload
  notes: Record<string, string>
  generated_at: string
}

export interface AdminSharePortfolioPortfolioResponse
  extends Omit<AdminSharePortfolioResponse, 'portfolio'> {
  portfolio_username: string
  portfolio: AdminSharePortfolioPortfolioPayload
}

export type AdminIntegrationProviderKey =
  | 'github'
  | 'dropbox'
  | 'google_drive'
  | 'zotero'
  | 'mendeley'

export type AdminIntegrationTelemetryState =
  | 'ok'
  | 'missing_telemetry'
  | 'no_current_connections'
  | 'no_activity'
  | 'suppressed'

export interface AdminIntegrationSummary {
  connected_accounts: number | null
  providers_with_connections: number | null
  connect_started: number | null
  connected: number | null
  disconnected: number | null
  oauth_success_rate_pct: number | null
  sync_succeeded: number | null
  sync_failed: number | null
  sync_success_rate_pct: number | null
  sync_failure_rate_pct: number | null
  distinct_users: number | null
  suppressed: boolean
  suppressed_cells: string[]
  last_activity_at: string | null
  telemetry_state: AdminIntegrationTelemetryState | 'suppressed'
}

export interface AdminIntegrationDisconnectReason {
  reason: string
  label: string
  count: number
}

export interface AdminIntegrationErrorClass {
  error_class: string
  label: string
  count: number
}

export interface AdminIntegrationOperationRow {
  operation: string
  label: string
  count: number
}

export interface AdminIntegrationPlanRow {
  plan: string
  plan_label: string
  connected_accounts: number
  connect_started: number
  connected: number
  disconnected: number
  oauth_success_rate_pct: number | null
  sync_succeeded: number
  sync_failed: number
  sync_success_rate_pct: number | null
  sync_failure_rate_pct: number | null
  sync_enabled_resources: number
  distinct_users: number
  last_activity_at: string | null
  telemetry_state: AdminIntegrationTelemetryState
  telemetry_state_label: string
}

export interface AdminIntegrationReconciliation {
  current_connected_accounts: number | null
  period_net_connection_events: number | null
  telemetry_users: number | null
  sync_enabled_resources: number | null
  connection_source: string
  sync_status_source: string | null
  telemetry_state: AdminIntegrationTelemetryState
  telemetry_state_label: string
}

export interface AdminIntegrationProvider {
  provider: AdminIntegrationProviderKey
  label: string
  suppressed: boolean
  suppressed_cells: string[]
  connected_accounts: number | null
  connect_started: number | null
  connected: number | null
  disconnected: number | null
  oauth_success_rate_pct: number | null
  sync_succeeded: number | null
  sync_failed: number | null
  sync_success_rate_pct: number | null
  sync_failure_rate_pct: number | null
  distinct_users: number | null
  last_activity_at: string | null
  telemetry_state: AdminIntegrationTelemetryState
  telemetry_state_label: string
  disconnect_reasons: AdminIntegrationDisconnectReason[]
  sync_error_classes: AdminIntegrationErrorClass[]
  sync_failed_by_operation: AdminIntegrationOperationRow[]
  by_plan: AdminIntegrationPlanRow[]
  plan_breakdown_suppressed: boolean
  suppressed_plan_rows: number
  reconciliation: AdminIntegrationReconciliation
}

export interface AdminIntegrationConfiguration {
  provider: AdminIntegrationProviderKey
  status:
    | 'configured'
    | 'not_configured'
    | 'incomplete_credentials'
    | 'missing_callback'
    | 'invalid_callback'
  credentials_configured: boolean
  callback_configured: boolean
  callback_valid: boolean
  callback_host: string | null
}

export interface AdminIntegrationsResponse {
  cohort?: AdminAnalyticsCohort
  period: { start: string; end: string; days: number; timezone: string }
  filters: {
    plan: string | null
    provider: AdminIntegrationProviderKey | null
  }
  minimum_cohort_size: number
  summary: AdminIntegrationSummary
  providers: AdminIntegrationProvider[]
  configuration: Record<string, AdminIntegrationConfiguration>
  reconciliation: {
    connection_rows_truncated: boolean
    event_rows_truncated: boolean
    unattributed_events: number
    invalid_rows: number
    visible_providers: number
    suppressed_providers: number
    connected_accounts_source: string
    telemetry_source: string
  }
  notes: string[]
  generated_at: string
}

export interface AdminSubscriptionSummary {
  active_at_start: number
  active_at_end: number
  plan_mix_total: number
  upgrades: number
  downgrades: number
  lateral_moves: number
  movement_total: number
  cancellations: number
  cancellation_scheduled: number
  expired: number
  payment_failed: number
  refunded: number
  churn_count: number
  churn_rate: number | null
  new_paid: number
  reactivations: number
  mrr_minor: number
  mrr: number
}

export interface AdminSubscriptionPlanMix {
  plan_id: string
  subscriptions: number
  users: number
  share_pct: number
  mrr_minor: number
  mrr: number
  currency: string
}

export interface AdminSubscriptionMovement {
  direction: 'upgrade' | 'downgrade' | 'lateral'
  from_plan: string
  to_plan: string
  count: number
  users: number
}

export interface AdminSubscriptionChurn {
  reason: string
  count: number
  users: number
}

export interface AdminSubscriptionCohortPlanMix {
  plan_id: string
  subscriptions: number
  currency: string
}

export interface AdminSubscriptionCohort extends AdminSubscriptionSummary {
  cohort: string
  users: number
  plan_mix: AdminSubscriptionCohortPlanMix[]
}

export interface AdminSubscriptionAnalyticsResponse {
  period_days: number
  period_start: string
  period_end: string
  currency: string
  minor_unit: string
  minimum_cohort_size: number
  filters: {
    days: number
    start: string
    end: string
    signup_month: string | null
    signup_from: string | null
    signup_to: string | null
    plan: string | null
    timezone: string
  }
  available_signup_months: Array<{ month: string; users: number }>
  summary: AdminSubscriptionSummary
  plan_mix: AdminSubscriptionPlanMix[]
  movements: AdminSubscriptionMovement[]
  churn: AdminSubscriptionChurn[]
  cohorts: AdminSubscriptionCohort[]
  suppressed: boolean
  suppressed_cohorts: number
  reconciliation: {
    history_rows: number
    backfill_rows: number
    movement_total_reconciles: boolean
    churn_reconciles: boolean
    plan_mix_total_matches_active_at_end: boolean
    current_active_subscriptions: number
    plan_mix_matches_current: boolean
    checks: Array<{
      key: string
      label: string
      ok: boolean
      detail: string
    }>
  }
  generated_at: string
}

export interface AdminDunningSummary {
  dunning_cases: number
  dunning_users: number
  recovered: number
  recovered_to_active: number
  recovered_to_cancel_scheduled: number
  cancelled: number
  open_cases: number
  other_outcomes: number
  recovery_rate: number
  cancel_rate: number
  median_time_to_active_seconds: number | null
  median_time_to_cancel_seconds: number | null
  median_time_to_recovery_seconds: number | null
  past_due: number
  on_hold: number
  paused: number
  past_due_count: number
  on_hold_count: number
  open_now: number
  open_now_users: number
}

export interface AdminDunningBreakdownRow {
  plan_id?: string
  cohort?: string
  users: number
  open_now: number
  dunning_cases: number | null
  dunning_users: number | null
  recovered: number | null
  recovered_to_active: number
  recovered_to_cancel_scheduled: number
  cancelled: number | null
  open_cases: number | null
  other_outcomes: number
  recovery_rate: number | null
  cancel_rate: number | null
  median_time_to_active_seconds: number | null
  median_time_to_cancel_seconds: number | null
  median_time_to_recovery_seconds: number | null
  suppressed: boolean
}

export interface AdminDunningRecoveryResponse {
  cohort?: AdminAnalyticsCohort
  period_days: number
  period_start: string
  period_end: string
  minimum_cohort_size: number
  filters: {
    days: number
    start: string
    end: string
    signup_month: string | null
    signup_from: string | null
    signup_to: string | null
    plan: string | null
    timezone: string
  }
  available_signup_months: Array<{ month: string; users: number }>
  summary: AdminDunningSummary
  by_plan: AdminDunningBreakdownRow[]
  cohorts: AdminDunningBreakdownRow[]
  suppressed: boolean
  suppressed_groups: number
  advisory: {
    active: boolean
    severity: string
    title: string
    message: string
    recommended_action: string
    open_now?: number
    dunning_cases?: number
    open_cases?: number
    recovery_rate?: number
  }
  reconciliation: {
    history_rows: number
    dunning_cases: number
    recovered: number
    cancelled: number
    open_cases: number
    other_outcomes: number
    by_plan_cases: number
    cohort_cases: number
    current_open: number
    checks: Array<{
      key: string
      label: string
      ok: boolean
      detail: string
    }>
  }
  guardrails: {
    read_only: boolean
    automatic_downgrade: boolean
    automatic_refund: boolean
    provider_order: string
    manual_actions: string
  }
  generated_at: string
}

export interface AdminBillingWebhook {
  id: string
  provider: string
  event_id: string
  event_type: string
  event_resource_id: string | null
  status: string
  attempts: number
  last_error: string | null
  event_at: string | null
  received_at: string | null
  processed_at: string | null
  acknowledged_at: string | null
  acknowledged_by: string | null
  acknowledgement_note: string | null
  reconcile_attempts: number
  last_reconcile_at: string | null
  last_reconcile_error: string | null
  last_reconcile_outcome: string | null
  local_link: {
    linked: boolean
    local_type: string
    local_id: string | null
    subscription_id?: string | null
    user_id?: string | null
    payment_id?: string | null
  }
}

export type AdminBillingWebhookMutation = Omit<AdminBillingWebhook, 'local_link'>

export interface AdminBillingWebhookList {
  items: AdminBillingWebhook[]
  total: number
  limit: number
  offset: number
}

export interface AdminBillingReconciliation extends AdminBillingWebhook {
  link_status: string | null
  amount_minor: number | null
  currency: string | null
  age_seconds: number | null
  age_hours: number | null
  mismatch_reason: string
  suggested_action: string
  can_replay: boolean
}

export interface AdminBillingReconciliationList {
  items: AdminBillingReconciliation[]
  total: number
  limit: number
  offset: number
}

export interface AdminRefundList {
  items: AdminRefundRequest[]
  total: number
  limit: number
  offset: number
}

export type AdminApprovalStatus =
  | 'pending'
  | 'approved'
  | 'rejected'
  | 'executing'
  | 'executed'
  | 'failed'
  | 'expired'
  | 'cancelled'

export type AdminApprovalRequestType =
  | 'refund'
  | 'account_deletion'
  | 'impersonation'
  | 'role_escalation'
  | 'bulk_entitlement_change'
  | 'abuse_review_action'

export interface AdminApproval {
  id: string
  request_type: AdminApprovalRequestType
  resource_type: string | null
  resource_id: string | null
  payload_hash: string
  payload: Record<string, unknown>
  reason: string
  status: AdminApprovalStatus
  requested_by: string
  approved_by: string | null
  executed_by: string | null
  decision_note: string | null
  execution_note: string | null
  result: Record<string, unknown> | null
  requested_at: string | null
  expires_at: string
  decided_at: string | null
  executed_at: string | null
  is_expired: boolean
  can_approve: boolean
  can_execute: boolean
  audit_request_id: string | null
  audit_decision_id: string | null
  audit_execution_id: string | null
}

export interface AdminApprovalList {
  items: AdminApproval[]
  total: number
  limit: number
  offset: number
  counts: Record<AdminApprovalStatus, number>
  pending_by_type: Record<string, number>
}

export interface AdminViewAsTarget {
  id: string
  email: string | null
  name: string | null
  pii_masked: true
  role: string
  subscription_plan: string
  subscription_status: string
  trial_used: boolean
  created_at: string | null
}

export interface AdminViewAsSession {
  id: string
  approval_id: string
  target: AdminViewAsTarget
  scope: 'read_only'
  status: 'active' | 'ended' | 'expired'
  reason: string
  read_only: true
  banner: string
  created_at: string | null
  expires_at: string
  ended_at: string | null
  end_reason: string | null
  seconds_remaining: number
}

export interface AdminViewAsRequestResult {
  approval: AdminApproval
  target: AdminViewAsTarget
  expires_in_minutes: number
}

export interface AdminViewAsStartResult {
  session: AdminViewAsSession
  token: string
  approval: AdminApproval
}

export interface AdminViewAsDashboard {
  resumes: number
  compilations: number
  successful_compilations: number
  failed_compilations: number
  last_compilation_at: string | null
  optimizations: number
  last_optimization_at: string | null
  usage_events_30d: number
  last_activity_at: string | null
  has_export: boolean
  has_active_subscription: boolean
}

export interface AdminViewAsResume {
  id: string
  title: string | null
  document_type: string | null
  created_at: string | null
  updated_at: string | null
}

export type AdminAbuseSignalType =
  | 'blocked_device'
  | 'trial_limit_reached'
  | 'repeat_ip_cluster'
  | 'trial_velocity'
  | 'payment_failure'
  | 'referral_rejection'
  | 'coupon_reuse'
  | 'rate_limit_pressure'

export type AdminAbuseSeverity = 'low' | 'medium' | 'high' | 'critical'
export type AdminAbuseStatus = 'open' | 'approved' | 'dismissed' | 'actioned'
export type AdminAbuseDecision = 'approve' | 'dismiss' | 'action'
export type AdminAbuseEnforcementAction = 'block' | 'unblock' | 'whitelist'

export interface AdminAbuseEvidenceLink {
  kind: string
  label: string
  href: string
}

export interface AdminAbuseQueueItem {
  id: string
  signal_type: AdminAbuseSignalType
  signal_label: string
  subject_type: 'device' | 'ip' | 'account' | 'reason' | 'coupon'
  subject_key: string
  subject_ref: string
  severity: AdminAbuseSeverity
  status: AdminAbuseStatus
  occurrence_count: number
  window_days: number
  first_seen_at: string | null
  last_seen_at: string | null
  evidence: Record<string, unknown>
  evidence_links: AdminAbuseEvidenceLink[]
  assigned_to: string | null
  assigned_by: string | null
  assigned_at: string | null
  decision: AdminAbuseDecision | null
  decided_by: string | null
  decided_at: string | null
  decision_reason: string | null
  enforcement_action: AdminAbuseEnforcementAction | null
  approval_id: string | null
  execution_count: number
  last_executed_at: string | null
  can_acknowledge: boolean
  can_dismiss: boolean
  can_enforce: boolean
  enforcement_actions: AdminAbuseEnforcementAction[]
  created_at: string | null
  updated_at: string | null
}

export interface AdminViewAsPlan {
  subscription_plan: string
  subscription_status: string
  trial_used: boolean
  subscriptions: Array<{
    id: string
    plan_id: string
    status: string
    provider: string | null
    current_period_start: string | null
    current_period_end: string | null
    cancelled_at: string | null
    created_at: string | null
  }>
  entitlements: {
    features: Record<string, boolean>
    available: boolean
  }
  quota: AdminUser360['quota']
}

export interface AdminViewAsUsage {
  actions: Array<{ action: string; count: number; last_at: string | null }>
  recent_events: Array<{ action: string; resource_type: string | null; created_at: string | null }>
}

export interface AdminViewAsSnapshot {
  session: AdminViewAsSession
  dashboard: AdminViewAsDashboard
  resumes: AdminViewAsResume[]
  plan: AdminViewAsPlan
  usage: AdminViewAsUsage
  support_timeline: AdminUserTimeline
  limitations: string
}

export interface AdminViewAsSessionList {
  items: AdminViewAsSession[]
  total: number
  limit: number
}

export interface AdminAbuseQueueList {
  items: AdminAbuseQueueItem[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  counts: Record<AdminAbuseStatus, number>
  by_severity: Record<AdminAbuseSeverity, number>
  open_total: number
  aggregation_unit: string
  minimum_cohort_size: number
  enforcement: {
    automatic: boolean
    sensitive_actions: AdminAbuseEnforcementAction[]
    two_person_required: boolean
    device_only: boolean
  }
  notes: string[]
}

export interface AdminAbuseDecisionResponse {
  item: AdminAbuseQueueItem
  approval_required: boolean
  approval: AdminApproval | null
  idempotent: boolean
}

export interface AdminAbuseScanResponse {
  created: number
  updated: number
  candidates: number
  window_days: number
  bucket: string
  generated_at: string
  truncated: Record<string, boolean>
  audit_id: string
  summary: {
    total: number
    counts: Record<AdminAbuseStatus, number>
    by_severity: Record<AdminAbuseSeverity, number>
  }
}

export interface AdminBulkEntitlementChange {
  scope: 'plan' | 'role' | 'kill_switch'
  plan_family?: string
  role?: string
  feature_key: string
  /** Required for plan/role cells. */
  enabled?: boolean
  /** Required for kill-switch cells; true means killed/disabled. */
  disabled?: boolean
}

export interface AdminUserTimelineItem {
  id: string
  kind: 'subscription_history' | 'subscription' | 'payment' | 'refund' | 'webhook' | 'plan_change' | 'entitlement_change'
  occurred_at: string | null
  summary: string | null
  event_type: string | null
  source: string | null
  status: string | null
  previous_status: string | null
  plan_id: string | null
  previous_plan_id: string | null
  current_period_start: string | null
  current_period_end: string | null
  reason_code: string | null
  amount_minor: number | null
  currency: string | null
  provider: string | null
  reference: string | null
  admin_only: boolean
  details?: Record<string, unknown>
  subscription_id?: string | null
  payment_id?: string | null
  payment_method?: string | null
}

export interface AdminUserTimeline {
  items: AdminUserTimelineItem[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  order: 'desc'
  viewer_role: string
  restricted_kinds: string[]
  counts: Record<string, number>
  sources: {
    subscription_history: number
    subscriptions: number
    payments: number
    refunds: number
    webhooks: number
    plan_changes: number
    entitlement_changes: number
  }
  totals: {
    payments: {
      count: number
      total_minor: number
      paid_minor: number
      by_status: Array<{ status: string; count: number; amount_minor: number }>
      by_currency: Array<{ currency: string; count: number; amount_minor: number }>
    }
    refunds: {
      count: number
      total_minor: number
      succeeded_minor: number
      by_status: Array<{ status: string; count: number; amount_minor: number }>
      by_currency: Array<{ currency: string; count: number; amount_minor: number }>
    }
    payment_count: number
    payment_total_minor: number
    refund_count: number
    refund_total_minor: number
    gross_minor: number
    refunded_minor: number
    net_minor: number
    settled_net_minor: number
  }
}

export type AdminUserNoteVisibility = 'internal' | 'admin_only'

export interface AdminUserNote {
  id: string
  target_user_id: string
  author_user_id: string | null
  author_role: 'admin' | 'support'
  body: string
  tags: string[]
  visibility: AdminUserNoteVisibility
  version: number
  created_at: string | null
  updated_at: string | null
  edited_at: string | null
  updated_by: string | null
  deleted_at: string | null
  deleted_by: string | null
  delete_reason: string | null
  can_edit: boolean
  can_delete: boolean
  admin_only: boolean
  already_deleted?: boolean
}

export interface AdminUserNotesResponse {
  items: AdminUserNote[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  viewer_role: string
  available_tags: string[]
  retention: AdminUserNoteRetention
}

export interface AdminUserNoteRetention {
  soft_delete: boolean
  automatic_purge: boolean
  default_retention_days: number
  policy: string
}

export type FeedbackCategory =
  | 'bug'
  | 'feature_request'
  | 'ux'
  | 'performance'
  | 'billing'
  | 'other'

export type FeedbackStatus =
  | 'new'
  | 'triaged'
  | 'in_progress'
  | 'resolved'
  | 'closed'
  | 'duplicate'

export interface FeedbackCreateInput {
  category: FeedbackCategory
  message: string
  route?: string | null
  analytics_session_id?: string | null
  consent_anonymous_id?: string | null
  consent_session_id?: string | null
}

export interface FeedbackCreateResponse {
  id: string
  category: FeedbackCategory
  status: FeedbackStatus
  version: number
  created_at: string | null
}

export interface AdminFeedbackItem {
  id: string
  submitter_user_id: string | null
  tenant_id: string | null
  category: FeedbackCategory
  message: string
  status: FeedbackStatus
  assignee_user_id: string | null
  tags: string[]
  route: string | null
  analytics_session_id: string | null
  analytics_consent_granted: boolean
  consent_recorded_at: string | null
  replay_available: boolean
  replay_unavailable_reason: 'no_consent' | 'no_session' | null
  version: number
  created_at: string | null
  updated_at: string | null
  resolved_at: string | null
  resolved_by: string | null
}

export interface AdminFeedbackListResponse {
  items: AdminFeedbackItem[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  filters: Record<string, unknown>
  generated_at: string
}

export interface AdminFeedbackFilters {
  status?: FeedbackStatus | 'all'
  assignee?: string
  tag?: string
  category?: FeedbackCategory | 'all'
  tenant_id?: string
  start_date?: string
  end_date?: string
  search?: string
  limit?: number
  offset?: number
}

export interface AdminFeedbackUpdateInput {
  expected_version: number
  status?: FeedbackStatus
  assignee_user_id?: string | null
  tags?: string[]
  reason: string
  confirm?: boolean
}

export interface AdminUserTag {
  id: string
  target_user_id: string
  tag: string
  created_by: string | null
  created_by_role: 'admin' | 'support'
  created_at: string | null
  removed_at: string | null
  removed_by: string | null
  remove_reason: string | null
  can_remove: boolean
  created?: boolean
  already_removed?: boolean
}

export interface AdminUserTagsResponse {
  items: AdminUserTag[]
  total: number
  limit: number
  offset: number
  viewer_role: string
  retention: AdminUserNoteRetention
}

export type AdminUserSupportTimelineKind =
  | 'note'
  | 'role_change'
  | 'entitlement_change'
  | 'trial_change'
  | 'quota_change'
  | 'credential_revocation'
  | 'support_action'
  | 'pii_reveal'
  | 'plan_change'
  | 'refund'
  | 'refund_request'
  | 'subscription'
  | 'payment'
  | 'approval'

export interface AdminUserSupportTimelineItem {
  id: string
  kind: AdminUserSupportTimelineKind
  occurred_at: string | null
  summary: string | null
  event_type: string | null
  source: string | null
  actor_user_id: string | null
  actor_role: string | null
  status: string | null
  amount_minor: number | null
  currency: string | null
  reference: string | null
  admin_only: boolean
  details: Record<string, unknown>
}

export interface AdminUserSupportTimeline {
  items: AdminUserSupportTimelineItem[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  order: 'desc'
  viewer_role: string
  restricted_kinds: string[]
  kinds: AdminUserSupportTimelineKind[]
  counts: Record<string, number>
  sources: {
    notes: number
    admin_actions: number
    payments: number
    refunds: number
    refund_requests: number
    subscription_history: number
    approvals: number
  }
  retention: AdminUserNoteRetention
}

export interface AdminUserSupportBundle {
  notes: AdminUserNote[]
  note_count: number
  available_tags: string[]
  tags: AdminUserTag[]
  timeline: AdminUserSupportTimeline
  retention: AdminUserNoteRetention
}

export interface AdminUser360 {
  user: {
    id: string
    email: string | null
    name: string | null
    pii_masked: boolean
    role: UserRole
    subscription_plan: string | null
    subscription_status: string | null
    email_verified: boolean
    two_factor_enabled: boolean
    trial_used: boolean
    created_at: string | null
    updated_at: string | null
    public_username: string | null
    portfolio_enabled: boolean
    default_tenant_id: string | null
  }
  activation: {
    has_resume: boolean
    has_compile: boolean
    has_optimization: boolean
    has_export: boolean
    has_paid: boolean
    last_activity_at: string | null
  }
  usage: {
    events_30d: number
    actions: Array<{ action: string; count: number; last_at: string | null }>
    recent_events: Array<{ action: string; resource_type: string | null; created_at: string | null }>
  }
  production: {
    resumes: number
    recent_resumes: Array<{
      id: string
      title: string
      document_type: string | null
      created_at: string | null
      updated_at: string | null
    }>
    compilations: number
    successful_compilations: number
    failed_compilations: number
    last_compilation_at: string | null
    optimizations: number
    last_optimization_at: string | null
  }
  integrations: Record<string, boolean>
  billing: {
    subscriptions: Array<Record<string, unknown>>
    payments: Array<{
      id: string
      provider_payment_id: string | null
      amount: number
      currency: string
      status: string
      payment_method: string | null
      created_at: string | null
    }>
    refunds: Array<Record<string, unknown>>
    refund_requests: Array<{
      id: string
      payment_id: string
      status: string
      request_kind: 'refund' | 'goodwill'
      amount: number | null
      currency: string | null
      requested_at: string | null
      decided_at: string | null
      executed_at: string | null
    }>
    timeline?: AdminUserTimeline
  }
  timeline?: AdminUserTimeline
  support?: AdminUserSupportBundle
  security: {
    sessions: Array<{
      id: string
      created_at: string | null
      expires_at: string | null
      user_agent: string | null
    }>
    session_count: number
    passkey_count: number
    passkeys: Array<{
      id: string
      name: string | null
      device_type: string | null
      backed_up: boolean
      created_at: string | null
    }>
    byok_keys: Array<{
      id: string
      provider: string
      name: string | null
      is_active: boolean
      created_at: string | null
    }>
    developer_keys: Array<{
      id: string
      prefix: string
      name: string | null
      is_active: boolean
      request_count: number
      last_used_at: string | null
    }>
  }
  entitlements: {
    effective: Record<string, boolean>
    overrides: Record<string, { enabled: boolean }>
    available_features: Array<{
      key: string
      label: string
      category: string
      parent_key: string | null
    }>
    available: boolean
  }
  quota: AdminUserQuotaSnapshot
  trial: {
    trial_used: boolean
    eligible: boolean
    extended_until: string | null
    updated_at: string | null
    updated_by: string | null
    source: string
  }
  recent_admin_actions: AdminAuditEntry[]
}

export interface AdminCredentialRevokeResponse {
  kind: 'session' | 'passkey' | 'byok' | 'developer'
  item_id: string
  revoked: boolean
  already_revoked: boolean
}

export interface AdminUserQuotaDimension {
  used: number | null
  limit: number | null
  policy_available: boolean
  window: 'day' | 'month'
  period: string
  resets_at: string
}

export interface AdminUserQuotaSnapshot {
  period: string
  resets_at: string
  policy_available: boolean
  authority_available: boolean
  dimensions: Record<string, AdminUserQuotaDimension>
}

export interface AdminUserActionEffective {
  feature_key: string
  changed: boolean
  override: boolean
  before: { override: boolean | null }
  after: { override: boolean | null }
  effective: boolean
  available: boolean
  features: Record<string, boolean>
  entitlement?: { features: Record<string, boolean>; available: boolean }
  quota?: AdminUserQuotaSnapshot
}

export interface AdminUserTrialActionResult {
  changed: boolean
  days?: number
  device_trials_reset: number
  before: AdminUser360['trial']
  after: AdminUser360['trial']
  trial: AdminUser360['trial']
}

export type AdminUserPayment = AdminUser360['billing']['payments'][number]

export type AdminReceiptLineItemsState =
  | 'available'
  | 'not_exposed'
  | 'not_linked'
  | 'unconfigured'

export interface AdminReceiptLineItem {
  description: string
  quantity: number
  amount_minor: number | null
  currency: string | null
}

export type AdminReceiptInvoiceState =
  | 'available'
  | 'not_exposed'
  | 'not_linked'
  | 'unconfigured'

export interface AdminPaymentReceipt {
  payment_id: string
  user_id: string
  provider_payment_id: string | null
  amount_minor: number
  currency: string | null
  status: string
  paid_at: string | null
  line_items: AdminReceiptLineItem[]
  line_items_available: boolean
  line_items_state: AdminReceiptLineItemsState
  line_items_source: 'provider' | 'local'
  invoice_available: boolean
  invoice_state: AdminReceiptInvoiceState
  invoice_size_bytes: number | null
}

export interface AdminReceiptSearchItem {
  payment_id: string
  user_id: string
  provider: string
  provider_payment_id: string | null
  subscription_id: string | null
  amount_minor: number
  currency: string | null
  status: string
  payment_method: string | null
  created_at: string | null
  settled: boolean
  receipt_eligible: boolean
  provider_linked: boolean
}

export interface AdminReceiptSearchResult {
  match_type: 'payment_id' | 'subscription_id' | 'user_id' | 'email_hash'
  items: AdminReceiptSearchItem[]
  total: number
  limit: number
  truncated: boolean
}

export interface AdminReceiptSearchParams {
  payment_id?: string
  subscription_id?: string
  user_id?: string
  email_hash?: string
  limit?: number
}

export interface AdminSupportActionResult {
  action: 'verification_email' | 'password_reset' | 'payment_receipt'
  status: 'sent' | 'already_sent'
  delivery: 'accepted'
  target_user_id: string
  retry_after_seconds: number
  duplicate?: boolean
  idempotency_key?: string
  payment_id?: string
  line_items_count?: number
  line_items_source?: 'provider' | 'local'
  line_items_state?: AdminReceiptLineItemsState
  invoice_state?: AdminReceiptInvoiceState
  invoice_attached?: boolean
}

export interface AdminAuditEntry {
  id: string
  actor_user_id: string | null
  actor_email: string | null
  action: string
  target_type: string
  target_id: string | null
  reason: string | null
  request_id: string | null
  ip_address: string | null
  before: Record<string, unknown> | null
  after: Record<string, unknown> | null
  metadata: Record<string, unknown> | null
  created_at: string | null
}

export interface AdminAuditFilters {
  actor_user_id: string | null
  action: string | null
  target_type: string | null
  target_id: string | null
  created_after: string | null
  created_before: string | null
}

export interface AdminAuditList {
  items: AdminAuditEntry[]
  total: number
  limit: number
  next_cursor: string | null
  has_more: boolean
  filters: AdminAuditFilters
}

export interface AdminChangeHistoryFilters {
  key: string | null
  target_id: string | null
  actor_user_id: string | null
  action: string | null
  created_after: string | null
  created_before: string | null
}

export interface AdminChangeHistoryList {
  items: AdminAuditEntry[]
  total: number
  limit: number
  next_cursor: string | null
  has_more: boolean
  read_only: true
  target_types: string[]
  filters: AdminChangeHistoryFilters
}

// ---------------------------------------------------------------- //
//  Admin CSV/PDF exports and scheduled digest                      //
// ---------------------------------------------------------------- //

export type AdminExportReport = 'overview' | 'billing' | 'users' | 'audit'
export type AdminExportFormat = 'csv' | 'pdf'
export type AdminDigestFrequency = 'daily' | 'weekly' | 'monthly'
export type AdminDigestFormat = 'summary' | 'csv'

export interface AdminExportReportSpec {
  report: AdminExportReport
  label: string
  description: string
  filters: string[]
  formats: AdminExportFormat[]
  aliases?: string[]
}

export interface AdminExportHistoryItem {
  id: string
  export_id: string | null
  event: 'generated' | 'downloaded'
  created_at: string
  metadata: Record<string, unknown>
}

export interface AdminExportLimits {
  max_rows: number
  max_pdf_rows: number
  signed_url_ttl_minutes: number
  max_range_days: number
  minimum_users: number
  synchronous_row_threshold: number
}

export interface AdminDigestLastRun {
  status: 'sent' | 'failed' | string
  report?: string
  format?: string
  row_count?: number
  recipient_count?: number
  delivered_count?: number
  failed_count?: number
  error_class?: string
  finished_at?: string
}

export interface AdminExportDigestConfig {
  enabled: boolean
  frequency: AdminDigestFrequency
  recipient_user_ids: string[]
  recipient_count: number
  report: Exclude<AdminExportReport, 'audit'>
  format: AdminDigestFormat
  days: number
  start_date: string | null
  end_date: string | null
  filters: Record<string, string>
  configured_at: string | null
  updated: boolean
  schema_version: string
  last_run: AdminDigestLastRun | null
}

export interface AdminExportRecipient {
  user_id: string
  role: 'admin'
  is_self: boolean
}

export interface AdminExportsResponse {
  reports: AdminExportReportSpec[]
  limits: AdminExportLimits
  schema_version: string
  history: AdminExportHistoryItem[]
  digest: AdminExportDigestConfig
  privacy: {
    aggregate_only: boolean
    content_fields_excluded: string[]
  }
  generated_at: string
}

export interface AdminExportCreateRequest {
  report: AdminExportReport
  format: AdminExportFormat
  days?: number
  start_date?: string
  end_date?: string
  plan?: string
  compiler?: string
  status?: string
  role?: string
  action?: string
  target_type?: string
}

export interface AdminExportCreateResponse {
  export_id: string
  report: AdminExportReport
  format: AdminExportFormat
  delivery: 'signed_url'
  large_job: boolean
  download_url: string
  download_token: string
  expires_at: string
  schema_version: string
  row_cap: number
  row_count: number
  generated_at: string
  range: { days: number; start_date: string; end_date: string }
  filters: Record<string, string>
  metadata: {
    schema_version: string
    generated_at: string
    report: AdminExportReport
    format: AdminExportFormat
    range: { start_date: string; end_date: string; days: number }
    filters: Record<string, string>
    row_cap: number
    row_count: number
    minimum_users: number
    suppressed: boolean
    truncated: boolean
    notes: string[]
  }
}

export interface AdminExportDigestResponse extends AdminExportDigestConfig {
  available_recipients: AdminExportRecipient[]
}

export interface AdminExportDigestUpdateRequest {
  enabled: boolean
  frequency: AdminDigestFrequency
  recipient_user_ids: string[]
  report: Exclude<AdminExportReport, 'audit'>
  format: AdminDigestFormat
  days?: number
  start_date?: string
  end_date?: string
  plan?: string
  compiler?: string
  status?: string
  role?: string
  reason: string
  confirm: true
}

export interface AdminExportDigestDryRunResponse {
  sent: false
  dry_run: true
  subject: string
  text_body: string
  metadata: Record<string, unknown>
  recipient_user_ids: string[]
  recipient_count: number
  rejected_recipient_count: number
  schema_version: string
}

// ---------------------------------------------------------------- //
//  GDPR data-subject workflow                                      //
// ---------------------------------------------------------------- //

export type GdprRequestType = 'export' | 'deletion'
export type GdprRequestStatus =
  | 'pending'
  | 'legal_review'
  | 'approved'
  | 'processing'
  | 'ready'
  | 'completed'
  | 'failed'
  | 'rejected'
  | 'cancelled'
  | 'blocked'
  | 'expired'

export interface GdprRetentionException {
  category: string
  tables: string[]
  reason: string
  legal_basis: string
}

export type GdprCountStatus = 'counted' | 'not_counted' | 'count_failed'

export interface GdprTableResult {
  table: string
  step: string
  action: 'delete' | 'update' | 'anonymize' | 'retain' | 'scan'
  status: 'completed' | 'failed' | 'retained'
  rows_affected: number | null
  retained_rows?: number | null
  residual_rows?: number | null
  count_status?: GdprCountStatus
  description?: string
  error_code?: string
  reason?: string
  category?: string
}

export interface GdprDeletionPreviewRow {
  table: string
  step: string
  action: 'delete' | 'update' | 'anonymize' | 'retain'
  rows: number | null
  count_status: GdprCountStatus
  description?: string
  reason?: string
  category?: string
}

export interface GdprDeletionPreview {
  dry_run: boolean
  generated_at: string | null
  confirmation: string
  reauth_max_age_minutes: number
  session_created_at: string | null
  erase: GdprDeletionPreviewRow[]
  retain: GdprDeletionPreviewRow[]
  totals: {
    erase_rows: number
    erase_tables: number
    erase_counted_tables: number
    retain_rows: number
    retain_tables: number
    retain_counted_tables: number
  }
  existing_request: {
    id: string
    status: GdprRequestStatus
    created_at: string | null
  } | null
  retention_exceptions: GdprRetentionException[]
  notes: string[]
}

export interface GdprRequestSummary {
  id: string
  request_type: GdprRequestType
  status: GdprRequestStatus
  legal_review_status: 'not_required' | 'pending' | 'approved' | 'rejected'
  identity_verified: boolean
  reauthenticated_at: string | null
  confirmed_at: string | null
  legal_reviewed_at: string | null
  review_note: string | null
  legal_hold_blocked: boolean
  export_expires_at: string | null
  export_downloaded_at: string | null
  export_available: boolean
  failure_code: string | null
  failure_detail: string | null
  attempts: number
  failed_tables: string[]
  table_results: GdprTableResult[]
  retention_exceptions: GdprRetentionException[]
  created_at: string | null
  updated_at: string | null
  finished_at: string | null
  can_cancel: boolean
  // Admin list fields.
  user_id?: string | null
  user_email_masked?: string | null
  legal_reviewed_by?: string | null
  legal_hold_active?: boolean
}

export interface GdprPolicy {
  deletion_confirmation: string
  export_ttl_minutes: number
  reauth_max_age_minutes: number
  retention_exceptions: GdprRetentionException[]
  export_scope: { included: string[]; excluded: string[] }
}

export interface GdprExportResponse {
  request: GdprRequestSummary
  download_token: string
  download_path: string
  download_token_header: string
  expires_at: string | null
  reissued: boolean
}

export interface GdprDeletionResponse {
  request: GdprRequestSummary
  created: boolean
  retention_exceptions: GdprRetentionException[]
}

export interface GdprRequestList {
  items: GdprRequestSummary[]
  total: number
  limit?: number
  offset?: number
}

export type LegalScopeType = 'user' | 'resume' | 'payment'
export type LegalExportStatus = 'ready' | 'downloaded' | 'expired' | 'revoked' | 'failed'

export interface LegalCase {
  id: string
  case_number: string
  title: string
  description: string | null
  created_by: string
  created_by_email: string | null
  created_at: string | null
  immutable: boolean
}

export interface LegalHold {
  id: string
  case_id: string
  user_id: string
  user_email_masked: string | null
  scope_type: LegalScopeType
  scope_id: string
  active: boolean
  reason: string
  placed_by: string
  placed_email: string | null
  placed_at: string | null
  released_by: string | null
  released_email: string | null
  released_at: string | null
  release_reason: string | null
}

export interface LegalCaseExport {
  id: string
  case_id: string
  status: LegalExportStatus
  stored_status?: LegalExportStatus
  reason: string
  created_by: string
  created_by_email: string | null
  created_at: string | null
  expires_at: string | null
  expired: boolean
  downloaded_at: string | null
  downloaded_by: string | null
  downloaded_email: string | null
  revoked_at: string | null
  revoked_by: string | null
  revoked_email: string | null
  revoke_reason: string | null
  payload_sha256: string | null
  bundle_sha256: string | null
  size_bytes: number | null
  scope_snapshot: Array<Record<string, unknown>>
  row_counts: Record<string, unknown>
  failure_code: string | null
  single_use: boolean
}

export interface LegalCaseDetail extends LegalCase {
  holds: LegalHold[]
  active_holds: LegalHold[]
  exports: LegalCaseExport[]
}

export interface LegalCaseList {
  items: LegalCase[]
  total: number
  limit?: number
  offset?: number
}

export interface LegalCaseExportIssueResponse {
  export: LegalCaseExport
  download_token: string
  download_token_header: string
  download_path: string
  expires_at: string | null
}

export interface AdminActivationStep {
  key: string
  label: string
  count: number
  from_previous: number
  from_signup: number
  drop_off?: number
  drop_off_pct?: number
  median_seconds_from_previous?: number | null
  median_days_from_previous?: number | null
}

export interface AdminActivationSegment {
  label: string
  users: number
  steps: Record<string, number>
  windows?: Record<string, Record<string, number>>
}

export interface AdminActivationWindow {
  window_days: number
  cohort_size: number
  steps: AdminActivationStep[]
}

export interface AdminActivationResponse {
  period_days: number
  activation_window_days: number
  cohort_size: number
  steps: AdminActivationStep[]
  windows?: Record<string, AdminActivationWindow>
  by_plan: AdminActivationSegment[]
  by_provider: AdminActivationSegment[]
  by_signup_cohort?: AdminActivationSegment[]
  signup_funnel?: AdminSignupFunnel
  suppressed_segments?: Record<string, number>
  minimum_segment_size?: number
  milestone_definitions?: Array<{
    key: string
    label: string
    source: string
    definition: string
  }>
  reconciliation?: Record<string, { source: string; users: number }>
  generated_at: string
}

export interface AdminLandingConversionRow {
  // Grouped rows only carry the labels for the dimensions they group by.
  page_key?: string | null
  page_label?: string
  missing_page_key?: boolean
  experiment?: string | null
  experiment_label?: string
  missing_experiment?: boolean
  variant?: string | null
  variant_label?: string
  missing_variant?: boolean
  device_class?: 'mobile' | 'tablet' | 'desktop' | 'unknown'
  device_label?: string
  visits: number
  trial_starts: number
  registrations: number
  subscriptions: number
  sample_size: number
  conversion_rate: number
  trial_conversion_rate: number
  subscription_conversion_rate: number
}

export interface AdminLandingConversionResponse {
  days: number
  period: { start: string; end: string; timezone: string }
  minimum_segment_size: number
  summary: {
    period_days: number
    funnel_steps: {
      landing_visits: number
      trial_starts: number
      registrations: number
      subscriptions: number
      paid_conversions?: number
    }
    conversion_rates: {
      landing_to_trial: number
      trial_to_registration: number
      registration_to_subscription: number
      overall_conversion: number
    }
    sample_sizes: {
      landing_visits: number
      trial_starts: number
      registrations: number
      subscriptions: number
    }
    paid_basis?: string
    comped_subscriptions?: number
    attribution: {
      model: string
      attributed_trial_starts: number
      attributed_registrations: number
      unattributed_trial_starts: number
      unattributed_registrations: number
      registration_coverage_pct: number
      description: string
    }
  }
  cohort?: AdminAnalyticsCohort
  by_device: AdminLandingConversionRow[]
  by_page: AdminLandingConversionRow[]
  by_page_variant: AdminLandingConversionRow[]
  by_page_variant_device: AdminLandingConversionRow[]
  suppressed_cells: number
  truncated_cells: number
  supported_page_keys: string[]
  variant_labels: {
    missing: string
    missing_experiment: string
    missing_page: string
    unknown_device: string
  }
  notes: string[]
  generated_at: string
}

export interface AdminOnboardingStepRow {
  step_key: string
  label: string
  step_index: number | null
  views: number | null
  unique_viewers: number | null
  completions: number | null
  unique_completers: number | null
  skips: number | null
  unique_skippers: number | null
  abandoned_accounts: number | null
  drop_off_rate: number | null
  completion_rate: number | null
  skip_rate: number | null
  median_duration_seconds: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminOnboardingSegmentRow {
  dimension: 'plan' | 'provider'
  key: string
  label: string
  accounts: number | null
  views: number | null
  completions: number | null
  skips: number | null
  drop_off_rate: number | null
  completion_rate: number | null
  skip_rate: number | null
  median_duration_seconds: number | null
  suppressed: boolean
  suppressed_cells: string[]
  steps: AdminOnboardingStepRow[]
}

export interface AdminOnboardingSummary {
  accounts: number | null
  views: number | null
  step_completions: number | null
  completions: number | null
  skips: number | null
  terminal_accounts: number | null
  abandoned_accounts: number | null
  completion_rate: number | null
  skip_rate: number | null
  drop_off_rate: number | null
  median_duration_seconds: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminOnboardingReconciliation {
  completed_accounts: number | null
  skipped_accounts: number | null
  terminal_accounts: number | null
  preference_on_accounts: number | null
  reconciled_accounts: number | null
  missing_preference_accounts: number | null
  preference_without_terminal_accounts: number | null
  reconciled_rate: number | null
  suppressed: boolean
  suppressed_cells: string[]
  definition: string
}

export interface AdminOnboardingAnalyticsResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  period: { start: string; end: string; timezone: string }
  minimum_cohort_size: number
  flow_version: string | null
  available_flow_versions: Array<{
    flow_version: string
    events: number | null
    suppressed: boolean
    suppressed_cells: string[]
  }>
  summary: AdminOnboardingSummary
  steps: AdminOnboardingStepRow[]
  completion_reconciliation: AdminOnboardingReconciliation
  by_plan: AdminOnboardingSegmentRow[]
  by_provider: AdminOnboardingSegmentRow[]
  suppressed_segments: Record<'plan' | 'provider', number>
  suppressed_rows: number
  suppressed_cells: number
  truncated_segments: Record<'plan' | 'provider', number>
  truncated_events: boolean
  notes: string[]
  generated_at: string
}

export interface AdminPrivacyBreakdownRow {
  value: string
  label: string
  page_views: number | null
  sessions: number | null
  signups: number | null
  signup_conversion: number | null
  suppressed_cells: string[]
}

export interface AdminPrivacyBreakdownDimension {
  key: 'device' | 'browser' | 'os' | 'country'
  label: string
  supported_values: string[] | null
  rows: AdminPrivacyBreakdownRow[]
  suppressed_rows: number
  truncated_rows: number
  unknown_label: string
}

export interface AdminPrivacyBreakdownResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  period: { start: string; end: string; timezone: string }
  minimum_cohort_size: number
  summary: {
    page_views: number
    sessions: number
    signups: number | null
    signup_conversion: number | null
    suppressed_cells: string[]
  }
  signup_attribution: {
    attributed: number | null
    unattributed: number | null
    description: string
  }
  dimensions: {
    device: AdminPrivacyBreakdownDimension
    browser: AdminPrivacyBreakdownDimension
    os: AdminPrivacyBreakdownDimension
    country: AdminPrivacyBreakdownDimension
  }
  suppressed_rows: number
  suppressed_cells: number
  truncated_rows: number
  truncated_page_views: boolean
  notes: string[]
  generated_at: string
}

export type AdminConsentDecisionKey = 'granted' | 'denied' | 'withdrawn'

export interface AdminConsentCountRow {
  granted: number | null
  denied: number | null
  withdrawn: number | null
  total: number | null
  unique_sessions: number | null
  suppressed_cells: string[]
}

export interface AdminConsentDayRow extends AdminConsentCountRow {
  date: string
}

export type AdminConsentSurfaceKey =
  | 'banner'
  | 'privacy_choices'
  | 'privacy_page'
  | 'settings'
  | 'footer'
  | 'other'
  | 'unknown'

export interface AdminConsentSurfaceRow extends AdminConsentCountRow {
  surface: AdminConsentSurfaceKey
  label: string
}

export interface AdminConsentAnalyticsResponse {
  days: number
  period: { start: string; end: string; timezone: string }
  minimum_cohort_size: number
  summary: AdminConsentCountRow & {
    consent_coverage_pct: number | null
  }
  by_day: AdminConsentDayRow[]
  by_surface: AdminConsentSurfaceRow[]
  counts_by_day: AdminConsentDayRow[]
  counts_by_surface: AdminConsentSurfaceRow[]
  withdrawal_trend: {
    current: number | null
    previous: number | null
    absolute_delta: number | null
    percent_delta: number | null
    baseline_zero: boolean
    suppressed: boolean
    current_days: number
    previous_days: number
    description: string
  }
  replay_coverage: {
    eligible_sessions: number | null
    sessions_with_consent: number | null
    coverage_pct: number | null
    suppressed: boolean
    definition: string
    posthog_capture: string
  }
  suppressed_rows: number
  suppressed_cells: number
  truncated_surfaces: number
  truncated_events: boolean
  notes: string[]
  generated_at: string
}

export type SurveyKind = 'nps' | 'csat'

export type SurveyStatus = 'draft' | 'active' | 'paused' | 'archived'

export interface EligibleSurvey {
  id: string
  key: string
  name: string
  prompt: string
  kind: SurveyKind
  trigger_event: string
  surface: string
  cooldown_days: number
  display_cap: number
  version: number
  score_min: number
  score_max: number
}

export interface EligibleSurveysResponse {
  surveys: EligibleSurvey[]
  total: number
  minimum_sample: number
  generated_at: string
}

export interface SurveyResponseInput {
  survey_key?: string
  score: number
  trigger_event?: string
  surface?: string
  consent_anonymous_id?: string | null
  consent_session_id?: string | null
}

export interface SurveyResponseResult {
  accepted: boolean
  survey_id: string
  survey_key: string
  kind: SurveyKind
  score: number
  created_at: string
}

export interface SurveyDismissInput {
  snooze_days?: number
}

export interface SurveyDismissResult {
  dismissed: boolean
  survey_id: string
  dismissed_at: string
  snoozed_until: string | null
}

export interface AdminSurveyDefinition {
  id: string
  key: string
  name: string
  prompt: string
  kind: SurveyKind
  status: SurveyStatus
  target_plan_families: string[]
  target_feature_keys: string[]
  trigger_event: string
  surface: string
  cooldown_days: number
  display_cap: number
  version: number
  created_by: string | null
  updated_by: string | null
  created_at: string | null
  updated_at: string | null
  activated_at: string | null
  archived_at: string | null
}

export interface AdminSurveyCatalog {
  kinds: SurveyKind[]
  statuses: SurveyStatus[]
  plan_families: string[]
  feature_keys: string[]
  trigger_events: string[]
  surfaces: string[]
  minimum_sample: number
  limits: Record<string, [number, number]>
}

export interface AdminSurveyListResponse {
  surveys: AdminSurveyDefinition[]
  total: number
  limit: number
  offset: number
  catalog: AdminSurveyCatalog
  generated_at: string
}

export interface AdminSurveyCreateInput {
  key: string
  name: string
  prompt: string
  kind: SurveyKind
  status?: 'draft' | 'active' | 'paused'
  target_plan_families?: string[]
  target_feature_keys?: string[]
  trigger_event?: string
  surface?: string
  cooldown_days?: number
  display_cap?: number
  reason: string
}

export interface AdminSurveyUpdateInput {
  expected_version: number
  reason: string
  key?: string
  name?: string
  prompt?: string
  kind?: SurveyKind
  status?: SurveyStatus
  target_plan_families?: string[]
  target_feature_keys?: string[]
  trigger_event?: string
  surface?: string
  cooldown_days?: number
  display_cap?: number
}

export interface AdminSurveyArchiveInput {
  expected_version: number
  reason: string
}

export interface AdminSurveyAggregateRow {
  kind: SurveyKind
  sample_size: number | null
  suppressed: boolean
  suppressed_cells: string[]
  empty?: boolean
  promoters?: number | null
  passives?: number | null
  detractors?: number | null
  promoter_pct?: number | null
  passive_pct?: number | null
  detractor_pct?: number | null
  nps_score?: number | null
  score_1?: number | null
  score_2?: number | null
  score_3?: number | null
  score_4?: number | null
  score_5?: number | null
  score_counts?: Record<string, number | null>
  average_score?: number | null
  average?: number | null
  top2_box_pct?: number | null
  top2_box?: number | null
  top2_box_count?: number | null
  date?: string
  plan_family?: string
  feature_key?: string | null
  feature_label?: string
  survey_id?: string
  survey_key?: string
  survey_name?: string
}

export interface AdminSurveyAnalyticsResponse {
  days: number
  period: { start: string; end: string; timezone: string; half_open: boolean }
  filters: {
    survey_id: string | null
    kind: SurveyKind | null
    plan_family: string | null
    feature_key: string | null
  }
  minimum_sample: number
  minimum_cohort_size: number
  summary: {
    nps: AdminSurveyAggregateRow
    csat: AdminSurveyAggregateRow
    total_responses: number | null
    sample_size: number | null
  }
  nps: AdminSurveyAggregateRow
  csat: AdminSurveyAggregateRow
  total_responses: number | null
  trends: {
    nps: AdminSurveyAggregateRow[]
    csat: AdminSurveyAggregateRow[]
  }
  by_day: AdminSurveyAggregateRow[]
  by_plan: AdminSurveyAggregateRow[]
  plan_breakdown: AdminSurveyAggregateRow[]
  by_feature: AdminSurveyAggregateRow[]
  feature_breakdown: AdminSurveyAggregateRow[]
  by_survey: AdminSurveyAggregateRow[]
  suppressed: boolean
  suppressed_cells: number
  suppressed_rows: number
  truncated_responses: boolean
  definitions: { nps: string; csat: string }
  notes: string[]
  generated_at: string
}

export type AdminLocalizationLocale = 'en' | 'hi' | 'mr' | 'te' | 'pa' | 'bn'

export interface AdminLocalizationSummary {
  active_users: number | null
  page_views: number | null
  feature_events: number | null
  locale_switches: number | null
  missing_keys: number | null
  fallback_en: number | null
  suppressed_cells: string[]
}

export interface AdminLocalizationLocaleRow {
  locale: AdminLocalizationLocale
  ui_locale: AdminLocalizationLocale
  label: string
  active_users: number | null
  page_views: number | null
  feature_events: number | null
  locale_switches: number | null
  missing_keys: number | null
  fallback_en: number | null
  events: number | null
  switches_per_100_active_users: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminLocalizationSwitchRateRow {
  locale: AdminLocalizationLocale
  ui_locale: AdminLocalizationLocale
  label: string
  locale_switches: number | null
  active_users: number | null
  switches_per_100_active_users: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminLocalizationMessageErrorRow {
  locale: AdminLocalizationLocale
  ui_locale: AdminLocalizationLocale
  label: string
  message_key: string
  reason: string
  missing_key: number | null
  fallback_en: number | null
  total: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminLocalizationGapRow {
  locale: AdminLocalizationLocale
  ui_locale: AdminLocalizationLocale
  label: string
  message_key: string
  missing_key: number | null
  fallback_en: number | null
  total: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminLocalizationAnalyticsResponse {
  days: number
  period: { start: string; end: string; timezone: string }
  cohort?: AdminAnalyticsCohort
  minimum_cohort_size: number
  supported_locales: AdminLocalizationLocale[]
  locale_labels: Record<string, string>
  summary: AdminLocalizationSummary
  by_locale: AdminLocalizationLocaleRow[]
  locale_switch_rate: AdminLocalizationSwitchRateRow[]
  message_errors: AdminLocalizationMessageErrorRow[]
  coverage_gaps: AdminLocalizationGapRow[]
  suppressed_rows: number
  suppressed_cells: number
  truncated_events: boolean
  definitions: Record<string, string>
  notes: string[]
  generated_at: string
}

export interface AdminFlagExposureMetricCell {
  numerator: number | null
  denominator: number | null
  rate_pct: number | null
  suppressed: boolean
}

export interface AdminFlagExposureMetric {
  key: string
  label: string
  kind: 'outcome' | 'guardrail'
  direction: 'up' | 'down'
  definition: string
  treatment: AdminFlagExposureMetricCell
  control: AdminFlagExposureMetricCell
  difference_pp: number | null
  comparable: boolean
}

export interface AdminFlagExposureGroup {
  variant: 'treatment' | 'control'
  label: string
  exposure_events: number | null
  sample_size: number | null
  right_censored_subjects: number | null
  suppressed: boolean
  suppression_reason: string | null
}

export interface AdminFlagExposureWindow {
  days: number
  start_date: string
  end_date: string
  groups: {
    treatment: AdminFlagExposureGroup
    control: AdminFlagExposureGroup
  }
  metrics: AdminFlagExposureMetric[]
  guardrails: AdminFlagExposureMetric[]
  suppressed: boolean
}

export interface AdminFlagExposureFlag {
  key: string
  label: string
  description: string | null
  enabled: boolean
  outcome_horizon_days: number
  minimum_group_size: number
  windows: Record<string, AdminFlagExposureWindow>
}

export interface AdminFlagExposureDefinition {
  key: string
  label: string
  kind: 'outcome' | 'guardrail'
  direction: 'up' | 'down'
  definition: string
}

export interface AdminFlagExposureResponse {
  flags: AdminFlagExposureFlag[]
  windows: number[]
  minimum_group_size: number
  outcome_horizon_days: number
  metric_definitions: AdminFlagExposureDefinition[]
  guardrail_metric_keys: string[]
  claim: {
    causality: 'descriptive_only'
    preregistered_metric: string | null
    preregistered_metrics: Record<string, string>
    message: string
  }
  notes: string[]
  generated_at: string
}

export type AdminCohortStatus =
  | 'never_synced'
  | 'synced'
  | 'stale'
  | 'error'
  | 'below_minimum'

export interface AdminCohortFlag {
  key: string
  label: string
  enabled: boolean
}

export interface AdminCohort {
  id: string
  key: string
  name: string
  description: string | null
  tenant_id: string | null
  tenant_slug: string | null
  posthog_cohort_id: string | null
  minimum_size: number
  stale_after_seconds: number
  status: AdminCohortStatus
  is_stale: boolean
  size: number | null
  size_suppressed: boolean
  suppression_note: string | null
  last_sync_attempt_at: string | null
  last_synced_at: string | null
  last_sync_error: string | null
  created_at: string | null
  updated_at: string | null
  flags: AdminCohortFlag[]
  evaluation_allowed: boolean
  exposures_30d: number | null
  exposures_30d_suppressed: boolean
  consent_basis: string
}

export interface AdminCohortSummary {
  total: number
  synced: number
  stale: number
  error: number
  never_synced: number
  below_minimum: number
  with_flag_mappings: number
  without_flag_mappings: number
  evaluation_allowed: number
}

export interface AdminCohortListResponse {
  cohorts: AdminCohort[]
  summary: AdminCohortSummary
  minimum_size: number
  exposure_lookback_days: number
  consent_basis: string
  aggregate_only: boolean
  member_identifiers_returned: boolean
}

export interface AdminCohortCreatePayload {
  key: string
  name: string
  description?: string | null
  tenant_id?: string | null
  posthog_cohort_id?: string | null
  minimum_size?: number
  stale_after_seconds?: number
  reason: string
  confirm: true
}

export interface AdminCohortSyncPayload {
  members: string[]
  error_code?: string | null
  posthog_cohort_id?: string | null
  reason: string
  confirm: true
}

export interface AdminCohortEvaluationResult {
  key: string
  enabled: boolean
  reason:
    | 'cohort_match'
    | 'not_in_cohort'
    | 'flag_disabled'
    | 'no_cohort_mapping'
    | 'sync_not_current'
    | 'consent_required'
    | 'unknown_flag'
  exposure_recorded: boolean
}

export interface AdminCohortEvaluationResponse {
  evaluated_at: string
  window: string
  consent_required: boolean
  exposure_recorded: number
  results: AdminCohortEvaluationResult[]
}

export interface AdminExperimentVariant {
  key: string
  label: string
  weight: number
  flag_enabled: boolean | null
}

export interface AdminExperimentSampleVariant {
  variant: string
  label: string
  sample_size: number | null
  suppressed: boolean
  minimum_sample: number
}

export interface AdminExperimentSample {
  variants: AdminExperimentSampleVariant[]
  sample_size: number | null
  minimum_sample_per_variant: number
  minimum_sample_met: boolean
  suppressed: boolean
}

export interface AdminExperiment {
  id: string
  key: string
  name: string
  hypothesis: string
  primary_metric: string
  guardrail_metrics: string[]
  variants: AdminExperimentVariant[]
  flag_key: string | null
  posthog_insight_url: string | null
  minimum_sample_per_variant: number
  status: 'preregistered' | 'running' | 'stopped'
  registration_hash: string
  registration_intact: boolean
  started_at: string | null
  stopped_at: string | null
  stop_reason: string | null
  created_at: string | null
  updated_at: string | null
  sample: AdminExperimentSample
  results_ready: boolean
  reverted_assignments?: number
}

export interface AdminExperimentMetricCell {
  numerator: number | null
  denominator: number | null
  rate_pct: number | null
  suppressed: boolean
}

export interface AdminExperimentComparison {
  variant: string
  variant_label: string
  control_variant: string
  control_label: string
  lift_pp: number | null
  relative_lift_pct: number | null
  ci_low_pp: number | null
  ci_high_pp: number | null
  confidence_level: number
  comparable: boolean
  suppressed: boolean
  method: string
  approximate: boolean
}

export interface AdminExperimentMetric {
  key: string
  label: string
  kind: 'outcome' | 'guardrail'
  direction: 'up' | 'down'
  definition: string
  cells: Record<string, AdminExperimentMetricCell>
  comparisons: AdminExperimentComparison[]
  ready: boolean
  suppressed: boolean
}

export interface AdminExperimentClaim {
  policy: string
  causality: string
  confidence_level: number
  peeking: string
  winner: string
  automatic_rollout: boolean
  multiple_looks_corrected: boolean
}

export interface AdminExperimentCatalog {
  primary_metrics: AdminFlagExposureDefinition[]
  guardrail_metrics: AdminFlagExposureDefinition[]
  metric_definitions: AdminFlagExposureDefinition[]
  operational_flags: string[]
  statuses: string[]
  minimum_sample_floor: number
  minimum_group_size: number
  outcome_horizon_days: number
  posthog_hosts: string[]
  claim: AdminExperimentClaim
  notes: string[]
}

export interface AdminExperimentListResponse {
  experiments: AdminExperiment[]
  total: number
  limit: number
  offset: number
  statuses: string[]
  minimum_group_size: number
  outcome_horizon_days: number
  catalog: AdminExperimentCatalog
  generated_at: string
}

export interface AdminExperimentResults {
  experiment: AdminExperiment
  analysis_window: {
    started_at: string | null
    stopped_at: string | null
    as_of: string
    analysis_end: string
    outcome_horizon_days: number
  }
  sample: AdminExperimentSample
  ready: boolean
  primary_metric: AdminExperimentMetric
  guardrails: AdminExperimentMetric[]
  claim: AdminExperimentClaim
  message: string
  notes: string[]
  generated_at: string
}

export interface AdminExperimentCreateInput {
  key: string
  name: string
  hypothesis: string
  primary_metric: string
  guardrail_metrics: string[]
  variants: Array<{
    key: string
    label: string
    weight: number
    flag_enabled?: boolean | null
  }>
  flag_key?: string | null
  posthog_insight_url?: string | null
  minimum_sample_per_variant: number
  reason: string
}

export type AdminPostHogPlanFamily = 'free' | 'basic' | 'pro' | 'byok' | 'team'

export interface AdminPostHogTargeting {
  plans: AdminPostHogPlanFamily[]
  features: string[]
  source: 'posthog_flag_filters' | 'none'
}

export interface AdminPostHogGuardrailPolicy {
  key: string
  label: string
  direction: 'up' | 'down'
  definition: string
}

export interface AdminPostHogCatalog {
  plan_families: AdminPostHogPlanFamily[]
  guardrail_policy: AdminPostHogGuardrailPolicy[]
  minimum_sample: number
  minimum_group_size: number
  pagination: {
    default_limit: number
    max_limit: number
    max_offset: number
  }
  privacy: {
    aggregate_only: boolean
    free_text_withheld: boolean
    personal_api_key_exposed: boolean
    replay_secrets_exposed: boolean
    pii_fields_accepted: string[]
  }
}

export interface AdminPostHogStatus {
  configured: boolean
  status: 'configured' | 'not_configured'
  personal_api_key_configured: boolean
  project_id_configured: boolean
  project_id: string | null
  api_host: string | null
  api_host_valid: boolean
  missing: string[]
  required_env: string[]
  links: {
    project: string
    surveys: string
    experiments: string
  } | null
  minimum_sample: number
  guardrail_policy: AdminPostHogGuardrailPolicy[]
  privacy: {
    aggregate_only: boolean
    free_text_withheld: boolean
    personal_api_key_exposed: boolean
    replay_secrets_exposed: boolean
  }
  generated_at: string
}

export interface AdminPostHogEmbedChartPoint {
  label: string
  value: number
}

export interface AdminPostHogEmbedChartSeries {
  name: string
  points: AdminPostHogEmbedChartPoint[]
  last?: number
  total?: number
}

export interface AdminPostHogEmbedChartItem {
  label: string
  value: number
}

export interface AdminPostHogEmbedChart {
  status: 'ok' | 'unavailable' | 'unsupported_type' | 'not_fetched'
  kind?: 'series' | 'bar' | 'metric'
  series?: AdminPostHogEmbedChartSeries[]
  items?: AdminPostHogEmbedChartItem[]
  value?: number
  error_code?: string | null
  truncated?: boolean
}

export interface AdminPostHogEmbedInsight {
  id: string | null
  short_id: string | null
  name: string
  description: string | null
  type: string
  updated_at: string | null
  last_refresh: string | null
  chart: AdminPostHogEmbedChart
}

export interface AdminPostHogEmbedDashboard {
  key: string
  dashboard_id: string
  label: string
  description: string | null
  name: string
  created_at: string | null
  updated_at: string | null
  insights: AdminPostHogEmbedInsight[]
  insight_count: number
  total_insights: number
  insights_truncated: boolean
  chart_insights_limit: number
  chart_insights_truncated: boolean
  posthog_url: string | null
  fallback_url: string | null
  native_panel: boolean
}

export interface AdminPostHogEmbedsResponse {
  status: 'ok'
  enabled: boolean
  generated_at: string
  dashboard_count: number
  dashboards: AdminPostHogEmbedDashboard[]
  embed_policy: {
    native_only: boolean
    public_sharing_used: boolean
    iframe_allowed: boolean
    posthog_js_used: boolean
    personal_api_key_exposed: boolean
    pii_fields_accepted: string[]
    csp_frame_src_changed: boolean
    charts_native: boolean
    chart_data_projected_server_side: boolean
    chart_raw_labels_included: boolean
    chart_queries_included: boolean
    chart_insights_limit: number
  }
}

export interface AdminPostHogCdpLifecycleEvent {
  event: string
  properties: string[]
}

export interface AdminPostHogCdpDeliverySeries {
  name: string
  points: number
  total: number | null
  last: number | null
}

export interface AdminPostHogCdpDelivery {
  status: 'ok' | 'unknown'
  series: AdminPostHogCdpDeliverySeries[]
  total: number | null
  points: number
  succeeded?: number | null
  failed?: number | null
  filtered?: number | null
  reason_code?: string | null
}

export interface AdminPostHogCdpDestination {
  id: string
  name: string
  type: string
  enabled: boolean
  approved: boolean
  updated_at: string | null
  delivery: AdminPostHogCdpDelivery
}

export interface AdminPostHogCdpQueue {
  pending: number
  processing: number
  completed: number
  failed: number
  total: number
  oldest_pending_age_seconds: number | null
  oldest_processing_age_seconds: number | null
  oldest_failed_age_seconds: number | null
  last_error_code: string | null
}

export interface AdminPostHogCdpStatus {
  status: 'disabled' | 'configured' | 'not_configured'
  enabled: boolean
  configured: boolean
  privacy_api_key_configured: boolean
  project_id: string | null
  api_host: string | null
  approved_destination_ids: string[]
  approved_destination_count: number
  approved_destinations_valid: boolean
  config_error: string | null
  missing: string[]
  required_env: string[]
  privacy_key_repr_hidden: boolean
  broad_admin_key_used_for_writes: boolean
  destinations_status: 'ok' | 'not_configured' | 'error'
  destinations_error_code: string | null
  destinations: AdminPostHogCdpDestination[]
  fallback_url: string | null
  lifecycle_events: AdminPostHogCdpLifecycleEvent[]
  queue: AdminPostHogCdpQueue
  generated_at: string
  read_only: boolean
  destination_setup: string
  destination_control?: string
  secrets_exposed: boolean
}

export interface AdminPostHogCdpDestinationDisableResult {
  id: string
  enabled: false
  changed: boolean
  updated_at: string | null
}

export interface AnalyticsOptOutResponse {
  status: 'accepted'
  action: 'opt_out'
  queued: boolean
}

export interface AdminPostHogSurveyQuestion {
  id: string
  type: string
  question: string | null
  description: string | null
  choices: Array<{ index: number; label: string }>
  required: boolean
}

export interface AdminPostHogSurvey {
  id: string | null
  name: string
  description: string | null
  type: string
  status: string
  archived: boolean
  start_date: string | null
  end_date: string | null
  created_at: string | null
  linked_flag_key: string | null
  targeting: AdminPostHogTargeting
  questions: AdminPostHogSurveyQuestion[]
  question_count: number
  posthog_url: string | null
}

export interface AdminPostHogSurveyListResponse {
  surveys: AdminPostHogSurvey[]
  count: number
  upstream_count: number | null
  filtered_out: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  filters: {
    status: string | null
    search: string | null
    plan: string | null
    feature: string | null
  }
  catalog: AdminPostHogCatalog
  generated_at: string
}

export interface AdminPostHogSurveyResponseQuestion {
  question_id: string
  question_type: string
  answered: number | null
  answered_suppressed: boolean
  numeric_answers: number | null
  numeric_answers_suppressed: boolean
  boolean_answers: number | null
  boolean_answers_suppressed: boolean
  text_answers_withheld: number | null
  text_answers_withheld_suppressed: boolean
  score_counts: Record<string, number>
  score_counts_suppressed: boolean
}

export interface AdminPostHogSurveyResponsesSummary {
  mode: 'aggregate_only'
  survey_id: string
  limit: number
  offset: number
  returned: number | null
  returned_suppressed: boolean
  respondents: number | null
  respondents_suppressed: boolean
  page_suppressed: boolean
  has_more: boolean
  questions: AdminPostHogSurveyResponseQuestion[]
  suppressed_questions: number | null
  suppressed_questions_suppressed: boolean
  text_answers_withheld: number | null
  text_answers_withheld_suppressed: boolean
  free_text_withheld: boolean
  row_level_fields_withheld: string[]
  generated_at: string
}

export interface AdminPostHogExperimentVariant {
  key: string
  name: string | null
  rollout_percentage: number | null
}

export interface AdminPostHogExperimentMetric {
  name: string
  metric_type: string
  role: 'primary' | 'secondary'
}

export interface AdminPostHogExperiment {
  id: string | null
  name: string
  description: string | null
  status: string
  type: string
  archived: boolean
  start_date: string | null
  end_date: string | null
  created_at: string | null
  updated_at: string | null
  feature_flag_key: string | null
  targeting: AdminPostHogTargeting
  variants: AdminPostHogExperimentVariant[]
  metrics: AdminPostHogExperimentMetric[]
  secondary_metrics: AdminPostHogExperimentMetric[]
  guardrails: string[]
  conclusion: string | null
  posthog_url: string | null
}

export interface AdminPostHogExperimentListResponse {
  experiments: AdminPostHogExperiment[]
  count: number
  upstream_count: number | null
  filtered_out: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  filters: {
    status: string | null
    search: string | null
    plan: string | null
    feature: string | null
  }
  catalog: AdminPostHogCatalog
  generated_at: string
}

export interface AdminPostHogMutationResult {
  item_type: 'survey' | 'experiment'
  action: 'paused' | 'stopped'
  item: AdminPostHogSurvey | AdminPostHogExperiment
}

export interface AdminPostHogSamplePlanRow {
  plan_family: string
  exposure: number | null
  completion: number | null
  dismissal: number | null
  raw_present: boolean
  suppressed: boolean
}

export interface AdminPostHogSampleFeatureRow {
  feature_key: string
  exposure: number | null
  completion: number | null
  dismissal: number | null
  suppressed: boolean
}

export interface AdminPostHogSampleItem {
  item_type: 'survey' | 'experiment'
  item_id: string
  sample_size: number | null
  exposures: number | null
  completions: number | null
  dismissals: number | null
  completion_rate_pct: number | null
  minimum_sample: number
  minimum_sample_met: boolean
  suppressed: boolean
  plans: AdminPostHogSamplePlanRow[]
  features: AdminPostHogSampleFeatureRow[]
  score_avg: number | null
  scores_suppressed: boolean
  last_recorded_at: string | null
}

export interface AdminPostHogSamplesResponse {
  days: number
  period: { start: string; end: string; timezone: string }
  minimum_sample: number
  items: AdminPostHogSampleItem[]
  item_count: number
  suppressed_items: number
  items_truncated: boolean
  rows_truncated: boolean
  window_capped: boolean
  latest_window_capped: boolean
  max_event_rows: number
  truncated: boolean
  row_level_fields_withheld: string[]
  generated_at: string
}

export interface AdminLinterRuleRoute {
  route: string
  issues_detected: number
  users: number
}

export interface AdminLinterRuleRow {
  rule_id: string
  severity: string
  frequency: number
  issues_detected: number
  fixes_applied: number
  issues_fixed: number
  fix_rate_pct: number
  users: number
  share_pct: number
  top_routes: AdminLinterRuleRoute[]
  suppressed_routes: number
}

export interface AdminLinterTrendPoint {
  date: string
  frequency: number
  issues_detected: number
  issues_fixed: number
  fix_rate_pct: number
}

export interface AdminLinterRulesResponse {
  days: number
  period: { start: string; end: string; timezone: string }
  minimum_users: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    rule: string
    suppressed_rules: number
    suppressed_days: number
    suppressed_events_in_rows: boolean
  }
  summary: {
    events: number | null
    issues_detected: number | null
    issues_fixed: number | null
    fix_rate_pct: number | null
    rules_seen: number | null
    distinct_users: number | null
  }
  rules: AdminLinterRuleRow[]
  top_noisy_rules: AdminLinterRuleRow[]
  trend: AdminLinterTrendPoint[]
  reconciliation: {
    events: number | null
    invalid_rows: number
    truncated: boolean
    max_rows: number
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    stored_fields: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

export interface AdminEditorModePlanBreakdown {
  plan: string
  label: string
  selections: number
  users: number
}

export interface AdminEditorModeModeBreakdown {
  mode: string
  label: string
  selections: number
  users: number
}

export interface AdminEditorModeAdoptionRow {
  mode: string
  label: string
  selections: number
  users: number
  documents: number
  share_pct: number
  by_plan: AdminEditorModePlanBreakdown[]
}

export interface AdminEditorModePlanRow {
  plan: string
  label: string
  selections: number
  users: number
  documents: number
  share_pct: number
  by_mode: AdminEditorModeModeBreakdown[]
}

export interface AdminEditorModePlanModeRow {
  plan: string
  plan_label: string
  mode: string
  mode_label: string
  selections: number
  users: number
  documents: number
  share_pct: number
}

export interface AdminEditorModeCompileRow {
  mode: string
  label: string
  compilations: number | null
  completed: number | null
  failed: number | null
  cancelled: number | null
  other: number | null
  success_rate_pct: number | null
  p50_seconds: number | null
  p95_seconds: number | null
  mean_seconds: number | null
  samples: number | null
  sparse: boolean
  users: number | null
  documents: number | null
  suppressed: boolean
}

export interface AdminEditorModeAutoCompile {
  toggles: number | null
  enabled: number | null
  disabled: number | null
  users: number | null
  documents: number | null
  suppressed: boolean
}

export interface AdminEditorModeSyncTex {
  events: number | null
  users: number | null
  documents: number | null
  by_direction: Array<{ direction: string; label: string; count: number }>
  suppressed: boolean
}

export interface AdminEditorModeUsageResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  period: { start: string; end: string; timezone: string }
  filters: { plan: string | null }
  minimum_cohort_size: number
  suppressed: boolean
  suppression: {
    minimum_users: number
    suppressed_mode_rows: number
    suppressed_plan_rows: number
    suppressed_plan_mode_rows: number
    suppressed_day_rows: number
    suppressed_compile_modes: number
    adoption_totals_visible: boolean
    compile_totals_visible: boolean
    auto_compile_visible: boolean
    synctex_visible: boolean
    rule: string
  }
  summary: {
    mode_selections: number | null
    mode_users: number | null
    documents: number | null
    auto_compile_toggles: number | null
    auto_compile_users: number | null
    synctex_events: number | null
    synctex_users: number | null
    compilations: number | null
    attributed_compilations: number | null
    unknown_mode_compilations: number | null
    completed_compilations: number | null
    failed_compilations: number | null
    success_rate_pct: number | null
    p50_seconds: number | null
    p95_seconds: number | null
    auto_compile_enabled_toggles: number | null
    auto_compile_disabled_toggles: number | null
    synctex_source_to_pdf: number | null
    synctex_pdf_to_source: number | null
  }
  adoption_by_mode: AdminEditorModeAdoptionRow[]
  adoption_by_plan: AdminEditorModePlanRow[]
  adoption_by_plan_mode: AdminEditorModePlanModeRow[]
  mode_adoption: AdminEditorModeAdoptionRow[]
  mode_adoption_by_plan: AdminEditorModePlanRow[]
  compile_by_mode: AdminEditorModeCompileRow[]
  compile_outcomes_by_mode: AdminEditorModeCompileRow[]
  auto_compile: AdminEditorModeAutoCompile
  auto_compile_usage: AdminEditorModeAutoCompile
  synctex: AdminEditorModeSyncTex
  synctex_usage: AdminEditorModeSyncTex
  trend: Array<{ date: string; mode_selections: number; users: number }>
  reconciliation: {
    editor_events: number | null
    mode_selections: number | null
    auto_compile_toggles: number | null
    synctex_events: number | null
    compilations: number | null
    attributed_compilations: number | null
    unattributed_compilations: number | null
    invalid_rows: number
    truncated_events: boolean
    truncated_compilations: boolean
    max_event_rows: number
    max_compilation_rows: number
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    stored_event_fields: string[]
    document_identifier: string
    consent_gate: string
    content_fields_excluded: string[]
  }
  notes: string[]
  generated_at: string
}

export type SignupAuthProvider = 'email' | 'google' | 'github' | 'oidc' | 'passkey' | 'unknown'
export type SignupOAuthFailureCode =
  | 'access_denied'
  | 'account_not_linked'
  | 'callback_failed'
  | 'provider_error'
  | 'state_mismatch'
  | 'unknown'

export interface AdminSignupFunnelStep {
  key: 'signup_started' | 'signup_completed' | 'email_verified'
  label: string
  count: number
  from_previous: number | null
  from_start: number
  median_seconds: number | null
  median_days: number | null
}

export interface AdminSignupFunnelProvider {
  label: string
  provider: string
  provider_label: string
  users: number
  started: number
  completed: number
  verified: number
  verification_rate: number
  conversion_start_to_complete: number
  conversion_complete_to_verified: number
  median_seconds_to_verify: number | null
  median_days_to_verify: number | null
}

export interface AdminSignupFunnelFailure {
  label: string
  provider: string
  provider_label: string
  count: number
}

export interface AdminSignupFunnel {
  period_days: number
  cohort_size: number
  started: number
  completed: number
  verified: number
  verification_rate: number
  conversion_start_to_complete: number
  conversion_complete_to_verified: number
  median_seconds_to_verify: number | null
  median_days_to_verify: number | null
  steps: AdminSignupFunnelStep[]
  by_provider: AdminSignupFunnelProvider[]
  oauth_failures: {
    total: number
    by_provider: AdminSignupFunnelFailure[]
    by_code: Array<{ code: string; count: number }>
  }
  suppressed_segments?: Record<string, number>
  minimum_segment_size?: number
  provider_labels?: Record<string, string>
  started_by_provider?: Array<{ label: string; provider: string; count: number }>
  generated_at: string
}

export interface SignupMilestonesResponse {
  provider: SignupAuthProvider
  email_verified: boolean
  recorded: string[]
}

export interface AdminTrafficSourceRow {
  label: string
  sessions: number
  visitors: number
  signups: number | null
  paid_users: number | null
  signup_conversion: number | null
  paid_conversion: number | null
  suppressed_cells: string[]
}

export interface AdminTrafficSourceTotals {
  sessions: number
  visitors: number
  signups: number
  paid_users: number
  signup_conversion: number
  paid_conversion: number
}

export interface AdminTrafficSourcesResponse {
  cohort?: AdminAnalyticsCohort
  period: { start: string; end: string; days: number }
  minimum_cohort_size: number
  attribution_window_days: number
  totals: AdminTrafficSourceTotals
  unattributed_signups: number
  by_source: AdminTrafficSourceRow[]
  by_medium: AdminTrafficSourceRow[]
  by_campaign: AdminTrafficSourceRow[]
  by_referrer: AdminTrafficSourceRow[]
  suppressed: Record<string, number>
  truncated: Record<string, number>
  notes?: Record<string, string>
  generated_at: string
}

export interface AdminSeoPerformanceSummary {
  clicks: number
  impressions: number
  ctr: number
  average_position: number | null
}

export interface AdminSeoPerformanceTrendPoint {
  date: string
  clicks: number
  impressions: number
  ctr: number
  average_position: number | null
}

export interface AdminSeoPerformanceQueryRow {
  query: string
  clicks: number
  impressions: number
  ctr: number
  average_position: number | null
}

export interface AdminSeoPerformancePageRow {
  page: string
  clicks: number
  impressions: number
  ctr: number
  average_position: number | null
}

export interface AdminSeoPerformanceReport {
  status: 'ready'
  configured: boolean
  property: string
  period: {
    days: number
    start_date: string
    end_date: string
    timezone: string
    data_state: string
    search_type?: string
  }
  data_through: string
  cached: boolean
  generated_at: string
  summary: AdminSeoPerformanceSummary
  trend: AdminSeoPerformanceTrendPoint[]
  top_queries: AdminSeoPerformanceQueryRow[]
  top_pages: AdminSeoPerformancePageRow[]
  truncated: {
    top_queries: boolean
    top_pages: boolean
  }
  limits?: {
    top_queries?: number
    top_pages?: number
    trend_days?: number
  }
  limitations: string[]
}

export interface AdminSeoPerformanceNotConfigured {
  status: 'not_configured'
  configured: false
  reason?: string
  property: null
  days: number
  message?: string
  limitations?: string[]
}

export type AdminSeoPerformanceResponse =
  | AdminSeoPerformanceReport
  | AdminSeoPerformanceNotConfigured

export interface AdminTrialAttributionRow {
  label: string
  trial_starts: number
  signups: number | null
  paid_users: number | null
  trial_to_signup_pct: number | null
  trial_to_paid_pct: number | null
  signup_to_paid_pct: number | null
  median_days_to_signup: number | null
  median_days_to_paid: number | null
  paid_within_7d: number | null
  paid_within_30d: number | null
  paid_within_90d: number | null
  conversion_within_7d_pct: number | null
  conversion_within_30d_pct: number | null
  conversion_within_90d_pct: number | null
  suppressed_cells: string[]
}

export interface AdminTrialAttributionResponse {
  period: { start: string; end: string; days: number }
  minimum_cohort_size: number
  conversion_windows_days: number[]
  totals: {
    trial_starts: number
    linked_trials: number
    unlinked_trials: number
    anonymous_source_trials: number
    signups: number | null
    paid_users: number | null
    trial_to_signup_pct: number | null
    trial_to_paid_pct: number | null
    signup_to_paid_pct: number | null
    median_days_to_signup: number | null
    median_days_to_paid: number | null
    paid_within_7d: number | null
    paid_within_30d: number | null
    paid_within_90d: number | null
    conversion_within_7d_pct: number | null
    conversion_within_30d_pct: number | null
    conversion_within_90d_pct: number | null
    source_attributed_trials: number
    linkage_coverage_pct: number
    source_coverage_pct: number
  }
  reconciliation: {
    period_trial_starts: number
    linked_trials: number
    unlinked_trials: number
    anonymous_trials: number
    source_attributed_trials: number
    unattributed_trials: number
    cohort_signups: number
    cohort_paid_users: number
    subscriptions_linked_to_cohort: number
    period_signups: number
    period_paid_subscriptions: number
    period_paid_users: number
    unattributed_signups: number
    unattributed_paid_users: number
    deleted_user_attributions: number
  }
  by_source: AdminTrialAttributionRow[]
  by_plan: AdminTrialAttributionRow[]
  by_signup_month: AdminTrialAttributionRow[]
  suppressed: Record<string, number>
  truncated: Record<string, number>
  notes: string[]
  generated_at: string
}

export interface AdminCampaignCostEntry {
  id: string
  campaign: string
  source: string | null
  period_start: string
  period_end: string
  spend_minor: number
  currency: string
  currency_exponent: number
  notes: string | null
  created_by: string | null
  updated_by: string | null
  created_at: string | null
  updated_at: string | null
}

export interface AdminCampaignCostListResponse {
  items: AdminCampaignCostEntry[]
  total: number
  limit: number
  offset: number
}

export interface AdminCampaignCostCreateInput {
  campaign: string
  source?: string | null
  period_start: string
  period_end: string
  spend_minor: number
  currency?: string
  notes?: string | null
  reason?: string | null
}

export interface AdminCampaignCostUpdateInput {
  campaign?: string
  source?: string | null
  period_start?: string
  period_end?: string
  spend_minor?: number
  currency?: string
  notes?: string | null
  reason: string
}

export interface AdminCampaignCostImportRow {
  campaign: string
  source?: string | null
  period_start: string
  period_end: string
  spend_minor: number
  currency?: string
  notes?: string | null
}

export interface AdminCampaignCostImportInput {
  rows: AdminCampaignCostImportRow[]
  reason?: string | null
}

export interface AdminCampaignCostImportResponse {
  batch_id: string
  created: number
  items: AdminCampaignCostEntry[]
}

export interface AdminCampaignCostReportRow {
  campaign: string
  is_unattributed: boolean
  label: string
  attribution_model: string
  reason?: string
  cost_sources: string[]
  acquisition_sources: string[]
  cost_entry_count: number
  spend_minor: number
  currency: string
  attributed_signups: number | null
  paid_conversions: number | null
  revenue_minor: number | null
  cac_minor: number | null
  roas: number | null
  payback_months: number | null
  suppressed: boolean
  suppressed_cells: string[]
  cost_entries_extending_outside_range: number
  spend_minor_entries_extending_outside_range: number
  cost_period_extends_outside_range: boolean
}

export interface AdminCampaignCostReportTotals {
  spend_minor: number
  currency: string
  cost_entries_extending_outside_range: number
  spend_minor_entries_extending_outside_range: number
  attributed_signups: number | null
  paid_conversions: number | null
  revenue_minor: number | null
  cac_minor: number | null
  roas: number | null
  payback_months: number | null
  suppressed: boolean
  suppressed_cells: string[]
}

export interface AdminCampaignCostReport {
  period: {
    start: string
    end: string
    start_date: string
    end_date: string
    days: number
  }
  currency: string
  currency_exponent: number
  currency_exponents: Record<string, number>
  available_currencies: string[]
  minimum_cohort_size: number
  cohort?: AdminAnalyticsCohort
  range_overlap: {
    cost_entries_extending_outside_range: number
    spend_minor_entries_extending_outside_range: number
    note: string
  }
  cost_entries_extending_outside_range: number
  spend_minor_entries_extending_outside_range: number
  attribution: {
    model: string
    multi_touch: string
    label: string
    bases: string[]
    note: string
  }
  definitions: Record<string, string>
  caveats: string[]
  totals: AdminCampaignCostReportTotals
  rows: AdminCampaignCostReportRow[]
  unattributed: AdminCampaignCostReportRow
  suppressed: {
    campaigns: number
    unattributed: number
    total: number
    totals_hidden: boolean
  }
  truncated: {
    campaigns: number
    cohort_users: boolean
    cost_entries: boolean
  }
  generated_at: string
}

export interface AdminTrialHealthBucket {
  label: string
  min: number
  max: number | null
  devices?: number | null
  clusters?: number | null
  suppressed: boolean
}

export interface AdminTrialHealthReason {
  key: string
  label: string
  definition: string
  devices: number | null
  suppressed: boolean
}

export interface AdminTrialHealthWindow {
  days: number
  start: string
  end: string
  trial_starts: number
  unique_devices: number
  blocked_devices: number
  blocked_pct: number
  devices_with_usage: number
  devices_at_or_above_limit: number
  conversion: {
    basis: string
    attributed_trials: number | null
    paid_trials: number | null
    trial_to_paid_pct: number | null
    suppressed: boolean
  }
  usage_distribution: {
    total_devices: number
    hidden: boolean
    buckets: AdminTrialHealthBucket[]
    suppressed_buckets: number
  }
  repeat_device_distribution: {
    basis: string
    devices_with_ip: number
    devices_without_ip: number
    clusters: number | null
    repeat_clusters: number | null
    devices_in_repeat_clusters: number | null
    abuse_threshold_devices: number
    abuse_clusters: number | null
    abuse_devices: number | null
    hidden: boolean
    buckets: AdminTrialHealthBucket[]
    suppressed_buckets: number
  }
  rejection_reasons: {
    items: AdminTrialHealthReason[]
    suppressed: number
    truncated: boolean
    overlap: boolean
  }
}

export interface AdminTrialHealthResponse {
  generated_at: string
  windows_days: number[]
  minimum_cohort_size: number
  trial_limit: number
  deep_analysis_trial_limit: number
  repeat_device_cluster_threshold: number
  max_scanned_rows: number
  windows: AdminTrialHealthWindow[]
  reconciliation: {
    trial_starts_7d: number
    trial_starts_30d: number
    trial_starts_90d: number
    trial_starts_8_to_30d: number
    trial_starts_31_to_90d: number
    window_sum_equals_90d: boolean
    scanned_rows: number
    rows_truncated: boolean
    deep_analysis_rows_scanned: number
    deep_analysis_rows_truncated: boolean
    devices_with_ip_90d: number
    devices_without_ip_90d: number
    attributed_trials_90d: number | null
    paid_trials_90d: number | null
    unattributed_trials_90d: number | null
  }
  notes: string[]
}

export interface AdminTeamSeatAging {
  pending: number
  over_7_days: number
  over_14_days: number
  over_30_days: number
  oldest_pending_days: number
}

export interface AdminTeamSeatCurrent {
  owners: number
  seats: number
  accepted_ever: number
  active: number
  pending: number
  removed: number
  other: number
  seat_cap: number
  seat_capacity: number
  utilization_pct: number | null
  over_capacity: number
  at_or_over_cap: boolean
  aging_invites: AdminTeamSeatAging
}

export interface AdminTeamSeatInvitations {
  invited: number
  accepted_ever: number
  active_now: number
  pending_now: number
  removed_now: number
  other_now: number
  invite_to_accept_pct: number | null
  invite_to_active_pct: number | null
  median_accept_hours: number | null
  accept_samples: number
  median_accept_suppressed: boolean
}

export interface AdminTeamSeatSubscription {
  plan_id: string
  status: string
  current_period_end: string | null
  created_at: string | null
}

export interface AdminTeamSeatTenantRef {
  tenant_id: string
  tenant_name: string
  tenant_plan_id: string
  tenant_max_members: number
}

export interface AdminTeamSeatOwner {
  owner_user_id: string
  owner_plan: string
  owner_subscription_status: string
  team_plan_active: boolean
  subscription: AdminTeamSeatSubscription | null
  tenant: AdminTeamSeatTenantRef | null
  current: AdminTeamSeatCurrent
  invitations: AdminTeamSeatInvitations | null
  invitation_suppressed: boolean
}

export interface AdminTeamSeatTenantMembers {
  active_members: number
  member_cap: number
  utilization_pct: number | null
  at_or_over_cap: boolean
}

export interface AdminTeamSeatTenant {
  tenant_id: string
  tenant_name: string
  tenant_plan_id: string
  tenant_max_members: number
  team_owners: number
  team_seat_cap: number
  current: AdminTeamSeatCurrent | null
  invitations: AdminTeamSeatInvitations | null
  seat_section_suppressed: boolean
  tenant_members: AdminTeamSeatTenantMembers | null
  member_section_suppressed: boolean
}

export interface AdminTeamSeatResponse {
  cohort?: AdminAnalyticsCohort
  generated_at: string
  days: number
  date_range: {
    start: string
    end: string
    start_date: string
    end_date: string
    days: number
    timezone: string
  }
  filters: {
    owner_id: string | null
    tenant_id: string | null
    tenant_name: string | null
    days: number
    start_date: string
    end_date: string
    timezone: string
  }
  minimum_group_size: number
  suppressed: boolean
  suppression: {
    minimum_group_size: number
    rule: string
    summary_suppressed: boolean
    invitation_section_suppressed: boolean
    suppressed_owner_rows: number
    suppressed_tenant_rows: number
    suppressed_invitation_sections: number
    suppressed_seat_sections: number
  }
  summary: {
    current: AdminTeamSeatCurrent | null
    invitations: AdminTeamSeatInvitations | null
    team_plan_owners: number
    inactive_plan_owners_with_seats: number
    owners_at_or_over_cap: number
  }
  owners: AdminTeamSeatOwner[]
  tenants: AdminTeamSeatTenant[]
  reconciliation: {
    source_tables: string[]
    seats_scanned: number
    seats_after_filters: number
    rows_truncated: boolean
    owner_rows_published: number
    tenant_rows_published: number
    owners_with_multiple_tenants: number
    subscriptions_scanned: number
    unassigned_owners: number
    unassigned_seats: number
    tenant_attributed_seats: number
    period_invitations: number
    period_bucket_total: number
    checks: Array<{ key: string; ok: boolean }>
    all_checks_passed: boolean
  }
  privacy: {
    aggregate_only: boolean
    invitee_emails_included: boolean
    invitee_user_ids_included: boolean
    owner_user_ids_included: boolean
    tenant_ids_included: boolean
    fields_read: string[]
    fields_excluded: string[]
  }
  notes: string[]
}

export type TenantBrandingFieldKey = 'logo_url' | 'primary_color' | 'custom_domain'

export interface TenantBrandingFieldStatus {
  complete: boolean
  configured?: boolean | null
  verified?: boolean | null
}

export interface TenantBrandingSummary {
  definitions: Record<TenantBrandingFieldKey, string>
  fields: Record<TenantBrandingFieldKey, TenantBrandingFieldStatus>
  completed_fields: TenantBrandingFieldKey[]
  missing_fields: TenantBrandingFieldKey[]
  completed_count: number
  total_fields: number
  completion_percent: number
  fully_complete: boolean
  last_updated: string | null
  notes?: string[]
  generated_at: string
}

export interface AdminTenantBrandingFieldStats {
  complete: number
  incomplete: number
  complete_percent: number
  incomplete_percent: number
  configured?: number
  configured_percent?: number
  verified?: number
  verified_percent?: number
}

export interface AdminTenantBrandingBucket {
  tenants: number
  fields: Record<TenantBrandingFieldKey, AdminTenantBrandingFieldStats>
  fully_complete: number
  fully_complete_percent: number
}

export interface AdminTenantBrandingPlan extends AdminTenantBrandingBucket {
  plan_id: string
  suppressed: boolean
}

export interface AdminTenantBrandingResponse {
  minimum_group_size: number
  generated_at: string
  definitions: Record<TenantBrandingFieldKey, string>
  suppressed: boolean
  suppression: {
    minimum_group_size: number
    totals_suppressed: boolean
    suppressed_plan_groups: number
    rule: string
  }
  totals: AdminTenantBrandingBucket | null
  plans: AdminTenantBrandingPlan[]
  suppressed_plan_groups: number
  include_internal?: boolean
  privacy: {
    aggregate_only: boolean
    tenant_identifiers_included: boolean
    tenant_branding_values_included: boolean
    fields_excluded: string[]
  }
  notes: string[]
}

export interface AdminPlanHealthCohort {
  cohort: string
  users: number
  subscriptions: number
  active_subscriptions: number
  retained_pct: number
}

export interface AdminPlanHealthMetric {
  plan_id: 'weekly' | 'lifetime'
  interval: 'week' | 'lifetime'
  active_subscriptions: number
  past_due_subscriptions: number
  new_subscriptions: number
  cancelled_subscriptions: number
  refunded_subscriptions: number
  by_status: Array<{ status: string; count: number }>
  revenue: {
    currency: string
    gross_minor: number
    gross: number
    refunded_minor: number
    refunded: number
    net_minor: number
    net: number
    payments_count: number
  }
  refunds: {
    currency: string
    count: number
    amount_minor: number
    amount: number
    amount_rate_pct: number
    by_status: Array<{ status: string; count: number }>
  }
  chargebacks: {
    currency: string
    count: number
    open_count: number
    amount_minor: number
    amount: number
    amount_rate_pct: number
  }
  renewal: {
    renewals: number
    cancellations: number
    renewal_rate_pct: number
    churn_rate_pct: number
  }
  retention: {
    months: number
    minimum_cohort_size: number
    cohorts: AdminPlanHealthCohort[]
    suppressed_cohorts: number
    tracked_subscriptions: number
    retained_subscriptions: number
    retention_pct: number
  }
  lifetime_sales: number | null
  lifetime_refunds: number | null
  lifetime_refund_rate_pct: number | null
  risk_flags: AdminPlanHealthRiskFlag[]
}

export interface AdminPlanHealthRiskFlag {
  code: string
  plan_id: 'weekly' | 'lifetime'
  severity: 'critical' | 'high' | 'medium' | 'low'
  title: string
  detail: string
  metric: string
  value: number
  threshold: number
  sample_size: number
  advisory: boolean
  requires_human_review: boolean
  auto_action: 'none'
}

export interface AdminPlanHealthResponse {
  generated_at: string
  window_days: number
  window_start: string
  window_end: string
  currency: string
  plans: { weekly: AdminPlanHealthMetric; lifetime: AdminPlanHealthMetric }
  risk_flags: AdminPlanHealthRiskFlag[]
  minimum_cohort_size: number
  advisory: {
    flags_are_advisory: boolean
    requires_human_review: boolean
    automatic_refund: boolean
    automatic_downgrade: boolean
    automatic_cancellation: boolean
    automatic_grant: boolean
    customer_identifiers_included: boolean
  }
  reconciliation: {
    balanced: boolean
    checks: Array<{
      key: string
      ok: boolean
      expected_minor: number | null
      actual_minor: number | null
    }>
    scanned_subscriptions: number
    scanned_payments: number
    scanned_refunds: number
    rows_truncated: boolean
    unlinked_chargebacks: number
  }
  notes: string[]
}

export type AdminEmailHealthStatus = 'ok' | 'watch' | 'review' | 'unconfigured'

export interface AdminEmailHealthFailure {
  event_type: string
  occurred_at: string
  bounce_type: string | null
  bounce_subtype: string | null
  retryable: boolean
  delivery_mapped: boolean
  delivery_status: string | null
}

export interface AdminEmailHealthResponse {
  provider: string
  configured_provider: string
  period: { days: number; start: string; end: string }
  minimum_rate_sample: number
  delivery_target_pct: number
  alert_thresholds: {
    window_days: number
    bounce_rate_pct: number
    complaint_rate_pct: number
    delay_rate_pct: number
  }
  signature_verification: {
    configured: boolean
    scheme: string
    tolerance_seconds: number
  }
  summary: {
    outbound: { total: number; accepted: number; failed: number; pending: number }
    events: {
      sent: number
      delivered: number
      bounced: number
      complained: number
      delayed: number
      delayed_messages: number
      failed: number
      suppressed: number
      suppression_added: number
      suppression_removed: number
      unknown: number
    }
    attempted: number
    bounce_rate_pct: number | null
    complaint_rate_pct: number | null
    delivery_rate_pct: number | null
    delay_rate_pct: number | null
    bounce_rate: number | null
    complaint_rate: number | null
    delivery_rate: number | null
    delay_rate: number | null
    rates_withheld: boolean
    sample_size: number
  }
  ledger: {
    recorded: number
    local_recorded: number
    provider_reconciled: number
    outcomes: Record<string, number>
    provider_outcomes: Record<string, number>
    provider_messages: number
    matched_provider_messages: number
    unmatched_provider_messages: number
    match_rate_pct: number | null
    local_coverage_pct: number | null
    parity_ok: boolean | null
  }
  event_types: Array<{ event_type: string; count: number }>
  recent_failures: AdminEmailHealthFailure[]
  suppression: {
    status: AdminEmailHealthStatus
    active_recipients: number
    added_in_period: number
    removed_in_period: number
    provider_side_suppression: boolean
    local_enforcement: boolean
    review_thresholds: {
      complaint_rate_pct: number
      bounce_rate_pct: number
      delay_rate_pct: number
    }
    policy: string
  }
  notes: string[]
  generated_at: string
}

export type AdminSyntheticCheckStatus =
  | 'passed'
  | 'failed'
  | 'skipped'
  | 'never_run'

export interface AdminSyntheticCheckPolicy {
  stale_after_seconds: number
  minimum_expected_checks: number
  minimum_required_checks: number
  history_limit: number
  timezone: string
}

export interface AdminSyntheticCheckCatalog {
  total: number
  required: number
  optional: number
  check_keys: string[]
}

export interface AdminSyntheticCheckSummary {
  expected: number
  required: number
  optional: number
  passed: number
  failed: number
  skipped: number
  missing: number
  stale: number
  required_passed: number
  required_failed: number
  required_skipped: number
  required_missing: number
  required_stale: number
  healthy: boolean
  ok: boolean
  status: string
  last_run_at: string | null
}

export interface AdminSyntheticCheck {
  check_key: string
  label: string
  required: boolean
  status: AdminSyntheticCheckStatus
  missing: boolean
  stale: boolean
  last_run_at: string | null
  age_seconds: number | null
  latency_ms: number | null
  failure_code: string | null
  failure_summary: string | null
  run_key: string | null
  runbook_url: string
}

export interface AdminSyntheticCheckHistoryItem {
  run_key: string
  check_key: string
  required: boolean
  status: Exclude<AdminSyntheticCheckStatus, 'never_run'>
  latency_ms: number | null
  observed_at: string
  created_at: string
  failure_code: string | null
  failure_summary: string | null
}

export interface AdminSyntheticChecksResponse {
  generated_at: string
  environment: string
  stale_after_seconds: number
  policy: AdminSyntheticCheckPolicy
  catalog: AdminSyntheticCheckCatalog
  summary: AdminSyntheticCheckSummary
  checks: AdminSyntheticCheck[]
  recent_history: AdminSyntheticCheckHistoryItem[]
  read_only: boolean
}

export type AdminCredentialHealthStatus =
  | 'ok'
  | 'configured_unverified'
  | 'missing'
  | 'incomplete'
  | 'validation_failed'
  | 'rotation_due'
  | 'expired'
  | 'unknown'

export type AdminCredentialMode = 'test' | 'live' | 'not_applicable'

export type AdminCredentialWebhookStatus =
  | 'configured'
  | 'unconfigured'
  | 'verified'
  | 'not_applicable'

export type AdminCredentialRotationStatus =
  | 'ok'
  | 'rotation_due'
  | 'expired'
  | 'unknown'

export interface AdminCredentialComponent {
  name: string
  configured: boolean
}

export interface AdminCredentialRotation {
  rotated_at: string | null
  key_age_days: number | null
  rotation_due_at: string | null
  rotation_due: boolean
  rotation_status: AdminCredentialRotationStatus
  rotation_source: 'operator_metadata' | 'unknown'
  max_age_days: number
  expires_at: string | null
  expired: boolean
}

export interface AdminCredentialWebhookVerification {
  status: AdminCredentialWebhookStatus
  configured: boolean
  last_verified_at: string | null
}

export interface AdminCredentialFailureClass {
  class: string
  count: number
}

export interface AdminCredentialUsageEvidence {
  available: boolean
  window_days: number
  success_count: number
  error_count: number
  error_classes: AdminCredentialFailureClass[]
  note: string
}

export interface AdminCredentialProviderHealth {
  provider: string
  display_name: string
  category: string
  configured: boolean
  mode: AdminCredentialMode
  status: AdminCredentialHealthStatus
  components: AdminCredentialComponent[]
  missing_components: string[]
  last_successful_validation: string | null
  last_validation_source: string
  last_validation_failure: string | null
  recent_failure_count: number
  failure_classes: AdminCredentialFailureClass[]
  usage_evidence: AdminCredentialUsageEvidence
  webhook_verification: AdminCredentialWebhookVerification
  rotation: AdminCredentialRotation
  invalid_rotation_metadata: boolean
  invalid_expiry_metadata: boolean
}

export interface AdminCredentialByokProvider {
  provider: string
  active_keys: number
  validated_keys: number
  never_validated_keys: number
  rotation_due_keys: number
  stale_keys: number
  users: number
}

export interface AdminCredentialHealthResponse {
  generated_at: string
  aggregate_only: boolean
  minimum_cohort_size: number
  rotation_max_age_days: number
  invalid_rotation_metadata: boolean
  invalid_expiry_metadata: boolean
  summary: {
    total_providers: number
    configured: number
    ok: number
    configured_unverified: number
    missing: number
    incomplete: number
    validation_failed: number
    rotation_due: number
    expired: number
    unknown: number
  }
  providers: AdminCredentialProviderHealth[]
  byok: {
    minimum_cohort_size: number
    rotation_max_age_days: number
    suppressed_provider_groups: number
    providers: AdminCredentialByokProvider[]
    note: string
  }
  notes: string[]
}


export interface AdminRetentionCell {
  count: number
  eligible: number
  numerator: number
  denominator: number
  cohort_size: number
  rate: number | null
}

export interface AdminRetentionPoint {
  cohort: string
  cohort_size: number
  numerator: number
  denominator: number
  rate: number | null
}

export interface AdminRetentionWeeklyPoint extends AdminRetentionCell {
  week: number
}

export interface AdminRetentionRow {
  week_start?: string
  signup_month?: string
  cohort_size: number
  d1: AdminRetentionCell
  d7: AdminRetentionCell
  d30: AdminRetentionCell
  w1: AdminRetentionCell
  w2_plus: AdminRetentionCell
  weekly: AdminRetentionWeeklyPoint[]
}

export interface AdminRetentionResponse {
  weeks: number
  signup_month?: string | null
  available_signup_months?: Array<{ month: string; users: number }>
  cohorts: AdminRetentionRow[]
  monthly?: AdminRetentionRow[]
  curves?: {
    d1: AdminRetentionPoint[]
    d7: AdminRetentionPoint[]
    d30: AdminRetentionPoint[]
    w1: AdminRetentionPoint[]
    w2_plus: AdminRetentionPoint[]
    weekly: Array<AdminRetentionWeeklyPoint & { numerator: number; denominator: number; cohort_size: number; rate: number | null }>
  }
  overall: {
    cohort_size: number
    d1: AdminRetentionCell
    d7: AdminRetentionCell
    d30: AdminRetentionCell
    w1?: AdminRetentionCell
    w2_plus?: AdminRetentionCell
    weekly?: AdminRetentionWeeklyPoint[]
  }
  minimum_cohort_size: number
  hidden_weekly_cohorts?: number
  hidden_monthly_cohorts?: number
  activity_definition?: string
  period?: { start: string; end: string }
  generated_at: string
}

export interface AdminAiCostResponse {
  period_days: number
  generated_at: string
  filters: { plan: string | null; feature: string | null; persona: string | null }
  estimated: boolean
  price_note: string
  cost_currency: string
  cost_minor_unit: string
  revenue_currency: string
  revenue_minor_unit: string
  pricing_version: string
  pricing: {
    version: string
    schema_version: string
    source: string
    currency: string
    minor_unit: string
    unit: string
    blended_for_total_tokens: boolean
    fallback_per_million_usd: number
    models: Array<{
      provider: string
      model: string
      input_per_million_usd: number
      output_per_million_usd: number
      blended_per_million_usd: number
    }>
  }
  usd_inr_rate: number
  monthly_spend_cap_usd: number | null
  monthly_soft_spend_cap_usd: number | null
  total_tokens: number
  total_cost_usd: number
  total_cost_usd_minor: number
  total_cost_inr: number
  total_cost_inr_minor: number
  total_revenue_inr: number
  total_revenue_inr_minor: number
  gross_margin_inr: number
  gross_margin_inr_minor: number
  optimizations: number
  estimated_runs: number
  unknown_pricing_runs: number
  pricing_complete: boolean
  by_model: Array<{
    provider: string
    model: string
    runs: number
    tokens: number
    cost_usd: number
    cost_usd_minor: number
    fallback_price?: boolean
    pricing_status: string
    estimated: boolean
    estimated_runs: number
    unknown_pricing_runs: number
    unknown_pricing: boolean
  }>
  unknown_pricing: {
    runs: number
    tokens: number
    cost_usd: number
    cost_usd_minor: number
    models: Array<{
      provider: string
      model: string
      runs: number
      tokens: number
      cost_usd: number
      cost_usd_minor: number
      pricing_status: string
      estimated: boolean
      unknown_pricing: boolean
    }>
  }
  by_plan: AdminAiCostRollupRow[]
  by_user: AdminAiCostRollupRow[]
  by_feature: AdminAiCostRollupRow[]
  by_persona: AdminAiCostRollupRow[]
  by_day: Array<{
    date: string
    runs: number
    tokens: number
    cost_usd: number
    cost_usd_minor: number
    revenue_inr: number
    gross_margin_inr: number
  }>
  daily: {
    by_plan: AdminAiCostDailyRow[]
    by_user: AdminAiCostDailyRow[]
    by_feature: AdminAiCostDailyRow[]
    by_persona: AdminAiCostDailyRow[]
    by_model: AdminAiCostDailyRow[]
  }
  top_users: AdminAiCostRollupRow[]
  margin_by_plan: Array<{
    plan: string
    revenue_inr: number
    ai_cost_inr: number
    ai_cost_usd: number
    gross_margin_inr: number
    gross_margin_inr_minor: number
    estimated: boolean
  }>
  caps: {
    currency: string
    minor_unit: string
    window: {
      day: string
      day_start: string
      day_resets_at: string
      month: string
      month_start: string
      month_resets_at: string
    }
    estimated_job_cost_usd: number
    enforcement: {
      mode: string
      in_flight_jobs_unaffected: boolean
      auto_suspend: boolean
      requires_actor_and_reason_log: boolean
    }
    global: {
      month_to_date_usd: number
      today_usd: number
      monthly_soft_cap_usd: number | null
      monthly_hard_cap_usd: number | null
      decision: string
      reasons: string[]
    }
    users: Array<{
      user_id: string
      plan: string
      month_to_date_usd: number
      today_usd: number
      monthly_soft_cap_usd: number | null
      monthly_hard_cap_usd: number | null
      daily_soft_cap_usd: number | null
      daily_hard_cap_usd: number | null
      decision: string
      reasons: string[]
      unknown_pricing_runs: number
      pricing_complete: boolean
    }>
    summary: {
      users_over_hard_cap: number
      users_over_soft_cap: number
      users_with_unknown_pricing: number
    }
  }
  outliers: Array<{
    dimension: string
    key: string
    user_id: string | null
    today_usd: number
    baseline_median_usd: number
    baseline_mad_usd: number
    threshold_usd: number
    multiple_of_median: number | null
    baseline_days: number
    active_baseline_days: number
    method: string
  }>
  alerts: Array<{
    severity: string
    code: string
    message: string
    value: number
    threshold: number
    user_id?: string
    date?: string
    dimension?: string
    reason?: string
  }>
  reconciliation: AdminAiCostReconciliation
  invoice_reconciliation: AdminAiCostReconciliation
}

export interface AdminAiCostReconciliation {
  contract_version: string
  status: string
  estimated: boolean
  provider_keys_required: boolean
  provider_key_included: boolean
  ledger_currency: string
  ledger_minor_unit: string
  ledger_total_usd: number
  ledger_total_minor: number
  tolerance_minor: number
  tolerance_usd: number
  sampled_invoice: {
    provided: boolean
    currency: string
    minor_unit: string
    total_minor: number | null
    reference: string | null
    variance_minor: number | null
    variance_usd?: number
    variance_percent: number | null
    within_tolerance: boolean | null
    status: string
  }
  sources: Array<{
    source: string
    runs: number
    tokens: number
    cost_usd: number
    cost_usd_minor: number
    estimated_runs: number
    unknown_pricing_runs: number
  }>
  contract: {
    required_fields: string[]
    supported_currencies: string[]
    minor_unit: string
    provider_credentials_required: boolean
    query_parameter: string
    note: string
  }
  notes: string[]
}

export interface AdminAiCostRollupRow {
  label: string
  plan?: string
  user_id?: string
  feature?: string
  persona?: string
  runs: number
  tokens: number
  cost_usd: number
  cost_usd_minor: number
  ai_cost_inr: number
  revenue_inr: number
  gross_margin_inr: number
  estimated: boolean
  estimated_runs: number
  unknown_pricing_runs: number
  revenue_attribution?: string
}

export interface AdminAiCostDailyRow extends AdminAiCostRollupRow {
  date: string
}

export interface AdminAiUsageMetrics {
  runs: number
  users: number
  successes: number
  errors: number
  pending: number
  success_rate: number
  error_rate: number
  tokens: number
  latency_p50_ms: number | null
  latency_p95_ms: number | null
  latency_avg_ms: number | null
  latency_samples: number
  credential_sources: Record<string, number>
}

export interface AdminAiUsageRow extends AdminAiUsageMetrics {
  label: string
  feature?: string
  provider?: string
  model?: string
  persona?: string
  plan?: string
  credential_source?: string
}

export interface AdminAiUsageResponse {
  period_days: number
  start_date: string
  end_date: string
  generated_at: string
  filters: {
    plan: string | null
    feature: string | null
    provider: string | null
    model: string | null
    persona: string | null
  }
  minimum_group_size: number
  suppressed_groups: number
  suppression: {
    minimum_group_size: number
    rule: string
    suppressed_groups: number
    by_dimension: Record<string, number>
  }
  totals: AdminAiUsageMetrics
  by_feature: AdminAiUsageRow[]
  by_provider: AdminAiUsageRow[]
  by_model: AdminAiUsageRow[]
  by_persona: AdminAiUsageRow[]
  by_plan: AdminAiUsageRow[]
  by_credential_source: AdminAiUsageRow[]
  reconciliation: {
    sources: Array<AdminAiUsageMetrics & { source: string; table: string }>
    total_events: number
    total_successes: number
    total_errors: number
    total_tokens: number
    resume_engine_runs: {
      source: string
      runs: number
      by_status: Record<string, number>
      successes: number
      partial: number
      errors: number
      pending: number
      latency_p50_ms: number | null
      latency_p95_ms: number | null
      latency_avg_ms: number | null
      latency_samples: number
      filters_applied: Record<string, string | null>
      note: string
    }
  }
  persona_source: string
  credential_source_note: string
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  notes: string[]
}

export type AdminCredentialSource = 'byok' | 'platform' | 'unknown'

export interface AdminCredentialMixMetrics {
  calls: number
  tokens: number
  cost_usd: number
  cost_usd_minor: number
  users: number
  estimated_calls: number
  unknown_pricing_calls: number
  call_share_pct: number
  token_share_pct: number
  cost_share_pct: number
}

export interface AdminCredentialMixRow extends AdminCredentialMixMetrics {
  credential_source: AdminCredentialSource
  feature?: string
  plan?: string
  provider?: string
  model?: string
  persona?: string
  date?: string
}

export interface AdminCredentialMixResponse {
  cohort?: AdminAnalyticsCohort
  period_days: number
  start_date: string
  end_date: string
  generated_at: string
  filters: {
    plan: string | null
    feature: string | null
    provider: string | null
    model: string | null
    persona: string | null
  }
  minimum_group_size: number
  currency: string
  minor_unit: string
  totals: {
    calls: number
    tokens: number
    cost_usd: number
    cost_usd_minor: number
    users: number
    classified_calls: number
    unclassified_calls: number
    classified_share_pct: number
    mix: Record<AdminCredentialSource, AdminCredentialMixMetrics>
  }
  sources: Array<AdminCredentialMixMetrics & { credential_source: AdminCredentialSource }>
  by_feature: AdminCredentialMixRow[]
  by_plan: AdminCredentialMixRow[]
  by_provider: AdminCredentialMixRow[]
  by_model: AdminCredentialMixRow[]
  by_persona: AdminCredentialMixRow[]
  by_day: AdminCredentialMixRow[]
  key_ownership: {
    active_keys: number
    inactive_keys: number
    users_with_active_keys: number
    users_with_any_keys: number
    minimum_group_size: number
    suppressed_groups: number
    by_provider: Array<{
      provider: string
      active_keys: number
      inactive_keys: number
      users: number
    }>
    by_plan: Array<{
      plan: string
      active_keys: number
      inactive_keys: number
      users: number
    }>
    note: string
  }
  suppressed_groups: number
  suppression: {
    minimum_group_size: number
    rule: string
    suppressed_groups: number
    by_dimension: Record<string, number>
  }
  reconciliation: {
    ledgers: Array<{
      source: string
      table: string
      calls: number
      tokens: number
      cost_usd: number
      cost_usd_minor: number
      users: number
      estimated_calls: number
      unknown_pricing_calls: number
    }>
    total_calls: number
    total_tokens: number
    total_cost_usd: number
    total_cost_usd_minor: number
    classified_calls: number
    unknown_calls: number
    call_share_total_pct: number
    checks: Array<{
      key: string
      label: string
      expected: number
      actual: number
      ok: boolean
    }>
    unknown_policy: string
  }
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  credential_source_note: string
  notes: string[]
}

export type AdminTimeseriesMetric =
  | 'events'
  | 'compilations'
  | 'optimizations'
  | 'revenue'
  | 'new_users'
  | 'active_users'

export type AdminTimeseriesDimension = 'plan' | 'provider' | 'feature' | 'signup_cohort'

export interface AdminFilteredTimeseriesResponse {
  metric: AdminTimeseriesMetric
  dimension: AdminTimeseriesDimension | null
  value: string | null
  days?: number
  start_date?: string
  end_date?: string
  points: Array<{ date: string; value: number }>
  breakdown: Array<{ label: string; value: number; users?: number }>
  total: number
  suppressed?: boolean
  suppressed_groups?: number
  minimum_group_size?: number
  filters?: {
    days: number
    metric: AdminTimeseriesMetric
    dimension: AdminTimeseriesDimension | null
    value: string | null
    start_date: string
    end_date: string
    timezone: string
  }
  generated_at: string
}

export interface AdminFeatureFrequencyBucket {
  key: string
  label: string
  users: number
  share: number
}

export interface AdminFeatureDepthRow {
  feature: string
  users: number
  events: number
  events_per_user: number
  median_events_per_user: number | null
  p95_events_per_user: number | null
  repeat_users: number
  repeat_rate: number
  habitual_users: number
  habitual_rate: number
  buckets: AdminFeatureFrequencyBucket[]
  breadth: {
    average_features_per_user: number
    median_features_per_user: number | null
    sole_feature_users: number
    multi_feature_users: number
  }
}

export interface AdminFeatureDepthBreadthSummary {
  average_features_per_user: number
  median_features_per_user: number | null
  distribution: Array<{ key: string; label: string; users: number }>
}

export interface AdminFeatureDepthResponse {
  days: number
  start_date: string
  end_date: string
  timezone: string
  filters: {
    days: number
    plan: string | null
    cohort: string | null
    start_date: string
    end_date: string
    timezone: string
  }
  minimum_group_size: number
  habitual_weekly_threshold: number
  habitual_minimum_events: number
  habitual_definition: string
  suppressed: boolean
  suppressed_features: number
  truncated_features: number
  totals: {
    users: number
    events: number
    features: number
    median_events_per_user: number | null
    p95_events_per_user: number | null
    repeat_users: number
    repeat_rate: number
    habitual_users: number
    habitual_rate: number
    breadth: AdminFeatureDepthBreadthSummary
  }
  features: AdminFeatureDepthRow[]
  generated_at: string
}

export type AdminFeatureAdoptionDimension = 'plan' | 'role' | 'cohort'

export interface AdminFeatureAdoptionRow {
  feature: string
  key: string
  label: string
  category: string
  description: string | null
  used_at_least_once: number
  weekly_active: number
  penetration: number
  weekly_active_penetration: number
  events: number
  last_used_at: string | null
}

export interface AdminFeatureAdoptionSegment {
  dimension: AdminFeatureAdoptionDimension
  key: string
  label: string
  denominator: number
  suppressed: boolean
  features: AdminFeatureAdoptionRow[]
}

export interface AdminFeatureAdoptionResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: string
  date_range: {
    start: string
    end: string
    days: number
    timezone: string
  }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    role: string[] | null
    cohort: string[] | null
    feature: string | null
    timezone: string
  }
  minimum_segment_size: number
  feature_count: number
  visible_feature_count: number
  suppressed: boolean
  suppressed_segments: Record<AdminFeatureAdoptionDimension, number>
  segments: AdminFeatureAdoptionSegment[]
  reconciliation: {
    source: string
    audience_users: number
    usage_events: number
    matrix_events: number
    unmatched_events: number
    features_with_usage: number
    matched_rate: number
  }
  definitions: Record<string, string>
  generated_at: string
}

export type AdminSurfaceUsageSurfaceKey = 'public_api' | 'browser_extension' | 'tui'

export interface AdminSurfaceUsageRouteRow {
  route: string
  active_users: number
  requests: number
  requests_2xx: number
  requests_3xx: number
  requests_4xx: number
  requests_5xx: number
  errors: number
  error_rate: number
  quota_units: number
  metered_requests: number
  last_activity: string | null
}

export interface AdminSurfaceUsageSurfaceRow {
  surface: AdminSurfaceUsageSurfaceKey
  label: string
  suppressed: boolean
  active_users: number | null
  active_accounts_clients: number | null
  active_keys: number | null
  enabled_keys: number | null
  requests: number | null
  requests_2xx: number | null
  requests_3xx: number | null
  requests_4xx: number | null
  requests_5xx: number | null
  errors: number | null
  error_rate: number | null
  quota_units: number | null
  metered_requests: number | null
  last_activity: string | null
  by_route: AdminSurfaceUsageRouteRow[]
}

export interface AdminSurfaceUsageReconciliation {
  source: string
  suppressed: boolean
  lifetime_authorization_successes: number | null
  request_count_lifetime: number | null
  surface_requests: number | null
  surface_requests_in_range: number | null
  unattributed_lifetime_requests: number | null
  difference: number | null
  instrumented: boolean
  history_complete: boolean
  backfilled: boolean
  note: string
}

export interface AdminSurfaceUsageResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: string
  date_range: {
    start: string
    end: string
    days: number
    timezone: string
  }
  filters: {
    days: number
    surface: AdminSurfaceUsageSurfaceKey | null
    plan: string[] | null
    include_internal: boolean
    timezone: string
  }
  minimum_cohort_size: number
  surfaces: AdminSurfaceUsageSurfaceRow[]
  by_surface: Partial<Record<AdminSurfaceUsageSurfaceKey, AdminSurfaceUsageSurfaceRow>>
  public_api_reconciliation: AdminSurfaceUsageReconciliation
  reconciliation: AdminSurfaceUsageReconciliation
  definitions: Record<string, string>
  limitations: string[]
  generated_at: string
}

export interface AdminPowerChurnPlanCell {
  plan: string
  label: string
  count: number | null
  share_pct: number | null
  suppressed: boolean
}

export interface AdminPowerChurnSupportSignal {
  users: number
  count: number
}

export interface AdminPowerChurnCohortMetrics {
  cohort_size: number
  feature_breadth: { mean: number; median: number | null }
  feature_depth: { mean: number; median: number | null }
  activation: {
    core_value_definition: string
    activated_users: number
    median_days_signup_to_first_core_value: number | null
    within_7d_users: number
    within_7d_rate_pct: number
    within_7d_ci_95_pct: [number, number] | null
    within_7d_among_activated_pct: number
  }
  ai_usage: {
    users: number
    rate_pct: number
    ci_95_pct: [number, number] | null
    optimizations: number
    feature_events: number
  }
  exports: {
    users: number
    events: number
    rate_pct: number
    ci_95_pct: [number, number] | null
  }
  plan_mix: AdminPowerChurnPlanCell[]
  suppressed_plan_cells: number
  support_signals: {
    users_with_any_signal: number
    rate_pct: number
    ci_95_pct: [number, number] | null
    admin_notes: AdminPowerChurnSupportSignal
    admin_tags: AdminPowerChurnSupportSignal
    refund_goodwill_requests: AdminPowerChurnSupportSignal
    support_audit_actions: AdminPowerChurnSupportSignal
  }
}

export interface AdminPowerChurnCohort {
  key: 'power' | 'churned'
  label: string
  suppressed: boolean
  visible: boolean
  count: number | null
  metrics: AdminPowerChurnCohortMetrics | null
}

export interface AdminPowerChurnComparisonRow {
  metric: string
  label: string
  kind: 'proportion' | 'continuous'
  power: number | null
  churned: number | null
  difference_pp?: number | null
  ci_95_pp?: [number, number] | null
  difference?: number | null
  ci_95?: null
  ci_method: string | null
  inference: string
}

export interface AdminPowerChurnResponse {
  cohort?: AdminAnalyticsCohort
  definition_version: string
  days: number
  start_date: string
  end_date: string
  timezone: string
  metric_window: {
    days: number
    start_date: string
    end_date: string
    start: string
    end: string
    timezone: string
  }
  filters: {
    days: number
    plan: string[] | null
    include_internal: boolean
    timezone: string
  }
  minimum_cohort_size: number
  suppressed: boolean
  suppressed_cohorts: number
  windows: Record<string, number | boolean>
  definitions: Record<string, string>
  cohorts: Record<'power' | 'churned', AdminPowerChurnCohort>
  comparison: {
    available: boolean
    suppressed: boolean
    ci_method: string | null
    continuous_inference: string
    rows: AdminPowerChurnComparisonRow[]
  }
  caveats: string[]
  generated_at: string
}

export interface AdminCollaborationCommentMetrics {
  total: number
  resolved: number
  resolution_rate: number | null
  resolution_denominator: number
  distinct_authors: number
}

export interface AdminCollaborationMentionMetrics {
  total: number
  delivered: number
  pending: number
  delivery_rate: number | null
  delivery_denominator: number
  delivery_attempts: number
  distinct_mentioned_users: number
}

export interface AdminCollaborationReviewCommentMetrics {
  total: number
  resolved: number
  resolution_rate: number | null
  resolution_denominator: number
  distinct_reviewers: number
  distinct_review_links: number
}

export interface AdminCollaborationReviewLinkMetrics {
  opens: number
  distinct_links_opened: number
}

export interface AdminCollaborationTimeToFirstReview {
  eligible_submissions: number
  reviewed_submissions: number
  denominator: number
  median_hours: number | null
  p90_hours: number | null
  suppressed: boolean
  suppression_threshold: number
}

export interface AdminCollaborationActivity {
  comments: AdminCollaborationCommentMetrics
  mentions: AdminCollaborationMentionMetrics
  review_comments: AdminCollaborationReviewCommentMetrics
  review_links: AdminCollaborationReviewLinkMetrics
  time_to_first_review: AdminCollaborationTimeToFirstReview
}

export interface AdminCollaborationTenantRow {
  tenant_id: string
  name: string
  slug: string
  plan_id: string
  active: boolean
  suppressed: boolean
  suppression_reason: string | null
  member_count: number | null
  cohort_count: number | null
  cohort_member_count: number | null
  submitted_resume_count: number | null
  activity: AdminCollaborationActivity | null
}

export interface AdminCollaborationCohortRow {
  cohort_id: string
  name: string
  suppressed: boolean
  suppression_reason: string | null
  member_count: number | null
  submission_count: number | null
  activity: AdminCollaborationActivity | null
}

export interface AdminCollaborationTenantReconciliation {
  member_count: number | null
  cohort_count: number | null
  visible_cohort_count: number | null
  suppressed_cohort_count: number | null
  cohort_member_count: number | null
  visible_cohort_member_count: number | null
  suppressed_cohort_member_count: number | null
  submitted_resume_count: number | null
  visible_cohort_submission_count: number | null
  suppressed_cohort_submission_count: number | null
}

export interface AdminCollaborationSelectedTenant extends AdminCollaborationTenantRow {
  cohorts: AdminCollaborationCohortRow[]
  suppressed_cohort_count: number | null
  reconciliation: AdminCollaborationTenantReconciliation | null
}

export interface AdminCollaborationReconciliation {
  tenant_count: number
  active_tenant_count: number
  visible_tenant_count: number
  suppressed_tenant_count: number
  tenant_member_count: number
  visible_tenant_member_count: number
  suppressed_tenant_member_count: number
  distinct_tenant_members: number
  cohort_count: number
  visible_cohort_count: number
  suppressed_cohort_count: number
  cohort_member_count: number
  visible_cohort_member_count: number
  suppressed_cohort_member_count: number
  cohort_submission_count: number
  visible_cohort_submission_count: number
  suppressed_cohort_submission_count: number
}

export interface AdminCollaborationResponse {
  days: number
  start_date: string
  end_date: string
  timezone: string
  date_range: {
    start: string
    end: string
    days: number
    timezone: string
  }
  filters: {
    days: number
    start_date: string
    end_date: string
    tenant_id: string | null
    timezone: string
  }
  minimum_group_size: number
  summary: AdminCollaborationActivity
  tenants: AdminCollaborationTenantRow[]
  suppressed_tenants: number
  reconciliation: AdminCollaborationReconciliation
  selected_tenant: AdminCollaborationSelectedTenant | null
  definitions: Record<string, string>
  generated_at: string
}

export interface AdminCareerAdoptionMetrics {
  users: number
  runs: number
  runs_per_user: number
  repeat_users: number
  repeat_rate: number
  after_optimization_users: number
  after_optimization_rate: number
  denominator?: number
  penetration?: number
}

export interface AdminCareerAdoptionSegment extends AdminCareerAdoptionMetrics {
  dimension: 'plan' | 'cohort'
  key: string
  label: string
  denominator: number
  penetration: number
}

export interface AdminCareerAdoptionFeature {
  key: 'cover_letters' | 'interview_prep' | 'career_paths'
  label: string
  event: string
  adoption: AdminCareerAdoptionMetrics | null
  segments: AdminCareerAdoptionSegment[]
}

export interface AdminCareerAdoptionReconciliationFeature {
  event_users: number
  table_users: number
  events: number
  table_rows: number
  matched: number
  unmatched_events: number
  unmatched_rows: number
}

export interface AdminCareerAdoptionResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: string
  date_range: {
    start: string
    end: string
    days: number
    timezone: string
  }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    cohort: string[] | null
    timezone: string
  }
  minimum_segment_size: number
  optimization_lookback_days: number
  audience_users: number
  suppressed: boolean
  suppressed_segments: Record<'plan' | 'cohort', number>
  features: AdminCareerAdoptionFeature[]
  reconciliation: {
    source: string
    suppressed: boolean
    audience_users?: number
    optimization_users?: number
    features: Partial<
      Record<'cover_letters' | 'interview_prep' | 'career_paths', AdminCareerAdoptionReconciliationFeature>
    >
    unattributed_events?: number
    unattributed_table_rows?: Record<string, number>
    totals?: {
      events: number
      table_rows: number
      matched: number
      unmatched_events: number
      unmatched_rows: number
      matched_rate: number
    }
  }
  definitions: Record<string, string>
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
  }
  generated_at: string
}


export interface AdminAcademicFunnelStage {
  key:
    | 'academic_cv_creates'
    | 'detection_hits'
    | 'conversions'
    | 'orcid_imports'
    | 'publication_inserts'
  label: string
  count: number | null
  users: number | null
  penetration: number | null
  forced_count?: number | null
  forced_users?: number | null
  suppressed?: boolean
  forced_suppressed?: boolean
}

export interface AdminAcademicFunnelOrcidMetrics {
  imports: number | null
  import_users: number | null
  failed_fetches: number | null
  failed_fetch_users: number | null
  failure_rate: number | null
  suppressed?: boolean
  suppressed_fields?: string[]
}

export interface AdminAcademicFunnelPostConversion {
  converted_variants: number | null
  converted_users: number | null
  variants_optimized: number | null
  variants_optimized_users: number | null
  variants_compiled: number | null
  variants_compiled_users: number | null
  variants_with_failed_compile: number | null
  optimization_rate: number | null
  compile_success_rate: number | null
  suppressed?: boolean
  suppressed_fields?: string[]
}

export interface AdminAcademicFunnelSegment {
  dimension: 'template_category' | 'template'
  key: string
  label: string
  category: string
  users: number
  academic_cv_creates: number | null
  detection_hits: number | null
  conversions: number | null
  forced_conversions: number | null
  suppressed_fields?: string[]
}

export interface AdminAcademicFunnelSuppression {
  minimum_segment_size: number
  audience_suppressed: boolean
  suppressed_segments: Record<'template_category' | 'template', number>
  suppressed_cells?: number
  complementary_applied: boolean
  rule: string
}

export interface AdminAcademicFunnelReconciliation {
  source: string
  suppressed: boolean
  audience_users?: number
  conversion_events?: number | null
  converted_variants?: number | null
  matched_events?: number | null
  unmatched_events?: number | null
  forced_events?: number | null
  parent_linked_events?: number | null
  template_linked_creates?: number | null
  manual_creates?: number | null
  unattributed_events?: number | null
  suppressed_fields?: string[]
}

export interface AdminAcademicFunnelResponse {
  cohort?: AdminAnalyticsCohort
  days: number
  start_date: string
  end_date: string
  timezone: string
  date_range: {
    start: string
    end: string
    days: number
    timezone: string
  }
  filters: {
    days: number
    start_date: string
    end_date: string
    plan: string[] | null
    cohort: string[] | null
    timezone: string
  }
  audience_users: number
  minimum_segment_size: number
  suppressed: boolean
  suppressed_segments: Record<'template_category' | 'template', number>
  suppressed_cells?: number
  suppression: AdminAcademicFunnelSuppression
  funnel: AdminAcademicFunnelStage[]
  orcid: AdminAcademicFunnelOrcidMetrics
  post_conversion: AdminAcademicFunnelPostConversion
  breakdowns: {
    template_category: AdminAcademicFunnelSegment[]
    template: AdminAcademicFunnelSegment[]
  }
  reconciliation: AdminAcademicFunnelReconciliation
  definitions: Record<string, string>
  privacy: {
    aggregate_only: boolean
    per_user_rows: boolean
    content_fields_read: string[]
    content_fields_excluded: string[]
    publication_content_read: boolean
    orcid_identifiers_read: boolean
    sensitive_attributes_inferred: boolean
  }
  generated_at: string
}

// ------------------------------------------------------------------ //
//  API client class                                                   //
// ------------------------------------------------------------------ //

export interface UploadForConversionResponse {
  success: boolean
  job_id?: string
  format: string
  filename: string
  is_direct: boolean
  latex_content?: string
}

export interface ParsePreviewResponse {
  success: boolean
  format: string
  filename: string
  name: string | null
  email: string | null
  experience_count: number
  education_count: number
  skills: string[]
  has_summary: boolean
}

export interface SemanticMatchResult {
  resume_id: string
  resume_title: string
  similarity_score: number | null
  matched_keywords: string[]
  missing_keywords: string[]
  semantic_gaps: {
    technical_skills: string[]
    soft_skills: string[]
    domain_specific: string[]
    similarity_score: number
  }
  note?: string
}

export interface SearchMatch {
  line_number: number
  line_content: string
  context_before: string[]
  context_after: string[]
  highlight_start: number
  highlight_end: number
}

export interface ResumeSearchResult {
  resume_id: string
  resume_title: string
  updated_at: string
  matches: SearchMatch[]
}

export interface SearchResponse {
  results: ResumeSearchResult[]
  total_resumes_matched: number
  query: string
}

export interface ExplainErrorRequest {
  error_message: string
  surrounding_latex?: string
  error_line?: number
}

export interface SpellCheckIssue {
  line: number
  column_start: number
  column_end: number
  severity: 'spelling' | 'grammar' | 'style'
  message: string
  replacements: string[]
  rule_id: string
}

export interface SpellCheckResponse {
  issues: SpellCheckIssue[]
  cached: boolean
}

// GitHub Integration (Feature 37)
export interface GitHubStatusResponse {
  connected: boolean
  username: string | null
  public_import: boolean
  private_sync: boolean
}

export interface OAuthStartResponse {
  authorization_url: string
}

export interface GitHubResumeStatus {
  github_sync_enabled: boolean
  github_repo_name: string | null
  github_last_sync_at: string | null
}

export interface GitHubSyncResponse {
  success: boolean
  message: string
  commit_url: string | null
}

export interface GitHubPullResponse {
  success: boolean
  latex_content: string
}

/** A single imported GitHub project (public data only). */
export interface ProjectEvidence {
  source: string
  title: string
  description: string
  tech: string[]
  metrics: { stars: number; forks: number }
  dates: { last_active: string | null }
  url: string | null
  suggested_bullets: string[]
  raw_excerpt: string
}

export interface GitHubImportResult {
  status: 'pending' | 'completed' | 'failed'
  projects: ProjectEvidence[]
  error: string | null
}

// Dropbox Integration (Feature 77)
export interface DropboxStatusResponse {
  connected: boolean
  display_name: string | null
  account_id: string | null
}

export interface DropboxResumeStatus {
  dropbox_sync_enabled: boolean
  dropbox_folder_path: string | null
  dropbox_last_sync_at: string | null
}

export interface DropboxSyncResponse {
  success: boolean
  message: string
  file_path: string | null
}

export interface DropboxPullResponse {
  success: boolean
  latex_content: string
}

// DigiLocker India identity verification pilot (#1343). Private to Settings;
// verification is server-side metadata only (no documents, raw subject/tokens).
export interface DigiLockerStatusResponse {
  enabled: boolean
  verified: boolean
  verified_at: string | null
  assurance_level: string | null
}

export interface DigiLockerCompleteResponse {
  success: boolean
  verified: boolean
  verified_at: string
  assurance_level: string
  provider: string
}

// Google Drive export (B50a). The server stores OAuth credentials; the client
// only ever receives connection state and a short-lived completion ticket.
export interface GoogleDriveStatusResponse {
  connected: boolean
  scope: 'drive.file' | null
}

export interface GoogleDriveExportResponse {
  success: true
  provider: 'google_drive'
  action: 'created' | 'updated'
  retry_behavior: 'same_file_for_resume'
}

export interface ScrapeJobResponse {
  title: string | null
  company: string | null
  description: string | null
  location: string | null
  job_type: string | null
  salary: string | null
  posted_at: string | null
  url: string
  cached: boolean
  source: 'api' | 'json_ld' | 'html' | 'og_tags'
  error: string | null
}

export interface ShareLinkResponse {
  share_token: string
  share_url: string
  created_at: string
  anonymous: boolean
  review_comments: boolean
}

export interface SharedResumeResponse {
  resume_title: string
  share_token: string
  pdf_url: string | null
  compiled_at: string | null
  accessible_text: string
  is_anonymous: boolean
  anonymous_processing: boolean
  review_comments: boolean
}

export interface ReviewCommentResponse {
  id: string
  reviewer_label: string
  content: string
  line_number: number | null
  section_tag: string | null
  page_number: number | null
  x: number | null
  y: number | null
  resolved: boolean
  created_at: string
  updated_at: string
}

export interface ReviewCommentCreateRequest {
  content: string
  line_number?: number | null
  section_tag?: string | null
  page_number?: number | null
  x?: number | null
  y?: number | null
}

export interface ReviewCommentListResponse {
  comments: ReviewCommentResponse[]
  /** True when older history exists outside the bounded response window. */
  truncated: boolean
}

export interface DateOccurrence {
  line: number
  original: string
  standardized: string
}

export interface StandardizeDatesResponse {
  occurrences: DateOccurrence[]
  standardized_latex: string
}

// Feature 55 — Age Analysis
export interface AgeEntry {
  line: number
  company_or_institution: string
  start_year: number
  end_year: number | null
  years_ago: number
  is_old: boolean
  is_prestigious: boolean
  recommendation: string
}

export interface AgeAnalysisResponse {
  entries: AgeEntry[]
  has_old_entries: boolean
}

// Feature 64 — Contact Formatter
export interface ContactChange {
  line: number
  original: string
  normalized: string
  type: 'phone' | 'linkedin' | 'github' | 'email'
}

export interface ContactFormatResponse {
  changes: ContactChange[]
  formatted_latex: string
}

// Feature 70 — Reference Page Generator
export interface ReferenceContact {
  name: string
  title: string
  company: string
  email?: string
  phone?: string
  relationship: string
}

export interface GenerateReferencesResponse {
  latex_content: string
}

// Feature 45 — Salary Estimator
export interface SalaryEstimateRequest {
  resume_latex: string
  target_role: string
  location: string
}

export interface SalaryEstimateResponse {
  currency: string
  low: number
  median: number
  high: number
  percentile: number
  key_skills: string[]
  disclaimer: string
  cached: boolean
}

export interface ExplainErrorResponse {
  success: boolean
  explanation: string
  suggested_fix: string
  corrected_code: string | null
  source: 'pattern' | 'llm' | 'error'
  cached: boolean
  processing_time: number
}

export interface SummaryVariant {
  emphasis: string
  title: string
  text: string
}

export interface GenerateSummaryRequest {
  resume_latex: string
  target_role?: string
  job_description?: string
  count?: number
}

export interface GenerateSummaryResponse {
  summaries: SummaryVariant[]
  cached: boolean
}

export interface ProofreadIssue {
  line: number
  column_start: number
  column_end: number
  category: 'weak_verb' | 'passive_voice' | 'buzzword' | 'vague' | string
  severity: 'error' | 'warning' | 'info'
  message: string
  suggestion: string | null
  original_text: string
  suggested_text: string | null
}

export interface ProofreadResponse {
  issues: ProofreadIssue[]
  summary: Record<string, number>
  overall_score: number
}

export interface GenerateBulletsRequest {
  job_title: string
  responsibility: string
  context?: string
  tone?: 'technical' | 'leadership' | 'analytical' | 'creative'
  count?: number
}

export interface GenerateBulletsResponse {
  bullets: string[]
  cached: boolean
}

export type PhraseSeniority = 'entry' | 'mid' | 'senior' | 'lead' | 'executive'
export type PhraseSignal = 'high_impact' | 'ats_friendly' | 'leadership' | 'technical_depth'

export interface PhraseLibraryRequest {
  job_title: string
  seniority: PhraseSeniority
  industry: string
  skill_category: string
  count?: number
}

export interface PhraseLibraryResponse extends Omit<PhraseLibraryRequest, 'count'> {
  phrases: Array<{ text: string; signals: PhraseSignal[] }>
  cached: boolean
}

export type RewriteAction =
  | 'improve'
  | 'shorten'
  | 'quantify'
  | 'power_verbs'
  | 'change_tone'
  | 'expand'
  | 'steer'
  | 'paraphrase'
  | 'concise'
  | 'scientific'
  | 'split'
  | 'join'

export interface RewriteRequest {
  selected_text: string
  action: RewriteAction
  context?: string
  tone?: string
  /** Free-text steer for the 'steer' action (regenerate-with-a-note). */
  instruction?: string
}

export interface RewriteResponse {
  rewritten: string
  action: string
  cached: boolean
}

export interface DocumentAssistantTurn {
  role: 'user' | 'assistant'
  content: string
}

export interface DocumentAssistantRequest {
  resume_id: string
  latex_content: string
  message: string
  history?: DocumentAssistantTurn[]
  selected_text?: string
}

export interface DocumentAssistantResponse {
  message: string
  proposed_edit: {
    target_text: string
    replacement_text: string
  } | null
}

export interface SynonymsResponse {
  synonyms: string[]
  cached: boolean
}

export interface GenerateLatexRequest {
  intent: string
  document_context?: string
}

export interface GenerateLatexResponse {
  latex: string
  cached: boolean
}

export interface GenerateLatexTableRequest {
  table_text: string
  first_row_header?: boolean
}

export interface GenerateLatexTableResponse {
  latex: string
  rows: number
  columns: number
  source: 'text' | 'image'
}

export type MathDisplayMode = 'inline' | 'display' | 'equation'

export interface GenerateLatexMathRequest {
  math_text: string
  display_mode?: MathDisplayMode
}

export interface GenerateLatexMathResponse {
  latex: string
  display_mode: MathDisplayMode
  source: 'text' | 'image'
  cached: boolean
}

export interface BulletVariantSet {
  id: string
  resume_id: string
  source_text: string
  target_label: string
  options: string[]
  created_at: string
  updated_at: string
}

export interface GenerateBulletVariantsRequest {
  resume_id: string
  source_text: string
  job_description?: string
  target_label?: string
}

export type ResumeElementType = 'bullet' | 'paragraph' | 'equation' | 'figure' | 'other'
export type ElementVersionSource = 'manual' | 'ai' | 'import' | 'restore' | 'fork'
export type ElementVersionOperation = 'create' | 'edit' | 'restore' | 'fork'

export interface ResumeElementVersion {
  id: string
  resume_id: string
  element_key: string
  element_type: ResumeElementType
  content: string
  content_hash: string
  parent_version_id: string | null
  root_version_id: string
  operation: ElementVersionOperation
  source: ElementVersionSource
  provenance: Record<string, string | number | boolean | null>
  application_id: string | null
  created_at: string
  tracker_evidence?: {
    application_id: string
    company_name: string
    role_title: string
    status: string
    applied_at: string
    source: 'user_tracker'
    interpretation: string
  } | null
}

export interface ResumeElementVersionPage {
  items: ResumeElementVersion[]
  next_cursor: string | null
}

export interface CreateResumeElementVersionRequest {
  element_key: string
  element_type?: ResumeElementType
  content: string
  source?: ElementVersionSource
  operation?: ElementVersionOperation
  provenance?: Record<string, string | number | boolean | null>
  parent_version_id?: string
  expected_head_version_id?: string
  application_id?: string
  idempotency_key?: string
}

export interface QuickTailorRequest {
  job_description: string
  company_name?: string
  role_title?: string
}

export interface QuickTailorResponse {
  fork_id: string
  job_id: string
}

export interface ConfidenceScoreResponse {
  overall: number
  writing_quality: number
  completeness: number
  quantification: number
  formatting: number
  section_order: number
  grade: 'A' | 'B' | 'C' | 'D' | 'F'
  improvements: string[]
  cached: boolean
}

export interface BibTeXEntry {
  identifier: string
  bibtex: string | null
  cite_key: string
  title: string | null
  authors: string | null
  year: number | null
  source_type: 'doi' | 'arxiv' | 'orcid' | 'unknown' | null
  cached: boolean
  error: string | null
}

export interface FetchReferencesResponse {
  entries: BibTeXEntry[]
  total: number
  successful: number
  processing_time: number
}

export interface CitationVerification {
  cite_key: string
  status: 'verified' | 'mismatch' | 'not_found' | 'error'
  source: 'crossref' | 'arxiv'
  identifier: string | null
  matched_title: string | null
  matched_authors: string | null
  matched_year: number | null
  title_similarity: number | null
  issues: string[]
}

export interface VerifyCitationsResponse {
  results: CitationVerification[]
  total: number
  verified: number
  mismatched: number
  processing_time: number
}

/**
 * Extracts a clean, human-readable message from a failed response body.
 *
 * FastAPI's `HTTPException` responses look like `{"detail": "..."}`; Pydantic
 * validation errors look like `{"detail": [{"msg": "...", ...}, ...]}`. Both
 * shapes are unwrapped into plain text here so that no downstream catch-site
 * (toast, banner) ever has to guess how to render an error — it just reads
 * `.message`. Without this, callers were dumping the raw JSON body (or a full
 * exception string) straight into the UI.
 *
 * Falls back to a short raw body / statusText / fallbackLabel when the body
 * isn't a recognizable JSON error shape, so failures are never swallowed —
 * only genuinely un-parseable bodies (long HTML error pages, etc.) are capped.
 */
function parseApiErrorMessage(bodyText: string, statusText: string, fallbackLabel?: string): string {
  const trimmed = bodyText.trim()
  if (trimmed) {
    try {
      const parsed: unknown = JSON.parse(trimmed)
      const detail = (parsed as { detail?: unknown } | null)?.detail
      if (typeof detail === 'string' && detail.trim()) return detail
      if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
        const message = (detail as { message?: unknown }).message
        if (typeof message === 'string' && message.trim()) return message
        const nestedError = (detail as { error?: unknown }).error
        if (nestedError && typeof nestedError === 'object') {
          const nestedMessage = (nestedError as { message?: unknown }).message
          if (typeof nestedMessage === 'string' && nestedMessage.trim()) return nestedMessage
        }
      }
      if (Array.isArray(detail) && detail.length > 0) {
        const messages = detail
          .map((d) =>
            d && typeof d === 'object' && 'msg' in d
              ? String((d as { msg?: unknown }).msg)
              : typeof d === 'string'
                ? d
                : null
          )
          .filter((m): m is string => Boolean(m))
        if (messages.length > 0) return messages.join('; ')
      }
      const message = (parsed as { message?: unknown } | null)?.message
      if (typeof message === 'string' && message.trim()) return message
      const topLevelError = (parsed as { error?: unknown } | null)?.error
      if (topLevelError && typeof topLevelError === 'object') {
        const errorMessage = (topLevelError as { message?: unknown }).message
        if (typeof errorMessage === 'string' && errorMessage.trim()) return errorMessage
      }
      // Recognizable JSON, but no known error field — don't dump the raw object.
    } catch {
      // Not JSON. A short plain-text body (e.g. from a proxy/load balancer) is
      // still readable; a long one (HTML error pages) is not, so cap it.
      if (trimmed.length <= 200 && !trimmed.startsWith('<')) return trimmed
    }
  }
  return statusText || fallbackLabel || 'Request failed'
}

class ApiClient {
  private authToken: string | null = null
  private tenantSlug: string | null = null
  readonly baseUrl: string = API_BASE

  // The Better Auth session is resolved asynchronously on the client, so AuthSync
  // can only hand us the Bearer token a tick or two after the first paint. Any
  // component fetching on mount would otherwise race it and get an un-retried 401.
  // `authReady` makes outbound requests wait until AuthSync has reported the
  // session state (a real token, or an explicit null for anonymous visitors).
  //
  // The wait is *bounded*: if the Better Auth session endpoint is slow or hangs,
  // we fall through after AUTH_READY_TIMEOUT_MS and send the request without a
  // token instead of deadlocking the app — including anonymous flows such as /try
  // and share pages, which need no token at all.
  // On the server there is no AuthSync, so the gate starts open.
  private static readonly AUTH_READY_TIMEOUT_MS = 8000
  private authReady: Promise<void> = Promise.resolve()
  private resolveAuthReady: (() => void) | null = null
  private authDeadlineStarted = false
  private jobListContextVersion = 0
  private listJobsInFlight: Promise<{ jobs: JobStateResponse[] }> | null = null
  private meContextVersion = 0
  private meInFlight: {
    authToken: string | null
    tenantSlug: string | null
    contextVersion: number
    promise: Promise<MeResponse>
  } | null = null

  constructor() {
    if (typeof window !== 'undefined') {
      const match = document.cookie.match(/(?:^|;\s*)latexy_tenant_slug=([^;]+)/)
      const cookieSlug = match ? decodeURIComponent(match[1]) : ''
      if (/^[a-z0-9-]{3,40}$/.test(cookieSlug)) this.tenantSlug = cookieSlug
      const reported = new Promise<void>((resolve) => {
        this.resolveAuthReady = resolve
      })
      this.authReady = reported
    }
  }

  // Fallback leg of the auth gate — opens it if AuthSync never reports in.
  private authReadyDeadline(): Promise<void> {
    return new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        if (this.resolveAuthReady) {
          const release = this.resolveAuthReady
          this.resolveAuthReady = null
          release()
          console.warn(
            '[apiClient] auth session did not resolve within ' +
              `${ApiClient.AUTH_READY_TIMEOUT_MS}ms — proceeding unauthenticated`
          )
        }
        resolve()
      }, ApiClient.AUTH_READY_TIMEOUT_MS)
      // Never keep a test runner / SSR process alive just for this timer.
      ;(timer as unknown as { unref?: () => void }).unref?.()
    })
  }

  private async waitForAuthReady(): Promise<void> {
    if (!this.resolveAuthReady) return
    if (!this.authDeadlineStarted) {
      this.authDeadlineStarted = true
      void this.authReadyDeadline()
    }
    await this.authReady
  }

  setAuthToken(token: string | null): void {
    if (this.authToken !== token) {
      this.jobListContextVersion += 1
      this.listJobsInFlight = null
      this.meContextVersion += 1
      this.meInFlight = null
    }
    this.authToken = token
    // Only a real token opens the gate here. Pages that mirror their own session
    // token into the client must not be able to open it with a null while
    // AuthSync is still hydrating — that is precisely the race the gate exists to
    // prevent. AuthSync calls markAuthResolved() for the anonymous case.
    if (token) this.markAuthResolved()
  }

  // Called by AuthSync once the Better Auth session state is known, including
  // when there is no session at all.
  markAuthResolved(): void {
    this.resolveAuthReady?.()
    this.resolveAuthReady = null
  }

  getAuthToken(): string | null {
    return this.authToken
  }

  setTenantSlug(slug: string | null): void {
    const nextSlug = slug && /^[a-z0-9-]{3,40}$/.test(slug) ? slug : null
    if (this.tenantSlug !== nextSlug) {
      this.jobListContextVersion += 1
      this.listJobsInFlight = null
      this.meContextVersion += 1
      this.meInFlight = null
    }
    this.tenantSlug = nextSlug
  }

  private headers(extra: Record<string, string> = {}, includeJsonContentType: boolean = true): HeadersInit {
    const h: Record<string, string> = {
      ...(typeof window !== 'undefined' ? createTraceHeaders() : {}),
      ...extra,
    }
    if (includeJsonContentType && !('Content-Type' in h)) {
      h['Content-Type'] = 'application/json'
    }
    if (this.authToken) h['Authorization'] = `Bearer ${this.authToken}`
    if (this.tenantSlug) h['X-Tenant-Slug'] = this.tenantSlug
    for (const [key, value] of Object.entries(h)) {
      if (value === '') delete h[key]
    }
    return h
  }

  private shouldSendJsonContentType(init: RequestInit): boolean {
    const method = (init.method ?? 'GET').toUpperCase()
    if (method === 'GET' || method === 'HEAD') return false
    if (init.body == null) return false
    return !(typeof FormData !== 'undefined' && init.body instanceof FormData)
  }

  private assertAccountContextCurrent(accountContext?: AccountPreferenceRequestContext): void {
    if (
      accountContext
      && (this.authToken !== accountContext.authToken || !accountContext.isCurrent())
    ) {
      throw new Error('Account request context changed before dispatch')
    }
  }

  // Single entry point for every authenticated fetch. It waits for the auth gate
  // and builds the headers *after* the wait, so the guarantee is structural: no
  // call site can accidentally send a request with a not-yet-published token.
  private async authedFetch(
    url: string,
    init: RequestInit = {},
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<Response> {
    await this.waitForAuthReady()
    this.assertAccountContextCurrent(accountContext)
    if (init.signal?.aborted) throw new DOMException('Aborted', 'AbortError')
    const headers: Record<string, string> = {
      ...(this.headers({}, this.shouldSendJsonContentType(init)) as Record<string, string>),
      ...((init.headers as Record<string, string> | undefined) ?? {}),
    }
    if (headers['Content-Type'] === '') {
      delete headers['Content-Type']
    }
    return fetch(url, { ...init, headers })
  }

  private async request<T>(
    path: string,
    init: RequestInit = {},
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<T> {
    const res = await this.authedFetch(`${API_BASE}${path}`, init, accountContext)
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    if (res.status === 204) {
      return undefined as T
    }
    const responseHeaders = res.headers as
      | { get?: (name: string) => string | null }
      | Record<string, string>
      | undefined
    const plainResponseHeaders =
      typeof responseHeaders?.get === 'function'
        ? undefined
        : (responseHeaders as Record<string, string> | undefined)
    const contentType =
      (typeof responseHeaders?.get === 'function'
        ? responseHeaders.get('content-type')
        : plainResponseHeaders?.['content-type'] ?? plainResponseHeaders?.['Content-Type']) || ''
    if (contentType.includes('application/json') || (!contentType && typeof res.json === 'function')) {
      return res.json() as Promise<T>
    }
    if (contentType) {
      throw new Error(`Unexpected response type ${contentType} from ${path}`)
    }
    return (await res.text()) as T
  }

  // ---------------------------------------------------------------- //
  //  Health                                                           //
  // ---------------------------------------------------------------- //

  async health(): Promise<HealthResponse> {
    return this.request<HealthResponse>('/health')
  }

  async createWebSocketTicket(
    purpose: 'jobs' | 'collab',
    resumeId?: string,
  ): Promise<WebSocketTicketResponse> {
    return this.request<WebSocketTicketResponse>('/ws/ticket', {
      method: 'POST',
      body: JSON.stringify({
        purpose,
        resume_id: purpose === 'collab' ? resumeId : undefined,
      }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Job submission                                                   //
  // ---------------------------------------------------------------- //

  async submitJob(req: JobSubmitRequest, accountContext?: AccountPreferenceRequestContext): Promise<JobSubmitResponse> {
    const response = await this.request<JobSubmitResponse>('/jobs/submit', {
      method: 'POST',
      body: JSON.stringify(req),
    }, accountContext)
    if (typeof window !== 'undefined') {
      trackBusinessEvent('job_submit', '/jobs/submit', { jobType: req.job_type })
    }
    return response
  }

  // ---------------------------------------------------------------- //
  //  Job state & result                                               //
  // ---------------------------------------------------------------- //

  async getJobState(jobId: string, fingerprint?: string): Promise<JobStateResponse> {
    return this.request<JobStateResponse>(`/jobs/${encodeURIComponent(jobId)}/state`, { headers: fingerprint ? { 'X-Device-Fingerprint': fingerprint } : undefined })
  }

  async getJobResult(jobId: string): Promise<JobResultResponse> {
    // Backend shape is { success, job_id, result: {...}, error }. Unwrap `result`
    // into the flat JobResultResponse the rest of the app expects.
    const raw = await this.request<{
      success: boolean
      job_id: string
      result?: Record<string, unknown>
      error?: string
      error_code?: string
      error_class?: string
    }>(`/jobs/${encodeURIComponent(jobId)}/result`)
    if (raw.job_id !== jobId) {
      throw new Error('Job result identity mismatch')
    }
    const nestedJobId = raw.result?.job_id
    if (typeof nestedJobId === 'string' && nestedJobId !== raw.job_id) {
      throw new Error('Nested job result identity mismatch')
    }
    // The envelope is the owner-scoped identity boundary. A stale/corrupt
    // nested payload must not be relabeled as the requested job before
    // useJobStream validates the recovered result.
    const nestedErrorCode = typeof raw.result?.error_code === 'string' ? raw.result.error_code : undefined
    const nestedErrorClass = typeof raw.result?.error_class === 'string' ? raw.result.error_class : undefined
    return {
      ...(raw.result || {}),
      success: raw.success,
      job_id: raw.job_id,
      error: raw.error,
      error_code: raw.error_code ?? nestedErrorCode,
      error_class: raw.error_class ?? nestedErrorClass,
    } as JobResultResponse
  }

  async listJobs(): Promise<{ jobs: JobStateResponse[] }> {
    await this.waitForAuthReady()
    if (this.listJobsInFlight) return this.listJobsInFlight
    const contextVersion = this.jobListContextVersion
    // Match the FastAPI route's canonical trailing slash. Calling `/jobs`
    // forces a 307 + second request, doubling this fetch on every dashboard
    // refresh and spending two rate-limit units for one logical read.
    const pending = this.request<{ jobs: JobStateResponse[] }>('/jobs/').then((result) => {
      if (this.jobListContextVersion !== contextVersion) {
        throw new Error('Job-list authentication context changed. Please retry.')
      }
      return result
    })
    this.listJobsInFlight = pending
    try {
      return await pending
    } finally {
      if (this.listJobsInFlight === pending) this.listJobsInFlight = null
    }
  }

  // ---------------------------------------------------------------- //
  //  Resumes (Workspace)                                             //
  // ---------------------------------------------------------------- //

  async listResumes(page: number = 1, limit: number = 20, archived = false): Promise<ResumeResponse[]> {
    const data = await this.request<PaginatedResumesResponse>(
      `/resumes/?page=${page}&limit=${limit}${archived ? '&archived=true' : ''}`
    )
    return data.resumes ?? []
  }

  async listResumesPaginated(page: number = 1, limit: number = 20, archived = false): Promise<PaginatedResumesResponse> {
    return this.request<PaginatedResumesResponse>(
      `/resumes/?page=${page}&limit=${limit}${archived ? '&archived=true' : ''}`
    )
  }

  /** Load every resume page for library and picker surfaces. */
  async listAllResumes(archived = false): Promise<ResumeResponse[]> {
    const limit = 200
    const first = await this.listResumesPaginated(1, limit, archived)
    const resumes = [...(first.resumes ?? [])]
    const pages = Math.max(first.pages ?? 1, Math.ceil((first.total ?? resumes.length) / limit))
    for (let page = 2; page <= pages; page += 1) {
      const next = await this.listResumesPaginated(page, limit, archived)
      resumes.push(...(next.resumes ?? []))
    }
    return resumes
  }

  async updateResumeTags(resumeId: string, tags: string[]): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/tags`, {
      method: 'PATCH',
      body: JSON.stringify({ tags }),
    })
  }

  async pinResume(resumeId: string): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/pin`, {
      method: 'PATCH',
    })
  }

  async unpinResume(resumeId: string): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/unpin`, {
      method: 'PATCH',
    })
  }

  async archiveResume(resumeId: string): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/archive`, {
      method: 'PATCH',
    })
  }

  async unarchiveResume(resumeId: string): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/unarchive`, {
      method: 'PATCH',
    })
  }

  async getResume(resumeId: string): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}`)
  }

  async getLatestAcceptedArtifact(resumeId: string, accountContext: AccountPreferenceRequestContext, signal?: AbortSignal) {
    return fetchAcceptedArtifact(
      (requestSignal) => this.authedFetch(
        `${API_BASE}/resumes/${encodeURIComponent(resumeId)}/latest-accepted-artifact`,
        { cache: 'no-store', signal: requestSignal },
        accountContext,
      ),
      async (response) => {
        if (!response.ok) {
          const bodyText = await response.text().catch(() => '')
          throw new Error(`HTTP ${response.status}: ${parseApiErrorMessage(bodyText, response.statusText)}`)
        }
        return response.json() as Promise<{
          artifact: (import('@/lib/event-types').RenderArtifact & { job_id: string }) | null
          source_sha256: string
          content_revision: number
        }>
      },
      signal,
    )
  }

  async createResume(resume: ResumeCreate): Promise<ResumeResponse> {
    return this.request<ResumeResponse>('/resumes/', {
      method: 'POST',
      body: JSON.stringify(resume),
    })
  }

  async getBuilderCapabilities(): Promise<BuilderCapabilitiesResponse> {
    return this.request<BuilderCapabilitiesResponse>('/resumes/builder/capabilities', { cache: 'no-store' })
  }

  async getBuilderTemplates(): Promise<BuilderTemplateResponse[]> {
    return this.request<BuilderTemplateResponse[]>('/resumes/builder/templates')
  }

  async seedBuilderFromUpload(file: File): Promise<BuilderSeedUploadResponse> {
    const form = new FormData()
    form.append('file', file)
    const res = await this.authedFetch(`${API_BASE}/resumes/builder/v1/seed-upload`, {
      method: 'POST',
      body: form,
      credentials: 'include',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      try {
        const payload = JSON.parse(bodyText) as {
          error?: { code?: unknown; message?: unknown; details?: { issues?: unknown } }
        }
        const issues = payload.error?.details?.issues
        if (payload.error?.code === 'resume_validation_error' && Array.isArray(issues)) {
          throw new BuilderSeedValidationError(
            typeof payload.error.message === 'string' ? payload.error.message : 'Resume data failed validation.',
            issues as ResumeValidationIssue[],
          )
        }
      } catch (error) {
        if (error instanceof BuilderSeedValidationError) throw error
      }
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.json()
  }

  async createBuilderResume(body: {
    title: string
    template_id: string
    structured_content?: StructuredResume
  }): Promise<BuilderResumeResponse> {
    return this.request<BuilderResumeResponse>('/resumes/builder/v1', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getBuilderResume(resumeId: string): Promise<BuilderResumeResponse> {
    return this.request<BuilderResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/builder/v1`)
  }

  async updateBuilderResume(
    resumeId: string,
    body: {
      title?: string
      template_id?: string
      structured_content?: StructuredResume
      force_reattach?: boolean
      expected_structured_version?: number
      expected_latex_content?: string
    }
  ): Promise<BuilderResumeResponse> {
    return this.request<BuilderResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/builder/v1`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    })
  }

  async mergeResumes(
    resumeIds: string[],
    sectionChoices: Record<string, string>
  ): Promise<{ merged_latex: string; new_resume_id: string }> {
    return this.request<{ merged_latex: string; new_resume_id: string }>(
      '/resumes/merge',
      {
        method: 'POST',
        body: JSON.stringify({
          resume_ids: resumeIds,
          section_choices: sectionChoices,
        }),
      }
    )
  }

  async updateResume(
    resumeId: string,
    resume: ResumeUpdate
  ): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}`, {
      method: 'PUT',
      body: JSON.stringify(resume),
    })
  }

  /**
   * Atomically decide a collaboration suggestion on the server. The backend
   * compares expected_content while locking the resume row and returns the
   * exact committed source so a client can recover after a pre-Yjs crash.
   */
  async decideSuggestion(
    resumeId: string,
    decision: SuggestionDecisionRequest,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<SuggestionDecisionResponse> {
    return this.request<SuggestionDecisionResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/suggestion-decisions`,
      {
        method: 'POST',
        body: JSON.stringify(decision),
      },
      accountContext,
    )
  }

  /** Confirm a peer's Y.Map decision against the server before changing UI state. */
  async getSuggestionDecision(
    resumeId: string,
    suggestionId: string,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<SuggestionDecisionResponse> {
    return this.request<SuggestionDecisionResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/suggestion-decisions/${encodeURIComponent(suggestionId)}`,
      {}, accountContext,
    )
  }

  async deleteResume(resumeId: string): Promise<void> {
    const res = await this.authedFetch(`${API_BASE}/resumes/${encodeURIComponent(resumeId)}`, {
      method: 'DELETE',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, res.statusText, `Delete failed (${res.status})`))
    }
  }

  async updateResumeSettings(
    resumeId: string,
    settings: CompileSettings & { custom_flags?: string; last_persona?: string }
  ): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/settings`, {
      method: 'PATCH',
      body: JSON.stringify(settings),
    })
  }

  async getResumeStats(): Promise<ResumeStats> {
    return this.request<ResumeStats>('/resumes/stats')
  }

  // ---------------------------------------------------------------- //
  //  Analytics                                                       //
  // ---------------------------------------------------------------- //

  async getMyAnalytics(days: number = 30): Promise<UserAnalyticsResponse> {
    return this.request<UserAnalyticsResponse>(`/analytics/me?days=${days}`)
  }

  async getMyAnalyticsTimeseries(days: number = 30): Promise<UserAnalyticsTimeseriesResponse> {
    return this.request<UserAnalyticsTimeseriesResponse>(`/analytics/me/timeseries?days=${days}`)
  }

  async getAdminAnalyticsOverview(days: number = 30, includeInternal: boolean = false): Promise<AdminAnalyticsOverviewResponse> {
    const qs = new URLSearchParams({ days: String(days) })
    if (includeInternal) qs.set('include_internal', 'true')
    return this.request<AdminAnalyticsOverviewResponse>(`/analytics/admin/overview?${qs}`)
  }

                  //
  // ---------------------------------------------------------------- //

  async getAdminSavedViews(params?: {
    scope?: AdminSavedViewScope
    visibility?: AdminSavedViewVisibility
    limit?: number
    offset?: number
  }): Promise<AdminSavedViewList> {
    const qs = new URLSearchParams()
    if (params?.scope) qs.set('scope', params.scope)
    if (params?.visibility) qs.set('visibility', params.visibility)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSavedViewList>(`/admin/saved-views${suffix}`)
  }

  async getAdminSavedViewCatalog(): Promise<AdminSavedViewCatalog> {
    return this.request<AdminSavedViewCatalog>('/admin/saved-views/catalog')
  }

  async createAdminSavedView(body: AdminSavedViewInput): Promise<AdminSavedView> {
    return this.request<AdminSavedView>('/admin/saved-views', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async updateAdminSavedView(
    id: string,
    body: AdminSavedViewUpdateInput,
  ): Promise<AdminSavedView> {
    return this.request<AdminSavedView>(
      `/admin/saved-views/${encodeURIComponent(id)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async deleteAdminSavedView(
    id: string,
    version: number,
    reason: string,
  ): Promise<{ id: string; deleted: boolean; version: number }> {
    const qs = new URLSearchParams({
      version: String(version),
      confirm: 'true',
      reason,
    })
    return this.request<{ id: string; deleted: boolean; version: number }>(
      `/admin/saved-views/${encodeURIComponent(id)}?${qs}`,
      { method: 'DELETE' },
    )
  }

  async getAdminSegmentFields(): Promise<AdminSegmentFieldsResponse> {
    return this.request<AdminSegmentFieldsResponse>('/admin/segments/fields')
  }

  async getAdminSegments(params?: {
    visibility?: AdminSavedViewVisibility
    limit?: number
    offset?: number
  }): Promise<AdminSegmentList> {
    const qs = new URLSearchParams()
    if (params?.visibility) qs.set('visibility', params.visibility)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSegmentList>(`/admin/segments${suffix}`)
  }

  async createAdminSegment(body: AdminSegmentInput): Promise<AdminSegment> {
    return this.request<AdminSegment>('/admin/segments', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async updateAdminSegment(
    id: string,
    body: AdminSegmentUpdateInput,
  ): Promise<AdminSegment> {
    return this.request<AdminSegment>(
      `/admin/segments/${encodeURIComponent(id)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async deleteAdminSegment(
    id: string,
    version: number,
    reason: string,
  ): Promise<{ id: string; deleted: boolean; version: number }> {
    const qs = new URLSearchParams({
      version: String(version),
      confirm: 'true',
      reason,
    })
    return this.request<{ id: string; deleted: boolean; version: number }>(
      `/admin/segments/${encodeURIComponent(id)}?${qs}`,
      { method: 'DELETE' },
    )
  }

  async previewAdminSegment(
    body: AdminSegmentDefinition,
    groupBy?: 'plan' | 'role' | 'verified' | null,
  ): Promise<AdminSegmentPreview> {
    return this.request<AdminSegmentPreview>('/admin/segments/preview', {
      method: 'POST',
      body: JSON.stringify({ definition: body, group_by: groupBy ?? null }),
    })
  }

  async previewSavedAdminSegment(
    id: string,
    groupBy?: 'plan' | 'role' | 'verified' | null,
  ): Promise<AdminSegmentPreview> {
    const qs = new URLSearchParams()
    if (groupBy) qs.set('group_by', groupBy)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSegmentPreview>(
      `/admin/segments/${encodeURIComponent(id)}/preview${suffix}`,
    )
  }

  async getAdminDailyMetrics(days: number = 30): Promise<AdminDailyMetricsResponse> {
    return this.request<AdminDailyMetricsResponse>(
      `/admin/analytics/daily-metrics?days=${encodeURIComponent(String(days))}`,
    )
  }

  async getAdminActivityFeed(params?: {
    cursor?: string | null
    limit?: number
  }): Promise<AdminActivityFeedResponse> {
    const qs = new URLSearchParams()
    if (params?.cursor) qs.set('cursor', params.cursor)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminActivityFeedResponse>(`/admin/analytics/activity${suffix}`)
  }

  async getAdminReleases(days: number = 30): Promise<AdminReleasesResponse> {
    return this.request<AdminReleasesResponse>(
      `/admin/releases?days=${encodeURIComponent(String(days))}`,
    )
  }

  async createAdminRelease(body: AdminReleaseCreateInput): Promise<AdminReleaseEvent> {
    return this.request<AdminReleaseEvent>('/admin/releases', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  /**
   * Run one server-side allowlisted HogQL template. The method intentionally
   * sends only a template id and validated params; there is no raw SQL field.
   */
  async queryAdminHogQL(payload: AdminHogQLQueryRequest): Promise<AdminHogQLQueryResponse> {
    const res = await this.authedFetch(`${API_BASE}/admin/analytics/hogql`, {
      method: 'POST',
      body: JSON.stringify({
        template: payload.template,
        params: payload.params ?? {},
      }),
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      const error = new Error(
        `HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`,
      ) as Error & { code?: string; status?: string; statusCode?: number }
      error.statusCode = res.status
      try {
        const parsed = JSON.parse(bodyText) as { detail?: unknown }
        const detail = parsed?.detail
        if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
          const code = (detail as { code?: unknown }).code
          const status = (detail as { status?: unknown }).status
          if (typeof code === 'string') error.code = code
          if (typeof status === 'string') error.status = status
        }
      } catch {
        // Non-JSON error bodies keep only the generic HTTP status message.
      }
      throw error
    }
    return res.json() as Promise<AdminHogQLQueryResponse>
  }

  // ---------------------------------------------------------------- //
  //  Job cancellation                                                 //
  // ---------------------------------------------------------------- //

  async cancelJob(jobId: string): Promise<void> {
    const res = await this.authedFetch(`${API_BASE}/jobs/${encodeURIComponent(jobId)}`, {
      method: 'DELETE',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, res.statusText, `Cancel failed (${res.status})`))
    }
  }

  // ---------------------------------------------------------------- //
  //  PDF download                                                     //
  // ---------------------------------------------------------------- //

  getPdfUrl(jobId: string): string {
    return `${API_BASE}/download/${encodeURIComponent(jobId)}`
  }

  async downloadPdf(jobId: string, signal?: AbortSignal): Promise<Blob> {
    const res = await this.authedFetch(this.getPdfUrl(jobId), { signal })
    if (!res.ok) throw new Error(`PDF download failed: HTTP ${res.status}`)
    return res.blob()
  }

  /**
   * Fetch a short-lived, pre-signed PDF URL without API credentials.
   *
   * Presigned links are bearer capabilities: they must not receive the API
   * bearer token, trace headers, or telemetry context, and must never appear
   * in a log line or error message. Callers fall back to the stable
   * `/download/{jobId}` route when this throws (for example expiry, revocation,
   * or a missing R2 CORS policy for browser fetches).
   */
  async fetchPdfFromUrl(url: string, signal?: AbortSignal): Promise<Blob> {
    const res = await fetch(url, {
      method: 'GET',
      credentials: 'omit',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
      signal,
    })
    if (!res.ok) throw new Error(`Presigned PDF fetch failed: HTTP ${res.status}`)
    const blob = await res.blob()
    if (!blob.size) throw new Error('Presigned PDF response was empty')
    const header = new Uint8Array(await blob.slice(0, 5).arrayBuffer())
    const isPdf = header.length === 5
      && header[0] === 0x25 && header[1] === 0x50 && header[2] === 0x44 && header[3] === 0x46 && header[4] === 0x2d
    if (!isPdf) throw new Error('Presigned PDF response was not a PDF')
    return blob
  }

  async downloadArtifactPdf(
    jobId: string,
    artifactId: string,
    fingerprint?: string,
    signal?: AbortSignal,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<Blob> {
    const url = `${API_BASE}/download/${encodeURIComponent(jobId)}/preview/${encodeURIComponent(artifactId)}`
    const headers = fingerprint ? { 'X-Device-Fingerprint': fingerprint } : undefined
    for (let attempt = 0; ; attempt += 1) {
      const res = await this.authedFetch(url, { signal, headers }, accountContext)
      if (res.ok) return res.blob()
      if (res.status !== 429 || attempt >= 2) throw new Error(`PDF preview failed: HTTP ${res.status}`)

      // A rate-limited artifact read is safe to retry: it is a GET for the same
      // immutable, owner-scoped artifact. Bound the wait so a stale preview
      // cannot hold the editor indefinitely, and stop immediately on identity
      // change/unmount via the caller's abort signal.
      const retryAfter = res.headers.get('Retry-After')
      const numericRetryAfter = retryAfter == null ? NaN : Number(retryAfter)
      const requestedDelay = Number.isFinite(numericRetryAfter)
        ? numericRetryAfter * 1000
        : retryAfter ? Date.parse(retryAfter) - Date.now() : NaN
      const delay = Number.isFinite(requestedDelay) && requestedDelay >= 0
        ? requestedDelay
        : 250 * (attempt + 1)
      if (delay > 3000) throw new Error('PDF preview failed: HTTP 429')
      await new Promise<void>((resolve, reject) => {
        if (signal?.aborted) { reject(new DOMException('Aborted', 'AbortError')); return }
        let timer: ReturnType<typeof setTimeout>
        const onAbort = () => {
          clearTimeout(timer)
          signal?.removeEventListener('abort', onAbort)
          reject(new DOMException('Aborted', 'AbortError'))
        }
        timer = setTimeout(() => {
          signal?.removeEventListener('abort', onAbort)
          resolve()
        }, delay)
        signal?.addEventListener('abort', onAbort, { once: true })
      })
    }
  }

  async getArtifactGeometry(jobId: string, artifactId: string, fingerprint?: string, signal?: AbortSignal) {
    return this.request<import('@/lib/resume-engine-types').ArtifactGeometry>(`/download/${encodeURIComponent(jobId)}/preview/${encodeURIComponent(artifactId)}/geometry`, {
      signal, headers: fingerprint ? { 'X-Device-Fingerprint': fingerprint } : undefined,
    })
  }

  async getEngineCapability(signal?: AbortSignal) {
    const response = await this.authedFetch(`${API_BASE}/public/engine/capabilities`, { signal, cache: 'no-store' })
    return readEngineCapability(response)
  }

  async getEngineProviders(accountContext: AccountPreferenceRequestContext, signal?: AbortSignal) {
    return this.request<import('@/lib/resume-engine-types').EngineProviderOptions>('/resumes/engine/providers', { signal }, accountContext)
  }

  async optimizeEngineDocument(resumeId: string, body: {
    expected_content_revision: number; expected_source_sha256: string; job_description: string
    effort: import('@/lib/resume-engine-types').OptimizationEffort
    provider?: import('@/lib/resume-engine-types').EngineProvider
    provider_model?: string
  }, accountContext?: AccountPreferenceRequestContext) {
    return this.request<JobSubmitResponse>(`/resumes/${encodeURIComponent(resumeId)}/engine/optimize`, {
      method: 'POST', body: JSON.stringify(body),
    }, accountContext)
  }

  async getEngineRun(resumeId: string, runId: string) {
    return this.request<import('@/lib/resume-engine-types').SemanticOptimizationRun>(`/resumes/${encodeURIComponent(resumeId)}/engine/runs/${encodeURIComponent(runId)}`)
  }

  async decideEngineRun(resumeId: string, runId: string, body: {
    accept_patch_ids: string[]; reject_patch_ids: string[]; expected_content_revision: number; expected_source_sha256: string
  }, accountContext?: AccountPreferenceRequestContext) {
    return this.request<{ latex_content: string; document: import('@/lib/resume-engine-types').ResumeEngineDocument;
      decisions: import('@/lib/resume-engine-types').OptimizationDecisions }>(`/resumes/${encodeURIComponent(resumeId)}/engine/runs/${encodeURIComponent(runId)}/decisions`, {
      method: 'POST', body: JSON.stringify(body),
    }, accountContext)
  }

  async getGuestEngineDocument(latex_content: string) {
    return this.request<{ document: import('@/lib/resume-engine-types').ResumeEngineDocument; latex_content: string }>('/public/engine/document', {
      method: 'POST', body: JSON.stringify({ latex_content }),
    })
  }

  async patchGuestEngineDocument(body: {
    latex_content: string; expected_source_sha256: string
    patches: Array<{ node_id: string; expected_node_revision: string; text: string }>
  }) {
    return this.request<{ document: import('@/lib/resume-engine-types').ResumeEngineDocument; latex_content: string }>('/public/engine/document/patch', {
      method: 'POST', body: JSON.stringify(body),
    })
  }

  async getEngineDocument(resumeId: string) {
    return this.request<{ document: import('@/lib/resume-engine-types').ResumeEngineDocument; latex_content: string }>(`/resumes/${encodeURIComponent(resumeId)}/engine/document`)
  }

  async uploadPdfImport(file: File, accountContext: AccountPreferenceRequestContext, signal?: AbortSignal) {
    const body = new FormData()
    body.append('file', file)
    return this.request<import('@/lib/pdf-import-types').PdfImportReceipt>('/resumes/imports/pdf', {
      method: 'POST', body, signal,
    }, accountContext)
  }

  async getPdfImport(importId: string, accountContext: AccountPreferenceRequestContext, signal?: AbortSignal) {
    return this.request<import('@/lib/pdf-import-types').PdfImportReceipt>(`/resumes/imports/${encodeURIComponent(importId)}`, { signal }, accountContext)
  }

  async getResumePdfImport(resumeId: string, accountContext: AccountPreferenceRequestContext, signal?: AbortSignal) {
    return this.request<import('@/lib/pdf-import-types').PdfImportReceipt>(`/resumes/${encodeURIComponent(resumeId)}/engine/import`, { signal }, accountContext)
  }

  async downloadPdfImportOriginal(importId: string, accountContext: AccountPreferenceRequestContext, signal?: AbortSignal): Promise<Blob> {
    const response = await this.authedFetch(`${API_BASE}/resumes/imports/${encodeURIComponent(importId)}/original`, { signal }, accountContext)
    if (!response.ok) throw new Error(`Original PDF could not be loaded (HTTP ${response.status})`)
    const declared = Number(response.headers.get('Content-Length'))
    if (Number.isFinite(declared) && declared > 10 * 1024 * 1024) throw new Error('Original PDF exceeds the import size limit')
    const blob = await response.blob()
    if (blob.size > 10 * 1024 * 1024 || !blob.size) throw new Error('Original PDF has an invalid size')
    return blob
  }

  async adaptPdfImport(importId: string, body: {
    template_id: string; title: string; expected_original_sha256: string
    field_edits?: Array<{ node_id: string; expected_node_revision: string; text: string }>
  }, accountContext: AccountPreferenceRequestContext, signal?: AbortSignal) {
    return this.request<import('@/lib/pdf-import-types').PdfImportAdaptation>(`/resumes/imports/${encodeURIComponent(importId)}/adapt`, {
      method: 'POST', body: JSON.stringify(body), signal,
    }, accountContext)
  }

  async patchEngineDocument(resumeId: string, body: {
    expected_content_revision: number; expected_source_sha256: string; merge_disjoint: boolean
    patches: Array<{ node_id: string; expected_node_revision: string; text: string }>
  }, accountContext?: AccountPreferenceRequestContext) {
    return this.request<{ latex_content: string; document: import('@/lib/resume-engine-types').ResumeEngineDocument }>(`/resumes/${encodeURIComponent(resumeId)}/engine/document`, {
      method: 'PATCH', body: JSON.stringify(body),
    }, accountContext)
  }

  async reorderEngineDocument(resumeId: string, body: {
    expected_content_revision: number; expected_source_sha256: string; container_id: string; ordered_ids: string[]
  }, accountContext: AccountPreferenceRequestContext) {
    return this.request<{ latex_content: string; document: import('@/lib/resume-engine-types').ResumeEngineDocument }>(`/resumes/${encodeURIComponent(resumeId)}/engine/structure`, {
      method: 'POST', body: JSON.stringify(body),
    }, accountContext)
  }

  async downloadArtifactSynctex(jobId: string, artifactId: string, fingerprint?: string, signal?: AbortSignal): Promise<string | null> {
    const response = await this.authedFetch(`${API_BASE}/download/${encodeURIComponent(jobId)}/preview/${encodeURIComponent(artifactId)}/synctex`, {
      signal, headers: fingerprint ? { 'X-Device-Fingerprint': fingerprint } : undefined,
    })
    if (!response.ok) return null
    return response.text()
  }

  async downloadSynctex(jobId: string, signal?: AbortSignal): Promise<string | null> {
    const res = await this.authedFetch(
      `${API_BASE}/download/${encodeURIComponent(jobId)}/synctex`,
      { signal },
    )
    // SyncTeX is an optional enhancement. A compile may legitimately omit it,
    // so callers should quietly disable source↔PDF sync rather than surface a
    // document-preview error.
    if (!res.ok) return null
    return res.text()
  }

  async getPdfBlobUrl(jobId: string): Promise<{ url: string; revoke: () => void }> {
    const blob = await this.downloadPdf(jobId)
    const url = URL.createObjectURL(blob)
    return { url, revoke: () => URL.revokeObjectURL(url) }
  }

  // ---------------------------------------------------------------- //
  //  Trial system                                                     //
  // ---------------------------------------------------------------- //

  async getTrialStatus(fingerprint: string): Promise<TrialStatusResponse> {
    return this.request<TrialStatusResponse>(
      `/public/trial-status?fingerprint=${encodeURIComponent(fingerprint)}`
    )
  }

  async trackUsage(
    fingerprint: string,
    action: string,
    resourceType?: string,
    metadata?: Record<string, unknown>
  ): Promise<void> {
    await fetch(`${API_BASE}/public/track-usage`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        deviceFingerprint: fingerprint,
        action,
        resourceType,
        metadata,
      }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Convenience wrappers (for pages that submit directly)           //
  // ---------------------------------------------------------------- //

  async compileLatex(body: {
    latex_content: string
    device_fingerprint?: string
    user_plan?: string
    resume_id?: string
    compiler?: LatexCompiler
    /** Auto-compile typing previews render in draft mode; explicit builds stay full. */
    preview?: boolean
  }, accountContext?: AccountPreferenceRequestContext): Promise<JobSubmitResponse> {
    return this.submitJob({
      job_type: 'latex_compilation',
      latex_content: body.latex_content,
      device_fingerprint: body.device_fingerprint,
      user_plan: body.user_plan,
      metadata: body.preview ? { ...(body.resume_id ? { resume_id: body.resume_id } : {}), preview: true }
        : body.resume_id ? { resume_id: body.resume_id } : undefined,
      compiler: body.compiler,
    }, accountContext)
  }

  async autoFitResume(body: {
    latex_content: string
    resume_id: string
    compiler?: LatexCompiler
    intensity?: number
  }): Promise<JobSubmitResponse> {
    return this.submitJob({
      job_type: 'auto_fit',
      latex_content: body.latex_content,
      metadata: { resume_id: body.resume_id },
      compiler: body.compiler,
      auto_fit_intensity: body.intensity,
    })
  }

  async optimizeAndCompile(body: {
    latex_content: string
    job_description?: string
    optimization_level?: OptimizationLevel
    device_fingerprint?: string
    user_plan?: string
    target_sections?: string[]
    custom_instructions?: string
    model?: string
    resume_id?: string
    compiler?: LatexCompiler
    persona?: string
    // Guided-intake direction (input-driven optimization)
    industry?: string
    seniority?: string
    tone?: string
    emphasize?: string[]
    downplay?: string[]
  }): Promise<JobSubmitResponse> {
    return this.submitJob({
      job_type: 'combined',
      latex_content: body.latex_content,
      job_description: body.job_description,
      optimization_level: body.optimization_level ?? 'balanced',
      device_fingerprint: body.device_fingerprint,
      user_plan: body.user_plan,
      target_sections: body.target_sections,
      custom_instructions: body.custom_instructions,
      model: body.model,
      metadata: body.resume_id ? { resume_id: body.resume_id } : undefined,
      compiler: body.compiler,
      persona: body.persona,
      industry: body.industry,
      seniority: body.seniority,
      tone: body.tone,
      emphasize: body.emphasize,
      downplay: body.downplay,
    })
  }

  async getPersonas(): Promise<Array<{ key: string; label: string; description: string }>> {
    return this.request('/ai/personas')
  }

  // ---------------------------------------------------------------- //
  //  Per-change review (input-driven optimization, F2-P0)             //
  // ---------------------------------------------------------------- //

  /**
   * Segment the original→optimized diff into discrete, individually-applicable
   * change hunks (server-side, deterministic). The frontend renders these for
   * accept/reject/edit, then calls {@link applyChanges} with the accepted ids.
   */
  async segmentChanges(body: {
    original_latex: string
    optimized_latex: string
    change_reasons?: Array<{ section?: string; change_type?: string; reason?: string }>
  }): Promise<SegmentChangesResponse> {
    return this.request<SegmentChangesResponse>('/optimize/segment-changes', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  /** Reconstruct the final LaTeX from the original + the accepted hunk ids. */
  async applyChanges(body: {
    original_latex: string
    hunks: ChangeHunk[]
    accepted_ids: string[]
  }): Promise<{ latex: string }> {
    return this.request<{ latex: string }>('/optimize/apply-changes', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // ---------------------------------------------------------------- //
  //  Optimization history                                             //
  // ---------------------------------------------------------------- //

  async getOptimizationHistory(resumeId: string): Promise<OptimizationHistoryEntry[]> {
    return this.request<OptimizationHistoryEntry[]>(
      `/resumes/${encodeURIComponent(resumeId)}/optimization-history`
    )
  }

  async getScoreHistory(resumeId: string): Promise<ScoreHistoryPoint[]> {
    return this.request<ScoreHistoryPoint[]>(
      `/resumes/${encodeURIComponent(resumeId)}/score-history`
    )
  }

  async restoreOptimization(
    resumeId: string,
    optId: string,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<{ success: boolean; latex_content: string }> {
    return this.request(
      `/resumes/${encodeURIComponent(resumeId)}/restore-optimization/${encodeURIComponent(optId)}`,
      { method: 'POST' },
      accountContext,
    )
  }

  async recordOptimization(
    resumeId: string,
    data: RecordOptimizationRequest
  ): Promise<{ success: boolean; id: string }> {
    return this.request(`/resumes/${encodeURIComponent(resumeId)}/record-optimization`, {
      method: 'POST',
      body: JSON.stringify(data),
    })
  }

  async scoreResume(body: {
    latex_content: string
    job_description?: string
    industry?: string
  }): Promise<JobSubmitResponse> {
    return this.submitJob({
      job_type: 'ats_scoring',
      latex_content: body.latex_content,
      job_description: body.job_description,
      industry: body.industry,
    })
  }

  // ---------------------------------------------------------------- //
  //  System health (for job queue display)                           //
  // ---------------------------------------------------------------- //

  async getSystemHealth(): Promise<{
    status: string
    redis?: Record<string, boolean>
    timestamp?: number
    error?: string
  }> {
    return this.request('/jobs/health')
  }

  // ---------------------------------------------------------------- //
  //  Subscription / billing (used by billing/page.tsx)              //
  // ---------------------------------------------------------------- //

  /** Returns the current user's plan ID (e.g. "free", "pro", "byok"). */
  async getCurrentPlan(): Promise<string> {
    try {
      const data = await this.request<CurrentSubscriptionResponse>('/subscription/current')
      return data.planId ?? 'free'
    } catch {
      return 'free'
    }
  }

  async getCurrentSubscription(accountContext?: AccountPreferenceRequestContext): Promise<{
    success: boolean
    data?: CurrentSubscriptionResponse
    error?: string
  }> {
    try {
      const data = await this.request<CurrentSubscriptionResponse>('/subscription/current', {}, accountContext)
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  private async requireDodoBillingBackend(accountContext?: AccountPreferenceRequestContext): Promise<void> {
    // The frontend can deploy before the API rollout. Never dispatch a billing
    // mutation to an older backend merely because its billing is available.
    const capabilities = await this.request<{ billing?: { provider?: string } }>(
      '/subscription/plans', { cache: 'no-store' }, accountContext,
    )
    if (capabilities.billing?.provider !== 'dodo') {
      throw new Error('Dodo billing is not available on this server yet. Please try again after the update.')
    }
  }

  async reconcileSubscription(accountContext?: AccountPreferenceRequestContext): Promise<{
    success: boolean
    data?: SubscriptionReconciliationResponse
    error?: string
  }> {
    try {
      await this.requireDodoBillingBackend(accountContext)
      const data = await this.request<SubscriptionReconciliationResponse>(
        '/billing/dodo/subscription/reconcile',
        { method: 'POST' },
        accountContext,
      )
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async getAdminPlanCatalog(): Promise<AdminPlanCatalogResponse> {
    return this.request<AdminPlanCatalogResponse>('/admin/plan-catalog')
  }

  async updateAdminPlanQuota(sku: string, dimension: string, update: CatalogQuotaUpdate): Promise<AdminPlanCatalogResponse> {
    return this.request<AdminPlanCatalogResponse>(`/admin/plan-catalog/${encodeURIComponent(sku)}/quotas/${encodeURIComponent(dimension)}`, {
      method: 'PATCH',
      body: JSON.stringify(update),
    })
  }

  async updateAdminPlanCatalog(sku: string, update: CatalogPlanUpdate): Promise<AdminPlanCatalogResponse> {
    return this.request<AdminPlanCatalogResponse>(`/admin/plan-catalog/${encodeURIComponent(sku)}`, {
      method: 'PATCH',
      body: JSON.stringify(update),
    })
  }

  async getSubscriptionPlans(): Promise<{
    success: boolean
    data?: { plans: Record<string, unknown>; billing: BillingAvailability }
    error?: string
  }> {
    try {
      const data = await this.request<{
        plans: Record<string, unknown>
        billing: {
          provider?: string
          feature_enabled: boolean
          mode: 'enabled' | 'disabled' | 'unconfigured'
          available: boolean
          reason?: string | null
          message: string
        }
      }>('/subscription/plans', { cache: 'no-store' })
      const dodoCompatible = data.billing.provider === 'dodo'
      return {
        success: true,
        data: {
          plans: data.plans,
          billing: {
            provider: dodoCompatible ? 'dodo' : null,
            featureEnabled: data.billing.feature_enabled,
            mode: data.billing.mode,
            available: dodoCompatible && data.billing.available,
            reason: dodoCompatible ? data.billing.reason ?? null : 'billing_backend_update_required',
            message: dodoCompatible ? data.billing.message : 'Dodo billing is not available on this server yet. Please try again after the update.',
          },
        },
      }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async createSubscription(
    planId: string,
    email: string,
    name: string,
    options?: {
      billingPeriod?: 'monthly' | 'annual' | 'weekly' | 'lifetime'
      couponCode?: string
      studentEmail?: string
    },
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<{
    success: boolean
    data?: SubscriptionCreateResponse
    error?: string
  }> {
    try {
      await this.requireDodoBillingBackend(accountContext)
      const data = await this.request<SubscriptionCreateResponse>(
        '/billing/dodo/subscription/create',
        {
          method: 'POST',
          body: JSON.stringify({
            planId,
            customerEmail: email,
            customerName: name,
            billingPeriod: options?.billingPeriod ?? 'monthly',
            couponCode: options?.couponCode ?? null,
            studentEmail: options?.studentEmail ?? null,
          }),
        },
        accountContext,
      )
      captureAnalyticsEvent('checkout_started', {
        plan_key: planId,
        billing_period: options?.billingPeriod ?? 'monthly',
        has_coupon: Boolean(options?.couponCode),
        surface: 'billing',
      })
      return { success: true, data }
    } catch (e) {
      captureAnalyticsEvent('checkout_failed', {
        plan_key: planId,
        billing_period: options?.billingPeriod ?? 'monthly',
        surface: 'billing',
      })
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async cancelSubscription(accountContext?: AccountPreferenceRequestContext): Promise<{
    success: boolean
    message?: string
    error?: string
  }> {
    try {
      await this.requireDodoBillingBackend(accountContext)
      const data = await this.request<{ success: boolean; message?: string; error?: string }>(
        '/billing/dodo/subscription/cancel',
        { method: 'POST' },
        accountContext,
      )
      if (data.success) {
        captureAnalyticsEvent('subscription_cancel_requested', { surface: 'billing' })
      }
      return data
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async validateCoupon(
    code: string,
    planId: string,
    billingPeriod: 'monthly' | 'annual' = 'monthly',
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<{
    success: boolean
    data?: CouponValidationResponse
    error?: string
  }> {
    try {
      const data = await this.request<CouponValidationResponse>('/billing/validate-coupon', {
        method: 'POST',
        body: JSON.stringify({ code, planId, billingPeriod }),
      }, accountContext)
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async verifyStudentSubscription(token: string, accountContext?: AccountPreferenceRequestContext): Promise<{
    success: boolean
    data?: { success: boolean; message: string; shortUrl?: string }
    error?: string
  }> {
    try {
      await this.requireDodoBillingBackend(accountContext)
      const data = await this.request<{
        success: boolean
        message: string
        short_url?: string
      }>(`/billing/dodo/subscription/student/verify/${encodeURIComponent(token)}`, {}, accountContext)
      return { success: true, data: { ...data, shortUrl: data.short_url } }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async getDeveloperKeys(): Promise<{ success: boolean; data?: DeveloperKey[]; error?: string }> {
    try {
      const data = await this.request<DeveloperKey[]>('/developer/keys')
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async getDeveloperUsage(): Promise<{ success: boolean; data?: DeveloperUsageResponse; error?: string }> {
    try {
      const data = await this.request<DeveloperUsageResponse>('/developer/usage')
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async createDeveloperKey(
    name: string,
    scopes?: string[],
  ): Promise<{ success: boolean; data?: DeveloperKeyCreateResponse; error?: string }> {
    try {
      const data = await this.request<DeveloperKeyCreateResponse>('/developer/keys', {
        method: 'POST',
        body: JSON.stringify({ name, scopes }),
      })
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async renameDeveloperKey(
    keyId: string,
    name: string,
  ): Promise<{ success: boolean; data?: DeveloperKey; error?: string }> {
    try {
      const data = await this.request<DeveloperKey>(`/developer/keys/${encodeURIComponent(keyId)}`, {
        method: 'PATCH',
        body: JSON.stringify({ name }),
      })
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async revokeDeveloperKey(keyId: string): Promise<{ success: boolean; error?: string }> {
    try {
      await this.request(`/developer/keys/${encodeURIComponent(keyId)}`, { method: 'DELETE' })
      return { success: true }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async getTeamSeats(): Promise<{ success: boolean; data?: TeamSeat[]; error?: string }> {
    try {
      const data = await this.request<TeamSeat[]>('/team/seats')
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async inviteTeamSeat(email: string): Promise<{ success: boolean; data?: TeamInviteResponse; error?: string }> {
    try {
      const data = await this.request<TeamInviteResponse>('/team/invite', {
        method: 'POST',
        body: JSON.stringify({ email }),
      })
      return { success: true, data }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async removeTeamSeat(seatId: string): Promise<{ success: boolean; error?: string }> {
    try {
      await this.request(`/team/seats/${encodeURIComponent(seatId)}`, { method: 'DELETE' })
      return { success: true }
    } catch (e) {
      return { success: false, error: e instanceof Error ? e.message : String(e) }
    }
  }

  async previewTeamSeat(token: string): Promise<{
    success: boolean
    data?: { success: boolean; message: string }
    error?: string
    status?: number
  }> {
    try {
      const data = await this.request<{ success: boolean; message: string }>(
        `/team/join/${encodeURIComponent(token)}`,
      )
      return { success: true, data }
    } catch (e) {
      return {
        success: false,
        error: e instanceof Error ? e.message : String(e),
        status: httpErrorStatus(e),
      }
    }
  }

  async joinTeamSeat(token: string): Promise<{
    success: boolean
    data?: { success: boolean; message: string }
    error?: string
    status?: number
  }> {
    try {
      const data = await this.request<{ success: boolean; message: string }>(
        `/team/join/${encodeURIComponent(token)}`,
        { method: 'POST' },
      )
      return { success: true, data }
    } catch (e) {
      return {
        success: false,
        error: e instanceof Error ? e.message : String(e),
        status: httpErrorStatus(e),
      }
    }
  }

  // ---------------------------------------------------------------- //
  //  ATS analysis endpoints                                          //
  // ---------------------------------------------------------------- //

  async analyzeJobDescription(body: {
    job_description: string
    user_plan?: string
    async_processing?: boolean
  }): Promise<{
    success: boolean
    job_id?: string
    keywords?: string[]
    requirements?: string[]
    preferred_qualifications?: string[]
    detected_industry?: string
    analysis_metrics?: Record<string, unknown>
    optimization_tips?: string[]
    processing_time?: number
    message: string
  }> {
    return this.request('/ats/analyze-job-description', {
      method: 'POST',
      body: JSON.stringify({ async_processing: true, ...body }),
    })
  }

  async getAtsRecommendations(body: {
    ats_score: number
    category_scores: Record<string, number>
    industry?: string
  }): Promise<{
    success: boolean
    priority_improvements: Array<{
      category: string
      current_score: number
      priority: string
      potential_improvement: number
      recommended_actions: string[]
    }>
    quick_wins: string[]
    long_term_improvements: string[]
    industry_specific_tips: string[]
    estimated_score_improvement: number
    message: string
  }> {
    return this.request('/ats/recommendations', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getIndustryKeywords(industry: string): Promise<{
    success: boolean
    industry: string
    keywords: string[]
    count: number
    message: string
  }> {
    return this.request(`/ats/industry-keywords/${encodeURIComponent(industry)}`)
  }

  async getSupportedIndustries(): Promise<{
    success: boolean
    industries: string[]
    count: number
    message: string
  }> {
    return this.request('/ats/supported-industries')
  }

  async getIndustryProfiles(): Promise<{
    success: boolean
    profiles: Array<{ key: string; label: string }>
  }> {
    return this.request('/ats/industry-profiles')
  }

  async getATSLocaleProfiles(): Promise<{
    success: boolean
    threshold: number
    profiles: Array<{ key: string; label: string; calibration: string }>
  }> {
    return this.request('/ats/locale-profiles')
  }

  /**
   * Synchronous ATS score — used for an immediate re-score when the user
   * overrides the industry calibration (see ATSScoreCard). Hits the same
   * `ats_scoring_service` computation as the async job path, just without
   * the Celery round-trip, so the score/recommendations shown stay in sync
   * with the chosen industry profile.
   */
  async scoreATS(body: {
    latex_content: string
    job_description?: string
    industry_override?: string
    locale?: 'global' | 'india' | 'united_states' | 'united_kingdom'
  }): Promise<{
    success: boolean
    ats_score?: number
    category_scores?: Record<string, number>
    recommendations?: string[]
    warnings?: string[]
    strengths?: string[]
    industry_key?: string
    industry_label?: string
    locale_key?: string
    locale_label?: string
    score_threshold?: number
    calibration_statement?: string
    message: string
  }> {
    return this.request('/ats/score', {
      method: 'POST',
      body: JSON.stringify({ ...body, async_processing: false }),
    })
  }

  async deepAnalyzeResume(body: {
    latex_content: string
    job_description?: string
    device_fingerprint?: string
    industry_override?: string
  }): Promise<{
    success: boolean
    job_id?: string
    uses_remaining?: number | null
    message: string
  }> {
    return this.request('/ats/deep-analyze', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async semanticMatch(body: {
    job_description: string
    resume_ids?: string[]
  }): Promise<{
    success: boolean
    results: SemanticMatchResult[]
    message: string
  }> {
    return this.request('/ats/semantic-match', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async quickScoreATS(
    latexContent: string,
    jobDescription?: string,
    signal?: AbortSignal,
  ): Promise<QuickScoreResponse> {
    return this.request<QuickScoreResponse>('/ats/quick-score', {
      method: 'POST',
      signal,
      body: JSON.stringify({
        latex_content: latexContent,
        job_description: jobDescription ?? null,
      }),
    })
  }

  async getAtsSimulatorProfiles(): Promise<{
    profiles: Array<{ key: string; label: string; tier: string }>
  }> {
    return this.request('/ats/simulate/profiles')
  }

  async simulateAts(body: {
    latex_content: string
    ats_name: string
  }): Promise<{
    ats_label: string
    plain_text_view: string
    issues: Array<{
      type: string
      severity: string
      description: string
      line_range: string
    }>
    score: number
    recommendations: string[]
    cached: boolean
  }> {
    return this.request('/ats/simulate', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async keywordDensity(body: {
    resume_latex: string
    job_description: string
  }): Promise<{
    keywords: Array<{
      keyword: string
      status: 'present' | 'partial' | 'missing'
      count: number
      required: boolean
      suggested_location: string | null
    }>
    coverage_score: number
  }> {
    return this.request('/ats/keyword-density', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // ---------------------------------------------------------------- //
  //  Publications (Feature 58)                                       //
  // ---------------------------------------------------------------- //

  async generatePublications(body: GeneratePublicationsRequest): Promise<GeneratePublicationsResponse> {
    return this.request('/ai/generate-publications', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // ---------------------------------------------------------------- //
  //  Multi-format file I/O                                           //
  // ---------------------------------------------------------------- //

  // Upload a file for conversion to LaTeX
  async uploadForConversion(
    file: File,
    sourceHint?: string,
    sourcePlatform?: string,
  ): Promise<UploadForConversionResponse> {
    const formData = new FormData()
    formData.append('file', file)
    if (sourceHint) formData.append('source_hint', sourceHint)
    const url = new URL(`${this.baseUrl}/formats/upload`)
    if (sourcePlatform) url.searchParams.set('source_platform', sourcePlatform)
    const response = await this.authedFetch(url.toString(), {
      method: 'POST',
      body: formData,
    })
    if (!response.ok) {
      const bodyText = await response.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, response.statusText, `Upload failed (${response.status})`))
    }
    return response.json()
  }

  // Parse a file and return basic preview data (no LLM conversion)
  async parseForPreview(file: File): Promise<ParsePreviewResponse> {
    const formData = new FormData()
    formData.append('file', file)
    const response = await this.authedFetch(`${this.baseUrl}/formats/parse`, {
      method: 'POST',
      body: formData,
    })
    if (!response.ok) {
      const bodyText = await response.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, response.statusText, `Parse failed (${response.status})`))
    }
    return response.json()
  }

  // Export a saved resume in a specific format (returns Blob for download)
  async exportResume(resumeId: string, format: string, guidedBuilder = false): Promise<Blob> {
    const prefix = guidedBuilder ? '/export/builder/v1' : '/export'
    const response = await this.authedFetch(`${this.baseUrl}${prefix}/${encodeURIComponent(resumeId)}/${encodeURIComponent(format)}`)
    if (!response.ok) {
      captureAnalyticsEvent('export_failed', { format, guided_builder: guidedBuilder, surface: 'export' })
      const bodyText = await response.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, response.statusText, `Export failed (${response.status})`))
    }
    captureAnalyticsEvent('export_completed', { format, guided_builder: guidedBuilder, surface: 'export' })
    return response.blob()
  }

  async emailResumePdf(resumeId: string): Promise<EmailDocumentResponse> {
    return this.request<EmailDocumentResponse>(
      `/export/${encodeURIComponent(resumeId)}/email`,
      { method: 'POST', body: JSON.stringify({}) },
    )
  }

  async getEmailResumePdfStatus(resumeId: string): Promise<DocumentEmailDeliveryStatus> {
    return this.request<DocumentEmailDeliveryStatus>(
      `/export/${encodeURIComponent(resumeId)}/email/status`,
    )
  }

  async retryEmailResumePdf(resumeId: string): Promise<EmailDocumentResponse> {
    return this.request<EmailDocumentResponse>(
      `/export/${encodeURIComponent(resumeId)}/email/retry`,
      { method: 'POST', body: JSON.stringify({}) },
    )
  }

  // ---------------------------------------------------------------- //
  //  Checkpoints / version history                                    //
  // ---------------------------------------------------------------- //

  async createCheckpoint(
    resumeId: string,
    label: string
  ): Promise<{ id: string; created_at: string; label: string }> {
    return this.request(`/resumes/${encodeURIComponent(resumeId)}/checkpoints`, {
      method: 'POST',
      body: JSON.stringify({ label }),
    })
  }

  async listCheckpoints(
    resumeId: string,
    limit: number = 50,
    offset: number = 0
  ): Promise<CheckpointEntry[]> {
    return this.request<CheckpointEntry[]>(
      `/resumes/${encodeURIComponent(resumeId)}/checkpoints?limit=${limit}&offset=${offset}`
    )
  }

  async getCheckpointContent(
    resumeId: string,
    checkpointId: string,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<CheckpointContentResponse> {
    return this.request<CheckpointContentResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/checkpoints/${encodeURIComponent(checkpointId)}/content`,
      {},
      accountContext,
    )
  }

  async deleteCheckpoint(resumeId: string, checkpointId: string): Promise<void> {
    const res = await this.authedFetch(
      `${API_BASE}/resumes/${encodeURIComponent(resumeId)}/checkpoints/${encodeURIComponent(checkpointId)}`,
      { method: 'DELETE' }
    )
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, res.statusText, `Delete failed (${res.status})`))
    }
  }

  // ---------------------------------------------------------------- //
  //  Resume variants / fork                                           //
  // ---------------------------------------------------------------- //

  async forkResume(resumeId: string, title?: string): Promise<ResumeResponse> {
    return this.request<ResumeResponse>(`/resumes/${encodeURIComponent(resumeId)}/fork`, {
      method: 'POST',
      body: JSON.stringify({ title: title || null }),
    })
  }

  async getVariantVisibility(resumeId: string): Promise<VariantVisibilityResponse> {
    return this.request<VariantVisibilityResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/variant-visibility`,
    )
  }

  async updateVariantVisibility(
    resumeId: string,
    body: { title?: string; visibility: VariantVisibility },
  ): Promise<VariantVisibilityResponse> {
    return this.request<VariantVisibilityResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/variant-visibility`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async getResumeVariants(resumeId: string): Promise<ResumeResponse[]> {
    return this.request<ResumeResponse[]>(`/resumes/${encodeURIComponent(resumeId)}/variants`)
  }

  async getResumeDiffWithParent(resumeId: string): Promise<DiffWithParentResponse> {
    return this.request<DiffWithParentResponse>(`/resumes/${encodeURIComponent(resumeId)}/diff-with-parent`)
  }

  async getAcademicCVReport(resumeId: string): Promise<AcademicCVReport> {
    return this.request<AcademicCVReport>(`/resumes/${encodeURIComponent(resumeId)}/academic-cv-report`)
  }

  async convertAcademicCV(
    resumeId: string,
    body: AcademicCVConvertRequest,
  ): Promise<AcademicCVConvertResponse> {
    return this.request<AcademicCVConvertResponse>(`/resumes/${encodeURIComponent(resumeId)}/academic-cv-convert`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // Export raw LaTeX content in a specific format (for /try page, no auth needed)
  async exportContent(latexContent: string, format: string): Promise<Blob> {
    const response = await this.authedFetch(`${this.baseUrl}/export/content/${format}`, {
      method: 'POST',
      body: JSON.stringify({ latex_content: latexContent }),
    })
    if (!response.ok) {
      const bodyText = await response.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, response.statusText, `Export failed (${response.status})`))
    }
    return response.blob()
  }

  // ---------------------------------------------------------------- //
  //  Templates                                                       //
  // ---------------------------------------------------------------- //

  async getTemplates(category?: string, search?: string): Promise<TemplateResponse[]> {
    const params = new URLSearchParams()
    if (category && category !== 'all') params.set('category', category)
    if (search) params.set('search', search)
    const qs = params.toString()
    return this.request<TemplateResponse[]>(`/templates/${qs ? `?${qs}` : ''}`)
  }

  async getTemplateCategories(): Promise<TemplateCategoryCount[]> {
    return this.request<TemplateCategoryCount[]>('/templates/categories')
  }

  async getTemplate(id: string): Promise<TemplateDetailResponse> {
    return this.request<TemplateDetailResponse>(`/templates/${encodeURIComponent(id)}`)
  }

  async useTemplate(id: string, title?: string, locale?: string, accountContext?: AccountPreferenceRequestContext): Promise<{ resume_id: string; title: string }> {
    return this.request<{ resume_id: string; title: string }>(
      `/templates/${encodeURIComponent(id)}/use`,
      { method: 'POST', body: JSON.stringify({ title: title || null, locale: locale || null }) },
      accountContext,
    )
  }

  // ---------------------------------------------------------------- //
  //  Cover letters                                                    //
  // ---------------------------------------------------------------- //

  async listCoverLetters(
    page: number = 1,
    limit: number = 20,
    search: string = ''
  ): Promise<PaginatedCoverLettersResponse> {
    const params = new URLSearchParams({ page: String(page), limit: String(limit) })
    if (search) params.set('search', search)
    return this.request<PaginatedCoverLettersResponse>(
      `/cover-letters/?${params.toString()}`
    )
  }

  async getCoverLetterStats(): Promise<CoverLetterStatsResponse> {
    return this.request<CoverLetterStatsResponse>('/cover-letters/stats')
  }

  async generateCoverLetter(
    params: GenerateCoverLetterRequest
  ): Promise<GenerateCoverLetterResponse> {
    const result = await this.request<GenerateCoverLetterResponse>('/cover-letters/generate', {
      method: 'POST',
      body: JSON.stringify(params),
    })
    captureAnalyticsEvent('cover_letter_generated', { surface: 'cover_letter' })
    return result
  }

  async getCoverLetter(id: string): Promise<CoverLetterResponse> {
    return this.request<CoverLetterResponse>(
      `/cover-letters/${encodeURIComponent(id)}`
    )
  }

  async updateCoverLetter(
    id: string,
    latexContent: string
  ): Promise<CoverLetterResponse> {
    return this.request<CoverLetterResponse>(
      `/cover-letters/${encodeURIComponent(id)}`,
      { method: 'PUT', body: JSON.stringify({ latex_content: latexContent }) }
    )
  }

  async deleteCoverLetter(id: string): Promise<void> {
    await this.authedFetch(`${API_BASE}/cover-letters/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    })
  }

  async getResumeCoverLetters(resumeId: string): Promise<CoverLetterResponse[]> {
    return this.request<CoverLetterResponse[]>(
      `/cover-letters/resume/${encodeURIComponent(resumeId)}`
    )
  }

  // ── Analytics tracking ────────────────────────────────────────────

  async trackEvent(eventType: string, metadata?: Record<string, unknown>): Promise<void> {
    // The generic event name is no longer mirrored as the dead `product_event`
    // (#2308). The server enforces the client vocabulary; a caller can only
    // send an allowlisted action.
    try {
      await this.request<{ message: string }>('/analytics/track', {
        method: 'POST',
        body: JSON.stringify({ event_type: eventType, metadata }),
      })
    } catch {
      // Non-critical - don't disrupt user flow
    }
  }

  /**
   * Privacy-safe template catalog event. Only the allowlisted event name, the
   * public template id and a browser-generated retry id reach the server; the
   * plan is resolved server-side from the account.
   */
  async trackTemplateEvent(
    templateId: string,
    event: 'view' | 'select',
    eventId?: string,
  ): Promise<void> {
    let retryId = eventId
    if (!retryId) {
      try {
        retryId = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
          ? crypto.randomUUID()
          : `${Date.now()}-${Math.random().toString(16).slice(2)}`
      } catch {
        retryId = `${Date.now()}-${Math.random().toString(16).slice(2)}`
      }
    }
    captureAnalyticsEvent('template_event', {
      template_id: templateId,
      template_event: event,
      surface: 'templates',
    })
    try {
      await this.request<{ recorded: string; duplicate: boolean }>(
        `/templates/${encodeURIComponent(templateId)}/events`,
        {
          method: 'POST',
          body: JSON.stringify({ event, event_id: retryId }),
        },
      )
    } catch {
      // Analytics must never block browsing or document creation.
    }
  }

  /**
   * Anonymous signup-attempt counter. Only the allowlisted provider label is
   * sent; the backend never uses it to attribute an account. Account provider,
   * completion and verification always come from server-owned auth state.
   */
  async trackSignupStarted(provider?: SignupAuthProvider): Promise<void> {
    try {
      await this.request<{ recorded: string; provider: string }>('/analytics/signup/started', {
        method: 'POST',
        body: JSON.stringify(provider ? { provider } : {}),
      })
    } catch {
      // Analytics must never block sign-up.
    }
  }

  async trackOAuthFailure(
    provider: SignupAuthProvider,
    failureCode: SignupOAuthFailureCode = 'callback_failed',
  ): Promise<void> {
    try {
      await this.request<{ recorded: string; provider: string }>('/analytics/signup/oauth-failure', {
        method: 'POST',
        body: JSON.stringify({ provider, failure_code: failureCode }),
      })
    } catch {
      // Non-critical.
    }
  }

  /**
   * Idempotent server-side milestone sync. Returns null when analytics is
   * unavailable so callers can ignore failures without branching.
   */
  async recordSignupMilestones(): Promise<SignupMilestonesResponse | null> {
    // Playwright servers expose a build-time test flag. Synthetic suites assert
    // exact request ledgers, so keep this non-essential telemetry local to the
    // fixture instead of letting it reach the network. Production never sets
    // NEXT_PUBLIC_PLAYWRIGHT_TEST and always records the server-derived
    // milestones.
    if (typeof process !== 'undefined' && process.env.NEXT_PUBLIC_PLAYWRIGHT_TEST === '1') return null
    try {
      return await this.request<SignupMilestonesResponse>('/analytics/signup/milestones', {
        method: 'POST',
      })
    } catch {
      return null
    }
  }

  async trackCompilation(compilationId: string, compilationStatus: string, compilationTime?: number): Promise<void> {
    captureAnalyticsEvent('compilation_tracked', {
      status: compilationStatus,
      duration_ms: compilationTime,
      surface: 'compilation',
    })
    try {
      const params = new URLSearchParams({ compilation_id: compilationId, status: compilationStatus })
      if (compilationTime != null) params.set('compilation_time', String(compilationTime))
      await this.request<{ message: string }>(`/analytics/track/compilation?${params.toString()}`, {
        method: 'POST',
      })
    } catch {
      // Non-critical
    }
  }

  async trackOptimization(optimizationId: string, provider: string, model: string, tokensUsed?: number): Promise<void> {
    captureAnalyticsEvent('optimization_tracked', {
      provider,
      model,
      tokens_used: tokensUsed,
      surface: 'optimization',
    })
    try {
      const params = new URLSearchParams({ optimization_id: optimizationId, provider, model })
      if (tokensUsed != null) params.set('tokens_used', String(tokensUsed))
      await this.request<{ message: string }>(`/analytics/track/optimization?${params.toString()}`, {
        method: 'POST',
      })
    } catch {
      // Non-critical
    }
  }

  async trackFeatureUsage(feature: string): Promise<void> {
    // Only attach locale analytics and the device fingerprint when the visitor
    // granted analytics consent; denied/withdrawn visitors send only the base
    // product feature label.
    const consentGranted = readAnalyticsConsent() === 'granted'
    const uiLocale = currentUiLocale()
    captureAnalyticsEvent('feature_used', {
      feature,
      surface: 'product',
      ...(consentGranted ? { ui_locale: uiLocale } : {}),
    })
    try {
      const params = new URLSearchParams({ feature })
      if (consentGranted) {
        params.set('ui_locale', uiLocale)
        try {
          const fingerprint = getDeviceFingerprint()
          if (fingerprint) params.set('device_fingerprint', fingerprint)
        } catch {
          // Hardened browser contexts can block storage; omit the fingerprint.
        }
      }
      await this.request<{ message: string }>(`/analytics/track/feature-usage?${params.toString()}`, {
        method: 'POST',
      })
    } catch {
      // Non-critical
    }
  }

  // ---------------------------------------------------------------- //
  //  AI error explainer                                               //
  // ---------------------------------------------------------------- //

  async explainLatexError(body: ExplainErrorRequest): Promise<ExplainErrorResponse> {
    return this.request<ExplainErrorResponse>('/ai/explain-error', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async checkSpelling(latexContent: string, language = 'en-US'): Promise<SpellCheckResponse> {
    return this.request<SpellCheckResponse>('/ai/spell-check', {
      method: 'POST',
      body: JSON.stringify({ latex_content: latexContent, language }),
    })
  }

  async generateBullets(body: GenerateBulletsRequest): Promise<GenerateBulletsResponse> {
    return this.request<GenerateBulletsResponse>('/ai/generate-bullets', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async generatePhraseLibrary(body: PhraseLibraryRequest): Promise<PhraseLibraryResponse> {
    return this.request<PhraseLibraryResponse>('/ai/phrase-library', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async generateSummary(body: GenerateSummaryRequest): Promise<GenerateSummaryResponse> {
    return this.request<GenerateSummaryResponse>('/ai/generate-summary', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async proofreadResume(latexContent: string): Promise<ProofreadResponse> {
    return this.request<ProofreadResponse>('/ai/proofread', {
      method: 'POST',
      body: JSON.stringify({ latex_content: latexContent }),
    })
  }

  async confidenceScore(latexContent: string): Promise<ConfidenceScoreResponse> {
    return this.request<ConfidenceScoreResponse>('/ai/confidence-score', {
      method: 'POST',
      body: JSON.stringify({ latex_content: latexContent }),
    })
  }

  async rewriteText(body: RewriteRequest): Promise<RewriteResponse> {
    return this.request<RewriteResponse>('/ai/rewrite', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async askDocumentAssistant(
    body: DocumentAssistantRequest,
  ): Promise<DocumentAssistantResponse> {
    return this.request<DocumentAssistantResponse>('/ai/document-assistant', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async suggestSynonyms(text: string, context?: string, count = 5): Promise<SynonymsResponse> {
    return this.request<SynonymsResponse>('/ai/synonyms', {
      method: 'POST',
      body: JSON.stringify({ text, context, count }),
    })
  }

  async generateLatex(body: GenerateLatexRequest): Promise<GenerateLatexResponse> {
    return this.request<GenerateLatexResponse>('/ai/generate-latex', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async generateLatexTable(body: GenerateLatexTableRequest): Promise<GenerateLatexTableResponse> {
    return this.request<GenerateLatexTableResponse>('/ai/generate-table', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async generateLatexTableFromImage(file: File, firstRowHeader = true): Promise<GenerateLatexTableResponse> {
    const form = new FormData()
    form.append('file', file)
    form.append('first_row_header', String(firstRowHeader))
    return this.request<GenerateLatexTableResponse>('/ai/generate-table-image', {
      method: 'POST',
      body: form,
    })
  }

  async generateLatexMath(body: GenerateLatexMathRequest): Promise<GenerateLatexMathResponse> {
    return this.request<GenerateLatexMathResponse>('/ai/generate-math', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async generateLatexMathFromImage(
    file: File,
    displayMode: MathDisplayMode = 'display',
  ): Promise<GenerateLatexMathResponse> {
    const form = new FormData()
    form.append('file', file)
    form.append('display_mode', displayMode)
    return this.request<GenerateLatexMathResponse>('/ai/generate-math-image', {
      method: 'POST',
      body: form,
    })
  }

  async generateBulletVariants(body: GenerateBulletVariantsRequest): Promise<BulletVariantSet> {
    return this.request<BulletVariantSet>('/ai/bullet-variants', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getBulletVariants(resumeId: string): Promise<BulletVariantSet[]> {
    return this.request<BulletVariantSet[]>(
      `/ai/bullet-variants?resume_id=${encodeURIComponent(resumeId)}`
    )
  }

  async deleteBulletVariantSet(variantSetId: string): Promise<void> {
    await this.request<void>(`/ai/bullet-variants/${encodeURIComponent(variantSetId)}`, {
      method: 'DELETE',
    })
  }

  async createResumeElementVersion(
    resumeId: string,
    body: CreateResumeElementVersionRequest,
  ): Promise<ResumeElementVersion> {
    return this.request<ResumeElementVersion>(`/resumes/${encodeURIComponent(resumeId)}/element-versions`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getResumeElementVersions(
    resumeId: string,
    elementKey: string,
    options: { limit?: number; cursor?: string } = {},
  ): Promise<ResumeElementVersionPage> {
    const params = new URLSearchParams({ element_key: elementKey })
    if (options.limit !== undefined) params.set('limit', String(options.limit))
    if (options.cursor) params.set('cursor', options.cursor)
    return this.request<ResumeElementVersionPage>(
      `/resumes/${encodeURIComponent(resumeId)}/element-versions?${params.toString()}`,
    )
  }

  async restoreResumeElementVersion(
    resumeId: string,
    versionId: string,
    expectedHeadVersionId: string,
    idempotencyKey?: string,
  ): Promise<ResumeElementVersion> {
    return this.request<ResumeElementVersion>(
      `/resumes/${encodeURIComponent(resumeId)}/element-versions/${encodeURIComponent(versionId)}/restore`,
      {
        method: 'POST',
        body: JSON.stringify({ expected_head_version_id: expectedHeadVersionId, idempotency_key: idempotencyKey }),
      },
    )
  }

  async forkResumeElementVersion(
    resumeId: string,
    versionId: string,
    expectedHeadVersionId: string,
    idempotencyKey?: string,
  ): Promise<ResumeElementVersion> {
    return this.request<ResumeElementVersion>(
      `/resumes/${encodeURIComponent(resumeId)}/element-versions/${encodeURIComponent(versionId)}/fork`,
      {
        method: 'POST',
        body: JSON.stringify({ expected_head_version_id: expectedHeadVersionId, idempotency_key: idempotencyKey }),
      },
    )
  }

  async quickTailorResume(resumeId: string, body: QuickTailorRequest): Promise<QuickTailorResponse> {
    return this.request<QuickTailorResponse>(`/resumes/${resumeId}/quick-tailor`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // ---------------------------------------------------------------- //
  //  References (BibTeX import)                                      //
  // ---------------------------------------------------------------- //

  async fetchReferences(identifiers: string[]): Promise<FetchReferencesResponse> {
    return this.request<FetchReferencesResponse>('/references/fetch', {
      method: 'POST',
      body: JSON.stringify({ identifiers }),
    })
  }

  async fetchOrcidPublications(orcidId: string, maxResults = 20): Promise<FetchReferencesResponse> {
    return this.request<FetchReferencesResponse>('/references/fetch-orcid', {
      method: 'POST',
      body: JSON.stringify({ orcid_id: orcidId, max_results: maxResults }),
    })
  }

  async verifyCitations(bibtex: string): Promise<VerifyCitationsResponse> {
    return this.request<VerifyCitationsResponse>('/references/verify', {
      method: 'POST',
      body: JSON.stringify({ bibtex }),
    })
  }

  async searchResumes(query: string, limit = 20): Promise<SearchResponse> {
    const params = new URLSearchParams({ q: query, limit: String(limit) })
    return this.request<SearchResponse>(`/resumes/search?${params.toString()}`)
  }

  // ---------------------------------------------------------------- //
  //  Share links                                                       //
  // ---------------------------------------------------------------- //

  async createShareLink(
    resumeId: string,
    anonymous = false,
    regenerateAnonymous = false,
    reviewComments?: boolean,
  ): Promise<ShareLinkResponse> {
    const result = await this.request<ShareLinkResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/share`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          anonymous,
          ...(regenerateAnonymous ? { regenerate_anonymous: true } : {}),
          ...(reviewComments === undefined ? {} : { review_comments: reviewComments }),
        }),
      }
    )
    captureAnalyticsEvent('share_link_created', {
      anonymous,
      review_comments: Boolean(reviewComments),
      surface: 'share',
    })
    return result
  }

  async revokeShareLink(resumeId: string): Promise<void> {
    const res = await this.authedFetch(
      `${API_BASE}/resumes/${encodeURIComponent(resumeId)}/share`,
      { method: 'DELETE' }
    )
    if (!res.ok && res.status !== 204) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
  }

  async getSharedResume(shareToken: string): Promise<SharedResumeResponse> {
    return this.request<SharedResumeResponse>(`/share/${encodeURIComponent(shareToken)}`)
  }

  async listPublicReviewComments(shareToken: string): Promise<ReviewCommentResponse[]> {
    return this.request<ReviewCommentResponse[]>(
      `/share/${encodeURIComponent(shareToken)}/review-comments`,
    )
  }

  async addPublicReviewComment(
    shareToken: string,
    body: ReviewCommentCreateRequest,
  ): Promise<ReviewCommentResponse> {
    return this.request<ReviewCommentResponse>(
      `/share/${encodeURIComponent(shareToken)}/review-comments`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      },
    )
  }

  async listReviewComments(resumeId: string): Promise<ReviewCommentListResponse> {
    const res = await this.authedFetch(
      `${API_BASE}/resumes/${encodeURIComponent(resumeId)}/review-comments`,
    )
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return {
      comments: await res.json() as ReviewCommentResponse[],
      truncated: res.headers.get('X-Review-Comments-Truncated') === 'true',
    }
  }

  async resolveReviewComment(
    resumeId: string,
    commentId: string,
    resolved: boolean,
  ): Promise<ReviewCommentResponse> {
    return this.request<ReviewCommentResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/review-comments/${encodeURIComponent(commentId)}/resolve`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resolved }),
      },
    )
  }

  // ---------------------------------------------------------------- //
  //  Bulk export (Feature 49)                                         //
  // ---------------------------------------------------------------- //

  async bulkExport(format: 'tex' | 'pdf' | 'docx'): Promise<Blob> {
    const res = await this.authedFetch(
      `${API_BASE}/resumes/export/bulk?format=${format}`
    )
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.blob()
  }

  // ---------------------------------------------------------------- //
  //  Date standardizer (Feature 57)                                   //
  // ---------------------------------------------------------------- //

  async standardizeDates(
    latex_content: string,
    target_format: 'MMM YYYY' | 'MMMM YYYY' | 'YYYY-MM' | 'MM/YYYY'
  ): Promise<StandardizeDatesResponse> {
    return this.request<StandardizeDatesResponse>('/ai/standardize-dates', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ latex_content, target_format }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Feature flags                                                    //
  // ---------------------------------------------------------------- //

  async getAdminFeatureFlags(): Promise<Array<{
    key: string
    enabled: boolean
    label: string
    description: string | null
    updated_at: string | null
  }>> {
    return this.request('/admin/feature-flags')
  }

  async updateFeatureFlag(key: string, enabled: boolean, reason: string): Promise<{
    key: string
    enabled: boolean
    label: string
    description: string | null
    updated_at: string | null
  }> {
    return this.request(`/admin/feature-flags/${encodeURIComponent(key)}`, {
      method: 'PATCH',
      body: JSON.stringify({ enabled, reason }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Entitlements — Admin Control Plane                              //
  // ---------------------------------------------------------------- //

  /** Per-user effective feature map (auth optional; anonymous → free map). */
  async getEntitlements(signal?: AbortSignal): Promise<EntitlementsResponse> {
    return this.request<EntitlementsResponse>('/config/entitlements?include_quotas=false', { cache: 'no-store', signal })
  }

  /** Full admin entitlements state: registry, kill-switches, matrix, plan families. */
  async getAdminEntitlements(): Promise<AdminEntitlementsState> {
    return this.request<AdminEntitlementsState>('/admin/entitlements')
  }

  /** Kill or restore a feature globally. ``disabled=true`` means killed. */
  async updateKillSwitch(
    key: string,
    disabled: boolean,
    reason: string,
    expectedDisabled?: boolean,
  ): Promise<AdminEntitlementsState> {
    return this.request<AdminEntitlementsState>(
      `/admin/entitlements/kill-switch/${encodeURIComponent(key)}`,
      {
        method: 'PATCH',
        body: JSON.stringify({ disabled, reason, expected_disabled: expectedDisabled }),
      },
    )
  }

  /** Toggle a single feature × plan-family matrix cell. Returns fresh state. */
  async updateMatrixCell(
    planFamily: string,
    featureKey: string,
    enabled: boolean,
    reason: string,
    expectedEnabled?: boolean,
  ): Promise<AdminEntitlementsState> {
    return this.request<AdminEntitlementsState>('/admin/entitlements/matrix', {
      method: 'PATCH',
      body: JSON.stringify({
        plan_family: planFamily,
        feature_key: featureKey,
        enabled,
        reason,
        expected_enabled: expectedEnabled,
      }),
    })
  }

  /** Account roles restrict access independently of plans and document permissions. */
  async updateRoleCell(
    role: EntitlementRole,
    featureKey: string,
    enabled: boolean,
    reason: string,
    expectedEnabled?: boolean,
  ): Promise<AdminEntitlementsState> {
    return this.request<AdminEntitlementsState>('/admin/entitlements/roles', {
      method: 'PATCH',
      body: JSON.stringify({
        role,
        feature_key: featureKey,
        enabled,
        reason,
        expected_enabled: expectedEnabled,
      }),
    })
  }

  async getAdminUsers(params?: {
    q?: string
    id?: string
    limit?: number
    offset?: number
  }): Promise<AdminUsersResponse> {
    const qs = new URLSearchParams()
    if (params?.q) qs.set('q', params.q)
    if (params?.id) qs.set('id', params.id)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminUsersResponse>(`/admin/users${suffix}`)
  }

  /**
   * Update a user's role. Throws on 409 (last_admin guard or approval_required)
   * — the thrown Error message contains the API message for callers.
   */
  async updateUserRole(
    id: string,
    role: UserRole,
    options?: { reason?: string; approvalId?: string },
  ): Promise<AdminUser> {
    const body: { role: UserRole; reason?: string; approval_id?: string } = { role }
    if (options?.reason) body.reason = options.reason
    if (options?.approvalId) body.approval_id = options.approvalId
    return this.request<AdminUser>(`/admin/users/${encodeURIComponent(id)}/role`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    })
  }

  async getAdminActivation(params?: {
    days?: number
    plan?: string
    provider?: string
    activation_window_days?: number
  }): Promise<AdminActivationResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.provider) qs.set('provider', params.provider)
    if (params?.activation_window_days != null) {
      qs.set('activation_window_days', String(params.activation_window_days))
    }
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminActivationResponse>(`/admin/analytics/activation${suffix}`)
  }

  async getAdminRetention(weeks = 8, signupMonth?: string): Promise<AdminRetentionResponse> {
    const qs = new URLSearchParams({ weeks: String(weeks) })
    if (signupMonth) qs.set('signup_month', signupMonth)
    return this.request<AdminRetentionResponse>(`/admin/analytics/retention?${qs}`)
  }

  async getAdminTrafficSources(params?: {
    days?: number
    start_date?: string
    end_date?: string
    include_internal?: boolean
  }): Promise<AdminTrafficSourcesResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminTrafficSourcesResponse>(`/admin/analytics/traffic-sources${suffix}`)
  }

  async getAdminSeoPerformance(days = 30): Promise<AdminSeoPerformanceResponse> {
    const qs = new URLSearchParams({ days: String(days) })
    return this.request<AdminSeoPerformanceResponse>(
      `/admin/analytics/search-console?${qs}`,
    )
  }

  async getAdminCampaignCosts(params?: {
    campaign?: string
    currency?: string
    start_date?: string
    end_date?: string
    limit?: number
    offset?: number
  }): Promise<AdminCampaignCostListResponse> {
    const qs = new URLSearchParams()
    if (params?.campaign) qs.set('campaign', params.campaign)
    if (params?.currency) qs.set('currency', params.currency)
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCampaignCostListResponse>(
      `/admin/analytics/campaign-costs${suffix}`,
    )
  }

  async createAdminCampaignCost(
    body: AdminCampaignCostCreateInput,
  ): Promise<AdminCampaignCostEntry> {
    return this.request<AdminCampaignCostEntry>('/admin/analytics/campaign-costs', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async updateAdminCampaignCost(
    id: string,
    body: AdminCampaignCostUpdateInput,
  ): Promise<AdminCampaignCostEntry> {
    return this.request<AdminCampaignCostEntry>(
      `/admin/analytics/campaign-costs/${encodeURIComponent(id)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async deleteAdminCampaignCost(
    id: string,
    reason: string,
  ): Promise<{ id: string; deleted: boolean }> {
    const qs = new URLSearchParams({ reason })
    return this.request<{ id: string; deleted: boolean }>(
      `/admin/analytics/campaign-costs/${encodeURIComponent(id)}?${qs}`,
      { method: 'DELETE' },
    )
  }

  async importAdminCampaignCosts(
    body: AdminCampaignCostImportInput,
  ): Promise<AdminCampaignCostImportResponse> {
    return this.request<AdminCampaignCostImportResponse>(
      '/admin/analytics/campaign-costs/import',
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async getAdminCampaignRoi(params?: {
    days?: number
    start_date?: string
    end_date?: string
    currency?: string
    include_internal?: boolean
  }): Promise<AdminCampaignCostReport> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.currency) qs.set('currency', params.currency)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCampaignCostReport>(
      `/admin/analytics/campaign-roi${suffix}`,
    )
  }

  async getAdminLandingConversion(days = 30): Promise<AdminLandingConversionResponse> {
    const qs = new URLSearchParams({ days: String(days) })
    return this.request<AdminLandingConversionResponse>(`/admin/analytics/landing-conversion?${qs}`)
  }

  async getAdminOnboardingAnalytics(params?: {
    days?: number
    start_date?: string
    end_date?: string
    flow_version?: string
    include_internal?: boolean
  }): Promise<AdminOnboardingAnalyticsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.flow_version) qs.set('flow_version', params.flow_version)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminOnboardingAnalyticsResponse>(
      `/admin/analytics/onboarding${suffix}`,
    )
  }

  async getAdminPrivacyBreakdowns(params?: {
    days?: number
    start_date?: string
    end_date?: string
    include_internal?: boolean
  }): Promise<AdminPrivacyBreakdownResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPrivacyBreakdownResponse>(
      `/admin/analytics/privacy-breakdowns${suffix}`,
    )
  }

  async getAdminConsentAnalytics(params?: {
    days?: number
    start_date?: string
    end_date?: string
  }): Promise<AdminConsentAnalyticsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminConsentAnalyticsResponse>(`/admin/analytics/consent${suffix}`)
  }

  async getAdminAnalyticsLocalization(params?: {
    days?: number
    start_date?: string
    end_date?: string
    include_internal?: boolean
  }): Promise<AdminLocalizationAnalyticsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminLocalizationAnalyticsResponse>(
      `/admin/analytics/localization${suffix}`,
    )
  }

  async getAdminFlagExposure(): Promise<AdminFlagExposureResponse> {
    return this.request<AdminFlagExposureResponse>('/admin/analytics/flag-exposure')
  }

  async getEligibleSurveys(params?: {
    surface?: string
    trigger_event?: string
  }): Promise<EligibleSurveysResponse> {
    const qs = new URLSearchParams()
    if (params?.surface) qs.set('surface', params.surface)
    if (params?.trigger_event) qs.set('trigger_event', params.trigger_event)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<EligibleSurveysResponse>(`/surveys/eligible${suffix}`)
  }

  async submitSurveyResponse(
    surveyId: string,
    payload: SurveyResponseInput,
  ): Promise<SurveyResponseResult> {
    return this.request<SurveyResponseResult>(
      `/surveys/${encodeURIComponent(surveyId)}/responses`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    )
  }

  async dismissSurvey(
    surveyId: string,
    payload?: SurveyDismissInput,
  ): Promise<SurveyDismissResult> {
    return this.request<SurveyDismissResult>(
      `/surveys/${encodeURIComponent(surveyId)}/dismiss`,
      {
        method: 'POST',
        body: JSON.stringify(payload ?? {}),
      },
    )
  }

  async getAdminSurveys(params?: {
    status?: SurveyStatus
    limit?: number
    offset?: number
  }): Promise<AdminSurveyListResponse> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSurveyListResponse>(`/admin/surveys${suffix}`)
  }

  async createAdminSurvey(
    payload: AdminSurveyCreateInput,
  ): Promise<AdminSurveyDefinition> {
    return this.request<AdminSurveyDefinition>('/admin/surveys', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  }

  async updateAdminSurvey(
    surveyId: string,
    payload: AdminSurveyUpdateInput,
  ): Promise<AdminSurveyDefinition> {
    return this.request<AdminSurveyDefinition>(
      `/admin/surveys/${encodeURIComponent(surveyId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      },
    )
  }

  async archiveAdminSurvey(
    surveyId: string,
    payload: AdminSurveyArchiveInput,
  ): Promise<AdminSurveyDefinition> {
    return this.request<AdminSurveyDefinition>(
      `/admin/surveys/${encodeURIComponent(surveyId)}/archive`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    )
  }

  async getAdminSurveyAnalytics(params?: {
    days?: number
    survey_id?: string
    kind?: SurveyKind
    plan_family?: string
    feature_key?: string
  }): Promise<AdminSurveyAnalyticsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.survey_id) qs.set('survey_id', params.survey_id)
    if (params?.kind) qs.set('kind', params.kind)
    if (params?.plan_family) qs.set('plan_family', params.plan_family)
    if (params?.feature_key) qs.set('feature_key', params.feature_key)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSurveyAnalyticsResponse>(
      `/admin/analytics/surveys${suffix}`,
    )
  }

  async getAdminCohorts(tenantId?: string): Promise<AdminCohortListResponse> {
    const qs = new URLSearchParams()
    if (tenantId) qs.set('tenant_id', tenantId)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCohortListResponse>(`/admin/cohorts${suffix}`)
  }

  async createAdminCohort(payload: AdminCohortCreatePayload): Promise<AdminCohort> {
    return this.request<AdminCohort>('/admin/cohorts', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  }

  async mapAdminCohortFlag(
    cohortId: string,
    flagKey: string,
    reason: string,
  ): Promise<AdminCohort> {
    return this.request<AdminCohort>(
      `/admin/cohorts/${encodeURIComponent(cohortId)}/mappings`,
      {
        method: 'POST',
        body: JSON.stringify({ flag_key: flagKey, reason, confirm: true }),
      },
    )
  }

  async getAdminExperiments(params?: {
    status?: AdminExperiment['status']
    limit?: number
    offset?: number
  }): Promise<AdminExperimentListResponse> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminExperimentListResponse>(`/admin/experiments${suffix}`)
  }

  async createAdminExperiment(
    payload: AdminExperimentCreateInput,
  ): Promise<AdminExperiment> {
    return this.request<AdminExperiment>('/admin/experiments', {
      method: 'POST',
      body: JSON.stringify({ ...payload, confirm: true }),
    })
  }

  async getAdminExperiment(experimentId: string): Promise<AdminExperiment> {
    return this.request<AdminExperiment>(
      `/admin/experiments/${encodeURIComponent(experimentId)}`,
    )
  }

  async getAdminExperimentResults(
    experimentId: string,
  ): Promise<AdminExperimentResults> {
    return this.request<AdminExperimentResults>(
      `/admin/experiments/${encodeURIComponent(experimentId)}/results`,
    )
  }

  async startAdminExperiment(
    experimentId: string,
    reason: string,
  ): Promise<AdminExperiment> {
    return this.request<AdminExperiment>(
      `/admin/experiments/${encodeURIComponent(experimentId)}/start`,
      {
        method: 'POST',
        body: JSON.stringify({ reason, confirm: true }),
      },
    )
  }

  async unmapAdminCohortFlag(
    cohortId: string,
    flagKey: string,
    reason: string,
  ): Promise<AdminCohort> {
    const qs = new URLSearchParams({ reason, confirm: 'true' })
    return this.request<AdminCohort>(
      `/admin/cohorts/${encodeURIComponent(cohortId)}/mappings/${encodeURIComponent(flagKey)}?${qs}`,
      { method: 'DELETE' },
    )
  }

  async syncAdminCohort(
    cohortId: string,
    payload: AdminCohortSyncPayload,
  ): Promise<AdminCohort> {
    return this.request<AdminCohort>(
      `/admin/cohorts/${encodeURIComponent(cohortId)}/sync`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      },
    )
  }

  async revertAdminExperimentAssignments(
    experimentId: string,
    reason: string,
  ): Promise<AdminExperiment> {
    return this.request<AdminExperiment>(
      `/admin/experiments/${encodeURIComponent(experimentId)}/revert`,
      {
        method: 'POST',
        body: JSON.stringify({ reason, confirm: true }),
      },
    )
  }

  private async adminPostHogRead<T>(path: string): Promise<T> {
    const res = await this.authedFetch(`${API_BASE}${path}`, { method: 'GET' })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      const error = new Error(
        `HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`,
      ) as Error & { code?: string; status?: string; statusCode?: number }
      error.statusCode = res.status
      try {
        const parsed = JSON.parse(bodyText) as { detail?: unknown }
        const detail = parsed?.detail
        if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
          const code = (detail as { code?: unknown }).code
          const status = (detail as { status?: unknown }).status
          if (typeof code === 'string') error.code = code
          if (typeof status === 'string') error.status = status
        }
      } catch {
        // Non-JSON error bodies keep only the generic HTTP status message.
      }
      throw error
    }
    return res.json() as Promise<T>
  }

  async getAdminPostHogStatus(): Promise<AdminPostHogStatus> {
    return this.request<AdminPostHogStatus>('/admin/posthog/status')
  }

  async getAdminPostHogEmbeds(): Promise<AdminPostHogEmbedsResponse> {
    return this.adminPostHogRead<AdminPostHogEmbedsResponse>('/admin/posthog/embeds')
  }

  async getAdminPostHogCdpStatus(): Promise<AdminPostHogCdpStatus> {
    return this.adminPostHogRead<AdminPostHogCdpStatus>('/admin/posthog/cdp/status')
  }

  async disableAdminPostHogCdpDestination(
    destinationId: string,
    reason: string,
    confirm: boolean,
  ): Promise<AdminPostHogCdpDestinationDisableResult> {
    if (confirm !== true) throw new Error('Explicit confirmation is required')
    return this.request<AdminPostHogCdpDestinationDisableResult>(
      `/admin/posthog/cdp/destinations/${encodeURIComponent(destinationId)}/disable`,
      { method: 'POST', body: JSON.stringify({ reason, confirm }) },
    )
  }

  async recordAnalyticsOptOut(): Promise<AnalyticsOptOutResponse> {
    const res = await this.authedFetch(`${API_BASE}/account/privacy/analytics-opt-out`, {
      method: 'POST',
      keepalive: true,
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.json() as Promise<AnalyticsOptOutResponse>
  }

  async getAdminPostHogSamples(params?: {
    days?: number
    item_type?: 'survey' | 'experiment'
    item_id?: string
  }): Promise<AdminPostHogSamplesResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.item_type) qs.set('item_type', params.item_type)
    if (params?.item_id) qs.set('item_id', params.item_id)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPostHogSamplesResponse>(`/admin/posthog/samples${suffix}`)
  }

  async getAdminPostHogSurveys(params?: {
    limit?: number
    offset?: number
    status?: string
    search?: string
    plan?: string
    feature?: string
  }): Promise<AdminPostHogSurveyListResponse> {
    const qs = new URLSearchParams()
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    if (params?.status) qs.set('status', params.status)
    if (params?.search) qs.set('search', params.search)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPostHogSurveyListResponse>(`/admin/posthog/surveys${suffix}`)
  }

  async getAdminPostHogSurvey(surveyId: string): Promise<AdminPostHogSurvey> {
    return this.request<AdminPostHogSurvey>(
      `/admin/posthog/surveys/${encodeURIComponent(surveyId)}`,
    )
  }

  async getAdminPostHogSurveyResponses(
    surveyId: string,
    params?: { limit?: number; offset?: number },
  ): Promise<AdminPostHogSurveyResponsesSummary> {
    const qs = new URLSearchParams()
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPostHogSurveyResponsesSummary>(
      `/admin/posthog/surveys/${encodeURIComponent(surveyId)}/responses${suffix}`,
    )
  }

  async recordPostHogSurveyExperimentEvent(payload: {
    anonymous_id: string
    item_type: 'survey' | 'experiment'
    item_id: string
    event: 'exposure' | 'completion' | 'dismissal'
    feature_key?: string
    surface?: string
    score?: number
  }): Promise<{ accepted: number; duplicate: number; window: string }> {
    return this.request('/analytics/posthog/events', {
      method: 'POST',
      body: JSON.stringify(payload),
      keepalive: true,
    })
  }

  async pauseAdminPostHogSurvey(
    surveyId: string,
    reason: string,
    confirm: boolean,
  ): Promise<AdminPostHogMutationResult> {
    if (confirm !== true) throw new Error('Explicit confirmation is required')
    return this.request<AdminPostHogMutationResult>(
      `/admin/posthog/surveys/${encodeURIComponent(surveyId)}/pause`,
      { method: 'POST', body: JSON.stringify({ reason, confirm }) },
    )
  }

  async stopAdminPostHogSurvey(
    surveyId: string,
    reason: string,
    confirm: boolean,
  ): Promise<AdminPostHogMutationResult> {
    if (confirm !== true) throw new Error('Explicit confirmation is required')
    return this.request<AdminPostHogMutationResult>(
      `/admin/posthog/surveys/${encodeURIComponent(surveyId)}/stop`,
      { method: 'POST', body: JSON.stringify({ reason, confirm }) },
    )
  }

  async getAdminPostHogExperiments(params?: {
    limit?: number
    offset?: number
    status?: string
    search?: string
    plan?: string
    feature?: string
  }): Promise<AdminPostHogExperimentListResponse> {
    const qs = new URLSearchParams()
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    if (params?.status) qs.set('status', params.status)
    if (params?.search) qs.set('search', params.search)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPostHogExperimentListResponse>(
      `/admin/posthog/experiments${suffix}`,
    )
  }

  async getAdminPostHogExperiment(experimentId: string): Promise<AdminPostHogExperiment> {
    return this.request<AdminPostHogExperiment>(
      `/admin/posthog/experiments/${encodeURIComponent(experimentId)}`,
    )
  }

  async pauseAdminPostHogExperiment(
    experimentId: string,
    reason: string,
    confirm: boolean,
  ): Promise<AdminPostHogMutationResult> {
    if (confirm !== true) throw new Error('Explicit confirmation is required')
    return this.request<AdminPostHogMutationResult>(
      `/admin/posthog/experiments/${encodeURIComponent(experimentId)}/pause`,
      { method: 'POST', body: JSON.stringify({ reason, confirm }) },
    )
  }

  async stopAdminPostHogExperiment(
    experimentId: string,
    reason: string,
    confirm: boolean,
  ): Promise<AdminPostHogMutationResult> {
    if (confirm !== true) throw new Error('Explicit confirmation is required')
    return this.request<AdminPostHogMutationResult>(
      `/admin/posthog/experiments/${encodeURIComponent(experimentId)}/stop`,
      { method: 'POST', body: JSON.stringify({ reason, confirm }) },
    )
  }

  async evaluateCohortFlags(
    anonymousId: string,
    flagKeys: string[],
  ): Promise<AdminCohortEvaluationResponse> {
    return this.request<AdminCohortEvaluationResponse>('/analytics/cohorts/evaluate', {
      method: 'POST',
      body: JSON.stringify({ anonymous_id: anonymousId, flag_keys: flagKeys }),
    })
  }

  async stopAdminExperiment(
    experimentId: string,
    reason: string,
    revertAssignments = true,
  ): Promise<AdminExperiment> {
    return this.request<AdminExperiment>(
      `/admin/experiments/${encodeURIComponent(experimentId)}/stop`,
      {
        method: 'POST',
        body: JSON.stringify({
          reason,
          confirm: true,
          revert_assignments: revertAssignments,
        }),
      },
    )
  }

  async getAdminLinterRules(days = 30): Promise<AdminLinterRulesResponse> {
    const qs = new URLSearchParams({ days: String(days) })
    return this.request<AdminLinterRulesResponse>(`/admin/linter/rules?${qs}`)
  }

  async getAdminEditorModeUsage(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminEditorModeUsageResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminEditorModeUsageResponse>(
      `/admin/analytics/editor-modes${suffix}`,
    )
  }

  async getAdminTrialAttribution(params?: {
    days?: number
    start_date?: string
    end_date?: string
  }): Promise<AdminTrialAttributionResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminTrialAttributionResponse>(
      `/admin/analytics/trial-attribution${suffix}`,
    )
  }

  async getAdminTrialHealth(): Promise<AdminTrialHealthResponse> {
    return this.request<AdminTrialHealthResponse>('/admin/analytics/trial-health')
  }

  async getAdminPlanHealth(days = 30): Promise<AdminPlanHealthResponse> {
    return this.request<AdminPlanHealthResponse>(
      `/admin/analytics/plan-health?days=${encodeURIComponent(String(days))}`,
    )
  }

  async getAdminTeamSeatUtilization(params?: {
    days?: number
    start_date?: string
    end_date?: string
    owner_id?: string
    tenant_id?: string
    include_internal?: boolean
  }): Promise<AdminTeamSeatResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.owner_id) qs.set('owner_id', params.owner_id)
    if (params?.tenant_id) qs.set('tenant_id', params.tenant_id)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminTeamSeatResponse>(`/admin/analytics/team-seats${suffix}`)
  }

  async getAdminTenantBranding(params?: {
    include_internal?: boolean
  }): Promise<AdminTenantBrandingResponse> {
    const qs = new URLSearchParams()
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminTenantBrandingResponse>(`/admin/tenants/branding${suffix}`)
  }

  async getAdminAiCost(params?: {
    days?: number
    plan?: string
    feature?: string
    persona?: string
    invoice_total_minor?: number
    invoice_reference?: string
  }): Promise<AdminAiCostResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.persona) qs.set('persona', params.persona)
    if (params?.invoice_total_minor != null) qs.set('invoice_total_minor', String(params.invoice_total_minor))
    if (params?.invoice_reference) qs.set('invoice_reference', params.invoice_reference)
    return this.request<AdminAiCostResponse>(`/admin/analytics/ai-cost?${qs}`)
  }

  async getAdminAiUsage(params?: {
    days?: number
    plan?: string
    feature?: string
    provider?: string
    model?: string
    persona?: string
  }): Promise<AdminAiUsageResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.provider) qs.set('provider', params.provider)
    if (params?.model) qs.set('model', params.model)
    if (params?.persona) qs.set('persona', params.persona)
    return this.request<AdminAiUsageResponse>(`/admin/analytics/ai-usage?${qs}`)
  }

  async getAdminCredentialMix(params?: {
    days?: number
    plan?: string
    feature?: string
    provider?: string
    model?: string
    persona?: string
    include_internal?: boolean
  }): Promise<AdminCredentialMixResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.provider) qs.set('provider', params.provider)
    if (params?.model) qs.set('model', params.model)
    if (params?.persona) qs.set('persona', params.persona)
    applyCohortQuery(qs, params?.include_internal)
    return this.request<AdminCredentialMixResponse>(`/admin/analytics/credential-mix?${qs}`)
  }

  async getAdminCompileLatency(params?: {
    days?: number
    plan?: string
    compiler?: string
    template?: string
  }): Promise<AdminCompileLatencyResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.compiler) qs.set('compiler', params.compiler)
    if (params?.template) qs.set('template', params.template)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCompileLatencyResponse>(`/admin/analytics/compile-latency${suffix}`)
  }

  async getAdminAiLatencyRetry(params?: {
    days?: number
    plan?: string
    feature?: string
    provider?: string
    model?: string
  }): Promise<AdminAiLatencyRetryResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.provider) qs.set('provider', params.provider)
    if (params?.model) qs.set('model', params.model)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAiLatencyRetryResponse>(
      `/admin/analytics/ai-latency-retry${suffix}`,
    )
  }

  async getAdminAiFallbacks(params?: {
    days?: number
    plan?: string
    feature?: string
    provider?: string
    model?: string
  }): Promise<AdminAiFallbacksResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.provider) qs.set('provider', params.provider)
    if (params?.model) qs.set('model', params.model)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAiFallbacksResponse>(
      `/admin/analytics/ai-fallbacks${suffix}`,
    )
  }

  async getAdminAiPromptVersions(params?: {
    days?: number
    prompt_id?: string
    version?: string
    feature?: string
    provider?: string
    model?: string
    plan?: string
    version_a?: string
    version_b?: string
  }): Promise<AdminAiPromptVersionsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.prompt_id) qs.set('prompt_id', params.prompt_id)
    if (params?.version) qs.set('version', params.version)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.provider) qs.set('provider', params.provider)
    if (params?.model) qs.set('model', params.model)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.version_a) qs.set('version_a', params.version_a)
    if (params?.version_b) qs.set('version_b', params.version_b)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAiPromptVersionsResponse>(
      `/admin/analytics/prompt-versions${suffix}`,
    )
  }

  async getAdminCompileErrors(params?: {
    days?: number
    plan?: string
    compiler?: string
    template?: string
    error_class?: AdminCompileErrorClassKey
  }): Promise<AdminCompileErrorsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.compiler) qs.set('compiler', params.compiler)
    if (params?.template) qs.set('template', params.template)
    if (params?.error_class) qs.set('error_class', params.error_class)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCompileErrorsResponse>(`/admin/analytics/compile-errors${suffix}`)
  }

  async getAdminErrorFeed(params?: {
    days?: number
    source?: 'frontend' | 'backend'
    route?: string
    error_class?: string
    limit?: number
  }): Promise<AdminErrorFeedResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.source) qs.set('source', params.source)
    if (params?.route) qs.set('route', params.route)
    if (params?.error_class) qs.set('error_class', params.error_class)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminErrorFeedResponse>(`/admin/analytics/errors${suffix}`)
  }

  async evaluateAdminErrorAlerts(body: {
    reason: string
    confirm: boolean
    dry_run?: boolean
  }): Promise<AdminErrorAlertEvaluation> {
    return this.request<AdminErrorAlertEvaluation>('/admin/analytics/errors/evaluate', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminDocumentComplexity(params?: {
    days?: number
    plan?: string
    compiler?: string
    template?: string
    include_internal?: boolean
  }): Promise<AdminDocumentComplexityResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.compiler) qs.set('compiler', params.compiler)
    if (params?.template) qs.set('template', params.template)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminDocumentComplexityResponse>(
      `/admin/analytics/document-complexity${suffix}`,
    )
  }

  async getAdminPdfAccessibility(params?: {
    days?: number
    start_date?: string
    end_date?: string
    template_id?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminPdfAccessibilityResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.template_id) qs.set('template_id', params.template_id)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPdfAccessibilityResponse>(
      `/admin/analytics/pdf-accessibility${suffix}`,
    )
  }

  async getAdminAccessReview(): Promise<AdminAccessReviewResponse> {
    return this.request<AdminAccessReviewResponse>('/admin/access-review')
  }

  async downloadAdminAccessReviewCsv(): Promise<Blob> {
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/access-review/export.csv`,
    )
    if (!response.ok) {
      throw new Error(`Access review CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async attestAdminAccessReview(
    body: AdminAccessReviewAttestRequest,
  ): Promise<AdminAccessReviewAttestResponse> {
    return this.request<AdminAccessReviewAttestResponse>('/admin/access-review/attest', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminFilteredTimeseries(params: {
    days?: number
    metric: AdminTimeseriesMetric
    dimension?: AdminTimeseriesDimension
    value?: string
  }): Promise<AdminFilteredTimeseriesResponse> {
    const qs = new URLSearchParams({ metric: params.metric })
    if (params.days != null) qs.set('days', String(params.days))
    if (params.dimension) qs.set('dimension', params.dimension)
    if (params.value) qs.set('value', params.value)
    return this.request<AdminFilteredTimeseriesResponse>(`/admin/analytics/timeseries?${qs}`)
  }

  async getAdminFeatureDepth(params?: {
    days?: number
    plan?: string
    cohort?: string
  }): Promise<AdminFeatureDepthResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.cohort) qs.set('cohort', params.cohort)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminFeatureDepthResponse>(`/admin/analytics/feature-depth${suffix}`)
  }

  async getAdminFeatureAdoption(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    role?: string
    cohort?: string
    feature?: string
    include_internal?: boolean
  }): Promise<AdminFeatureAdoptionResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.role) qs.set('role', params.role)
    if (params?.cohort) qs.set('cohort', params.cohort)
    if (params?.feature) qs.set('feature', params.feature)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminFeatureAdoptionResponse>(`/admin/analytics/feature-adoption${suffix}`)
  }

  async getAdminSurfaceUsage(params?: {
    days?: number
    surface?: AdminSurfaceUsageSurfaceKey
    plan?: string
    include_internal?: boolean
  }): Promise<AdminSurfaceUsageResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.surface) qs.set('surface', params.surface)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSurfaceUsageResponse>(`/admin/analytics/surface-usage${suffix}`)
  }

  async getAdminPowerChurn(params?: {
    days?: number
    plan?: string
    include_internal?: boolean
  }): Promise<AdminPowerChurnResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPowerChurnResponse>(`/admin/analytics/power-churn${suffix}`)
  }

  async getAdminCollaborationAnalytics(params?: {
    days?: number
    start_date?: string
    end_date?: string
    tenant_id?: string
  }): Promise<AdminCollaborationResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.tenant_id) qs.set('tenant_id', params.tenant_id)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCollaborationResponse>(`/admin/analytics/collaboration${suffix}`)
  }

  async getAdminCareerAdoption(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    cohort?: string
    include_internal?: boolean
  }): Promise<AdminCareerAdoptionResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.cohort) qs.set('cohort', params.cohort)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminCareerAdoptionResponse>(`/admin/analytics/career-adoption${suffix}`)
  }

  async getAdminAcademicFunnel(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    cohort?: string
    include_internal?: boolean
  }): Promise<AdminAcademicFunnelResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.cohort) qs.set('cohort', params.cohort)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAcademicFunnelResponse>(`/admin/analytics/academic-funnel${suffix}`)
  }

  async getAdminTemplatePerformance(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    template?: string
  }): Promise<AdminTemplatePerformanceResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.template) qs.set('template', params.template)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminTemplatePerformanceResponse>(
      `/admin/templates/performance${suffix}`,
    )
  }

  async downloadAdminTemplatePerformanceCsv(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    template?: string
  }): Promise<Blob> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.template) qs.set('template', params.template)
    const suffix = qs.toString() ? `?${qs}` : ''
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/templates/performance/export.csv${suffix}`,
    )
    if (!response.ok) {
      throw new Error(`Template performance CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminTemplateHealth(params?: {
    stale_after_hours?: number
    include_inactive?: boolean
    status?: AdminTemplateHealthStatus
    template?: string
  }): Promise<AdminTemplateHealthResponse> {
    const qs = new URLSearchParams()
    if (params?.stale_after_hours != null) qs.set('stale_after_hours', String(params.stale_after_hours))
    if (params?.include_inactive) qs.set('include_inactive', 'true')
    if (params?.status) qs.set('status', params.status)
    if (params?.template) qs.set('template', params.template)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminTemplateHealthResponse>(`/admin/templates/health${suffix}`)
  }

  async retryAdminTemplateHealth(
    templateId: string,
    body: {
      reason: string
      confirm: true
      request_id: string
      visual_test?: AdminTemplateHealthStatus
      commit_sha?: string
      ci_run_id?: string
    },
  ): Promise<AdminTemplateHealthRetryResponse> {
    return this.request<AdminTemplateHealthRetryResponse>(
      `/admin/templates/${encodeURIComponent(templateId)}/health/retry`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async getAdminContentLibraryAdoption(params?: {
    days?: number
    start_date?: string
    end_date?: string
    category?: string
    status?: AdminContentLibraryStatus
    official?: boolean
    snippet?: string
  }): Promise<AdminContentLibraryResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.category) qs.set('category', params.category)
    if (params?.status) qs.set('status', params.status)
    if (params?.official != null) qs.set('official', String(params.official))
    if (params?.snippet) qs.set('snippet', params.snippet)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminContentLibraryResponse>(
      `/admin/content-library/adoption${suffix}`,
    )
  }

  async downloadAdminContentLibraryAdoptionCsv(params?: {
    days?: number
    start_date?: string
    end_date?: string
    category?: string
    status?: AdminContentLibraryStatus
    official?: boolean
    snippet?: string
  }): Promise<Blob> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.category) qs.set('category', params.category)
    if (params?.status) qs.set('status', params.status)
    if (params?.official != null) qs.set('official', String(params.official))
    if (params?.snippet) qs.set('snippet', params.snippet)
    const suffix = qs.toString() ? `?${qs}` : ''
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/content-library/adoption/export.csv${suffix}`,
    )
    if (!response.ok) {
      throw new Error(`Content library adoption CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminChangelogAdoption(params?: {
    days?: number
    start_date?: string
    end_date?: string
    include_internal?: boolean
  }): Promise<AdminChangelogAdoptionResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminChangelogAdoptionResponse>(`/admin/analytics/changelog${suffix}`)
  }

  async getAdminReferralSummary(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminReferralSummaryResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminReferralSummaryResponse>(`/admin/referrals/summary${suffix}`)
  }

  async downloadAdminReferralSummaryCsv(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    include_internal?: boolean
  }): Promise<Blob> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/referrals/summary/export.csv${suffix}`,
    )
    if (!response.ok) {
      throw new Error(`Referral analytics CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminPathAnalysis(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string[]
    cohort?: 'all' | 'new' | 'established'
    min_edge_count?: number
    include_internal?: boolean
  }): Promise<AdminPathAnalysisResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    for (const plan of params?.plan ?? []) {
      if (plan) qs.append('plan', plan)
    }
    if (params?.cohort) qs.set('cohort', params.cohort)
    if (params?.min_edge_count != null) qs.set('min_edge_count', String(params.min_edge_count))
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminPathAnalysisResponse>(`/admin/analytics/paths${suffix}`)
  }

  async downloadAdminPathAnalysisCsv(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string[]
    cohort?: 'all' | 'new' | 'established'
    min_edge_count?: number
    include_internal?: boolean
  }): Promise<Blob> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    for (const plan of params?.plan ?? []) {
      if (plan) qs.append('plan', plan)
    }
    if (params?.cohort) qs.set('cohort', params.cohort)
    if (params?.min_edge_count != null) qs.set('min_edge_count', String(params.min_edge_count))
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/analytics/paths/export.csv${suffix}`,
    )
    if (!response.ok) {
      throw new Error(`Path analysis CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminAtsScoreDistribution(params?: {
    days?: number
    start_date?: string
    end_date?: string
    industry?: string
    profile?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminAtsScoreDistributionResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.industry) qs.set('industry', params.industry)
    if (params?.profile) qs.set('profile', params.profile)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAtsScoreDistributionResponse>(
      `/admin/analytics/ats-score-distribution${suffix}`,
    )
  }

  async getAdminAtsCoverage(params?: {
    days?: number
    start_date?: string
    end_date?: string
    industry?: string
    profile?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminAtsCoverageResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.industry) qs.set('industry', params.industry)
    if (params?.profile) qs.set('profile', params.profile)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAtsCoverageResponse>(
      `/admin/analytics/ats-coverage${suffix}`,
    )
  }

  async getAdminOptimizationAcceptance(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    feature?: string
    persona?: string
    include_internal?: boolean
  }): Promise<AdminOptimizationAcceptanceResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.persona) qs.set('persona', params.persona)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminOptimizationAcceptanceResponse>(
      `/admin/analytics/optimization-acceptance${suffix}`,
    )
  }

  async downloadAdminOptimizationAcceptanceCsv(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    feature?: string
    persona?: string
    include_internal?: boolean
  }): Promise<Blob> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.feature) qs.set('feature', params.feature)
    if (params?.persona) qs.set('persona', params.persona)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/analytics/optimization-acceptance/export.csv${suffix}`,
    )
    if (!response.ok) {
      throw new Error(`Optimization acceptance CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminAttention(): Promise<AdminAttentionResponse> {
    return this.request<AdminAttentionResponse>('/admin/operations/attention')
  }

  async getAdminAlerts(params?: {
    state?: 'active' | 'open' | 'acknowledged' | 'snoozed' | 'resolved'
    severity?: 'critical' | 'high' | 'medium' | 'low'
    owner?: string
    kind?: string
    limit?: number
    offset?: number
  }): Promise<AdminAlertList> {
    const qs = new URLSearchParams()
    if (params?.state) qs.set('state', params.state)
    if (params?.severity) qs.set('severity', params.severity)
    if (params?.owner) qs.set('owner', params.owner)
    if (params?.kind) qs.set('kind', params.kind)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAlertList>(`/admin/alerts${suffix}`)
  }

  async updateAdminAlert(
    id: string,
    body: { state: 'acknowledged' | 'snoozed'; reason: string; snooze_minutes?: number },
  ): Promise<AdminAlert> {
    return this.request<AdminAlert>(`/admin/alerts/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    })
  }

  async getAdminIncidents(params?: {
    service?: string
    severity?: AdminIncidentSeverity
    status?: AdminIncidentStatus | 'active'
    start_date?: string
    end_date?: string
    limit?: number
    offset?: number
  }): Promise<AdminIncidentList> {
    const qs = new URLSearchParams()
    if (params?.service) qs.set('service', params.service)
    if (params?.severity) qs.set('severity', params.severity)
    if (params?.status) qs.set('status', params.status)
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminIncidentList>(`/admin/operations/incidents${suffix}`)
  }

  async getAdminIncident(id: string): Promise<AdminIncident> {
    return this.request<AdminIncident>(`/admin/operations/incidents/${encodeURIComponent(id)}`)
  }

  async createAdminIncident(body: AdminIncidentInput): Promise<AdminIncident> {
    return this.request<AdminIncident>('/admin/operations/incidents', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async updateAdminIncident(id: string, body: AdminIncidentUpdateInput): Promise<AdminIncident> {
    return this.request<AdminIncident>(
      `/admin/operations/incidents/${encodeURIComponent(id)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async resolveAdminIncident(
    id: string,
    body: { reason?: string; ended_at?: string } = {},
  ): Promise<AdminIncident> {
    return this.request<AdminIncident>(
      `/admin/operations/incidents/${encodeURIComponent(id)}/resolve`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async reopenAdminIncident(
    id: string,
    body: { reason?: string } = {},
  ): Promise<AdminIncident> {
    return this.request<AdminIncident>(
      `/admin/operations/incidents/${encodeURIComponent(id)}/reopen`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async deleteAdminIncident(id: string, reason?: string): Promise<{ deleted: boolean; id: string }> {
    const qs = new URLSearchParams()
    if (reason) qs.set('reason', reason)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<{ deleted: boolean; id: string }>(
      `/admin/operations/incidents/${encodeURIComponent(id)}${suffix}`,
      { method: 'DELETE' },
    )
  }

  async getAdminOperationsHealth(): Promise<AdminOperationsHealthResponse> {
    return this.request<AdminOperationsHealthResponse>('/admin/operations/health')
  }

  async getAdminProviderStatuses(): Promise<AdminProviderStatusResponse> {
    return this.request<AdminProviderStatusResponse>('/admin/operations/providers')
  }

  async getAdminRateLimits(
    window: AdminRateLimitWindow = 'minute',
    options?: { signal?: AbortSignal },
  ): Promise<AdminRateLimitDashboardResponse> {
    const qs = new URLSearchParams({ window })
    return this.request<AdminRateLimitDashboardResponse>(
      `/admin/operations/rate-limits?${qs}`,
      options?.signal ? { signal: options.signal } : undefined,
    )
  }

  async getAdminRateLimitReviews(
    params?: {
      limit?: number
      offset?: number
    },
    options?: { signal?: AbortSignal },
  ): Promise<AdminRateLimitReviewList> {
    const qs = new URLSearchParams()
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminRateLimitReviewList>(
      `/admin/operations/rate-limits/reviews${suffix}`,
      options?.signal ? { signal: options.signal } : undefined,
    )
  }

  async createAdminRateLimitReview(
    body: AdminRateLimitReviewInput,
  ): Promise<AdminRateLimitReview> {
    return this.request<AdminRateLimitReview>('/admin/operations/rate-limits/reviews', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminOperationsQueues(): Promise<AdminQueueMetricsResponse> {
    return this.request<AdminQueueMetricsResponse>('/admin/operations/queues')
  }

  async getAdminOperationsDlq(params: { taskName?: string; limit?: number } = {}): Promise<AdminDlqResponse> {
    const qs = new URLSearchParams()
    if (params.taskName) qs.set('task_name', params.taskName)
    if (params.limit) qs.set('limit', String(params.limit))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminDlqResponse>(`/admin/operations/dlq${suffix}`)
  }

  async retryAdminDlqEntry(taskName: string, taskId: string): Promise<AdminDlqMutationResponse> {
    return this.request<AdminDlqMutationResponse>(
      `/admin/operations/dlq/${encodeURIComponent(taskName)}/${encodeURIComponent(taskId)}/retry`,
      { method: 'POST' },
    )
  }

  async resolveAdminDlqEntry(taskName: string, taskId: string): Promise<AdminDlqMutationResponse> {
    return this.request<AdminDlqMutationResponse>(
      `/admin/operations/dlq/${encodeURIComponent(taskName)}/${encodeURIComponent(taskId)}/resolve`,
      { method: 'POST' },
    )
  }

  async getAdminArtifactLifecycle(): Promise<AdminArtifactLifecycleReport> {
    return this.request<AdminArtifactLifecycleReport>('/admin/operations/artifacts/lifecycle')
  }

  async runAdminArtifactCleanup(
    body: AdminArtifactCleanupRequest,
  ): Promise<AdminArtifactCleanupResponse> {
    return this.request<AdminArtifactCleanupResponse>('/admin/operations/artifacts/cleanup', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminRetentionOverview(): Promise<AdminRetentionOverview> {
    return this.request<AdminRetentionOverview>('/admin/operations/retention')
  }

  async updateAdminRetentionPolicy(
    dataClass: AdminRetentionDataClass,
    body: AdminRetentionPolicyUpdate,
  ): Promise<AdminRetentionClass> {
    return this.request<AdminRetentionClass>(
      `/admin/operations/retention/${encodeURIComponent(dataClass)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async runAdminRetentionDryRun(
    dataClass: AdminRetentionDataClass,
    body: AdminRetentionRunRequest,
  ): Promise<AdminRetentionRun> {
    return this.request<AdminRetentionRun>(
      `/admin/operations/retention/${encodeURIComponent(dataClass)}/dry-run`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async runAdminRetentionPurge(
    dataClass: AdminRetentionDataClass,
    body: AdminRetentionRunRequest,
  ): Promise<AdminRetentionRun> {
    return this.request<AdminRetentionRun>(
      `/admin/operations/retention/${encodeURIComponent(dataClass)}/purge`,
      {
        method: 'POST',
        body: JSON.stringify({ ...body, confirm: true }),
      },
    )
  }

  async getAdminStuckJobs(params?: {
    min_age_minutes?: number
    limit?: number
    status?: string
    job_id?: string
  }): Promise<AdminStuckJobList> {
    const qs = new URLSearchParams()
    if (params?.min_age_minutes != null) qs.set('min_age_minutes', String(params.min_age_minutes))
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.status) qs.set('status', params.status)
    if (params?.job_id) qs.set('job_id', params.job_id)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminStuckJobList>(`/admin/operations/stuck-jobs${suffix}`)
  }

  async retryAdminStuckJob(
    id: string,
    body: { reason: string; confirm: true; idempotency_key?: string },
  ): Promise<AdminStuckJobActionResponse> {
    return this.request<AdminStuckJobActionResponse>(
      `/admin/operations/stuck-jobs/${encodeURIComponent(id)}/retry`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async cancelAdminStuckJob(
    id: string,
    body: { reason: string; confirm: true; idempotency_key?: string },
  ): Promise<AdminStuckJobActionResponse> {
    return this.request<AdminStuckJobActionResponse>(
      `/admin/operations/stuck-jobs/${encodeURIComponent(id)}/cancel`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async fenceAdminStuckJob(
    id: string,
    body: { reason: string; confirm: true; idempotency_key?: string },
  ): Promise<AdminStuckJobActionResponse> {
    return this.request<AdminStuckJobActionResponse>(
      `/admin/operations/stuck-jobs/${encodeURIComponent(id)}/fence`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async getAdminBillingSummary(
    days = 30,
    params?: {
      start?: string
      end?: string
      granularity?: 'day' | 'month'
      currency?: string
    },
  ): Promise<AdminBillingSummary> {
    const qs = new URLSearchParams({ days: String(days) })
    if (params?.start) qs.set('start', params.start)
    if (params?.end) qs.set('end', params.end)
    if (params?.granularity) qs.set('granularity', params.granularity)
    if (params?.currency) qs.set('currency', params.currency)
    return this.request<AdminBillingSummary>(`/admin/billing/summary?${qs}`)
  }

  async getAdminRevenueGeoBreakdown(params?: {
    days?: number
    start?: string
    end?: string
    currency?: string
    country?: string
    payment_method?: string
    include_internal?: boolean
  }): Promise<AdminRevenueGeoBreakdown> {
    const qs = new URLSearchParams({ days: String(params?.days ?? 30) })
    if (params?.start) qs.set('start', params.start)
    if (params?.end) qs.set('end', params.end)
    if (params?.currency) qs.set('currency', params.currency)
    if (params?.country) qs.set('country', params.country)
    if (params?.payment_method) qs.set('payment_method', params.payment_method)
    if (params?.include_internal) qs.set('include_internal', 'true')
    return this.request<AdminRevenueGeoBreakdown>(
      `/admin/billing/revenue-breakdown?${qs}`,
    )
  }

  async downloadAdminRevenueGeoBreakdownCsv(params?: {
    days?: number
    start?: string
    end?: string
    currency?: string
    country?: string
    payment_method?: string
    include_internal?: boolean
  }): Promise<Blob> {
    const qs = new URLSearchParams({ days: String(params?.days ?? 30) })
    if (params?.start) qs.set('start', params.start)
    if (params?.end) qs.set('end', params.end)
    if (params?.currency) qs.set('currency', params.currency)
    if (params?.country) qs.set('country', params.country)
    if (params?.payment_method) qs.set('payment_method', params.payment_method)
    if (params?.include_internal) qs.set('include_internal', 'true')
    const response = await this.authedFetch(
      `${this.baseUrl}/admin/billing/revenue-breakdown/export.csv?${qs}`,
    )
    if (!response.ok) {
      throw new Error(`Revenue breakdown CSV failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminCheckoutFunnel(days = 30): Promise<AdminCheckoutFunnel> {
    const qs = new URLSearchParams({ days: String(days) })
    return this.request<AdminCheckoutFunnel>(`/admin/billing/checkout-funnel?${qs}`)
  }

  async getAdminCouponStudentPerformance(params?: {
    days?: number
    start?: string
    end?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminCouponStudentPerformance> {
    const qs = new URLSearchParams({ days: String(params?.days ?? 30) })
    if (params?.start) qs.set('start', params.start)
    if (params?.end) qs.set('end', params.end)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    return this.request<AdminCouponStudentPerformance>(
      `/admin/revenue/coupon-student-performance?${qs}`,
    )
  }

  async getAdminSharePortfolio(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    portfolio?: string
    resume_id?: string
    include_internal?: boolean
  }): Promise<AdminSharePortfolioResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.portfolio) qs.set('portfolio', params.portfolio)
    if (params?.resume_id) qs.set('resume_id', params.resume_id)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSharePortfolioResponse>(
      `/admin/analytics/share-portfolio${suffix}`,
    )
  }

  async getAdminSharePortfolioResume(
    resumeId: string,
    params?: {
      days?: number
      start_date?: string
      end_date?: string
      plan?: string
      include_internal?: boolean
    },
  ): Promise<AdminSharePortfolioResumeResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSharePortfolioResumeResponse>(
      `/admin/analytics/share-portfolio/resumes/${encodeURIComponent(resumeId)}${suffix}`,
    )
  }

  async getAdminSharePortfolioPortfolio(
    username: string,
    params?: {
      days?: number
      start_date?: string
      end_date?: string
      plan?: string
      include_internal?: boolean
    },
  ): Promise<AdminSharePortfolioPortfolioResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSharePortfolioPortfolioResponse>(
      `/admin/analytics/share-portfolio/portfolios/${encodeURIComponent(username)}${suffix}`,
    )
  }

  async getAdminIntegrations(params?: {
    days?: number
    start_date?: string
    end_date?: string
    plan?: string
    provider?: AdminIntegrationProviderKey
    include_internal?: boolean
  }): Promise<AdminIntegrationsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start_date) qs.set('start_date', params.start_date)
    if (params?.end_date) qs.set('end_date', params.end_date)
    if (params?.plan) qs.set('plan', params.plan)
    if (params?.provider) qs.set('provider', params.provider)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminIntegrationsResponse>(
      `/admin/analytics/integrations${suffix}`,
    )
  }

  async getAdminSubscriptionAnalytics(params?: {
    days?: number
    start?: string
    end?: string
    signup_month?: string
    signup_from?: string
    signup_to?: string
    plan?: string
  }): Promise<AdminSubscriptionAnalyticsResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start) qs.set('start', params.start)
    if (params?.end) qs.set('end', params.end)
    if (params?.signup_month) qs.set('signup_month', params.signup_month)
    if (params?.signup_from) qs.set('signup_from', params.signup_from)
    if (params?.signup_to) qs.set('signup_to', params.signup_to)
    if (params?.plan) qs.set('plan', params.plan)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminSubscriptionAnalyticsResponse>(
      `/admin/subscriptions/analytics${suffix}`,
    )
  }

  async getAdminDunningRecovery(params?: {
    days?: number
    start?: string
    end?: string
    signup_month?: string
    signup_from?: string
    signup_to?: string
    plan?: string
    include_internal?: boolean
  }): Promise<AdminDunningRecoveryResponse> {
    const qs = new URLSearchParams()
    if (params?.days != null) qs.set('days', String(params.days))
    if (params?.start) qs.set('start', params.start)
    if (params?.end) qs.set('end', params.end)
    if (params?.signup_month) qs.set('signup_month', params.signup_month)
    if (params?.signup_from) qs.set('signup_from', params.signup_from)
    if (params?.signup_to) qs.set('signup_to', params.signup_to)
    if (params?.plan) qs.set('plan', params.plan)
    applyCohortQuery(qs, params?.include_internal)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminDunningRecoveryResponse>(
      `/admin/billing/dunning-recovery${suffix}`,
    )
  }

  async getAdminEmailHealth(days = 30): Promise<AdminEmailHealthResponse> {
    return this.request<AdminEmailHealthResponse>(
      `/admin/email/health?days=${encodeURIComponent(String(days))}`,
    )
  }

  async getAdminSyntheticChecks(): Promise<AdminSyntheticChecksResponse> {
    return this.request<AdminSyntheticChecksResponse>('/admin/synthetic-checks')
  }

  async getAdminCredentialHealth(): Promise<AdminCredentialHealthResponse> {
    return this.request<AdminCredentialHealthResponse>('/admin/credentials/health')
  }


  async getAdminBillingWebhooks(params?: {
    status?: string
    event_type?: string
    acknowledged?: boolean
    received_after?: string
    received_before?: string
    dead_letter?: boolean
    q?: string
    limit?: number
    offset?: number
  }): Promise<AdminBillingWebhookList> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.event_type) qs.set('event_type', params.event_type)
    if (params?.acknowledged != null) qs.set('acknowledged', String(params.acknowledged))
    if (params?.received_after) qs.set('received_after', params.received_after)
    if (params?.received_before) qs.set('received_before', params.received_before)
    if (params?.dead_letter != null) qs.set('dead_letter', String(params.dead_letter))
    if (params?.q) qs.set('q', params.q)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminBillingWebhookList>(`/admin/billing/webhooks${suffix}`)
  }

  async replayAdminWebhook(id: string, reason: string, confirmed = true): Promise<{
    status: string
    replayed: boolean
    message: string
    event: AdminBillingWebhookMutation
  }> {
    return this.request<{
      status: string
      replayed: boolean
      message: string
      event: AdminBillingWebhookMutation
    }>(`/admin/billing/webhooks/${encodeURIComponent(id)}/replay`, {
      method: 'POST',
      body: JSON.stringify({ reason, confirm: confirmed }),
    })
  }

  async getAdminBillingReconciliation(params?: {
    received_after?: string
    received_before?: string
    limit?: number
    offset?: number
  }): Promise<AdminBillingReconciliationList> {
    const qs = new URLSearchParams()
    if (params?.received_after) qs.set('received_after', params.received_after)
    if (params?.received_before) qs.set('received_before', params.received_before)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminBillingReconciliationList>(`/admin/billing/reconciliation${suffix}`)
  }

  async acknowledgeAdminReconciliation(id: string, reason: string): Promise<AdminBillingWebhookMutation> {
    return this.request<AdminBillingWebhookMutation>(
      `/admin/billing/reconciliation/${encodeURIComponent(id)}/acknowledge`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async replayAdminReconciliation(id: string, reason: string, confirmed = true): Promise<{
    status: string
    replayed: boolean
    message: string
    event: AdminBillingWebhookMutation
  }> {
    return this.request<{
      status: string
      replayed: boolean
      message: string
      event: AdminBillingWebhookMutation
    }>(`/admin/billing/reconciliation/${encodeURIComponent(id)}/replay`, {
      method: 'POST',
      body: JSON.stringify({ reason, confirm: confirmed }),
    })
  }

  async acknowledgeAdminWebhook(id: string, note: string): Promise<AdminBillingWebhookMutation> {
    return this.request<AdminBillingWebhookMutation>(
      `/admin/billing/webhooks/${encodeURIComponent(id)}/acknowledge`,
      { method: 'POST', body: JSON.stringify({ note }) },
    )
  }

  async reconcileAdminWebhook(id: string, note?: string): Promise<{
    status: string
    message: string
    event: AdminBillingWebhookMutation
  }> {
    return this.request<{ status: string; message: string; event: AdminBillingWebhookMutation }>(
      `/admin/billing/webhooks/${encodeURIComponent(id)}/reconcile`, {
      method: 'POST',
      body: JSON.stringify({ note: note || undefined }),
    })
  }

  async getAdminRefundRequests(params?: {
    status?: string
    limit?: number
    offset?: number
  }): Promise<AdminRefundList> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminRefundList>(`/admin/billing/refunds${suffix}`)
  }

  async createAdminRefundRequest(body: {
    payment_id?: string
    provider_payment_id?: string
    request_kind?: 'refund' | 'goodwill'
    amount?: number | null
    provider_item_id?: string | null
    tax_inclusive?: boolean
    reason: string
    evidence?: string | null
  }): Promise<AdminRefundRequest> {
    return this.request<AdminRefundRequest>('/admin/billing/refunds', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async decideAdminRefund(id: string, decision: 'approve' | 'reject', note: string): Promise<AdminRefundRequest> {
    return this.request<AdminRefundRequest>(
      `/admin/billing/refunds/${encodeURIComponent(id)}/${decision}`,
      { method: 'POST', body: JSON.stringify({ note }) },
    )
  }

  async executeAdminRefund(id: string, note?: string): Promise<AdminRefundRequest> {
    return this.request<AdminRefundRequest>(
      `/admin/billing/refunds/${encodeURIComponent(id)}/execute`,
      { method: 'POST', body: JSON.stringify({ note: note || undefined }) },
    )
  }

  async reconcileAdminRefund(id: string, note?: string): Promise<AdminRefundRequest> {
    return this.request<AdminRefundRequest>(
      `/admin/billing/refunds/${encodeURIComponent(id)}/reconcile`,
      { method: 'POST', body: JSON.stringify({ note: note || undefined }) },
    )
  }

  async getAdminApprovals(params?: {
    status?: AdminApprovalStatus | 'all'
    request_type?: AdminApprovalRequestType
    limit?: number
    offset?: number
  }): Promise<AdminApprovalList> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.request_type) qs.set('request_type', params.request_type)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminApprovalList>(`/admin/approvals${suffix}`)
  }

  async createAdminApproval(body: {
    request_type: Extract<
      AdminApprovalRequestType,
      'role_escalation' | 'bulk_entitlement_change' | 'impersonation'
    >
    payload: Record<string, unknown>
    reason: string
    expires_in_hours?: number
  }): Promise<AdminApproval> {
    return this.request<AdminApproval>('/admin/approvals', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async approveAdminApproval(id: string, note: string): Promise<AdminApproval> {
    return this.request<AdminApproval>(
      `/admin/approvals/${encodeURIComponent(id)}/approve`,
      { method: 'POST', body: JSON.stringify({ note }) },
    )
  }

  async rejectAdminApproval(id: string, note: string): Promise<AdminApproval> {
    return this.request<AdminApproval>(
      `/admin/approvals/${encodeURIComponent(id)}/reject`,
      { method: 'POST', body: JSON.stringify({ note }) },
    )
  }

  async cancelAdminApproval(id: string, reason: string): Promise<AdminApproval> {
    return this.request<AdminApproval>(
      `/admin/approvals/${encodeURIComponent(id)}/cancel`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async executeAdminApproval(id: string, note?: string): Promise<AdminApproval> {
    return this.request<AdminApproval>(
      `/admin/approvals/${encodeURIComponent(id)}/execute`,
      { method: 'POST', body: JSON.stringify({ note: note || undefined }) },
    )
  }

  async requestAdminViewAs(body: {
    target_user_id: string
    reason: string
    expires_in_minutes?: number
  }): Promise<AdminViewAsRequestResult> {
    return this.request<AdminViewAsRequestResult>('/admin/view-as/requests', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminAbuseQueue(params?: {
    status?: AdminAbuseStatus | 'all'
    severity?: AdminAbuseSeverity
    signal_type?: AdminAbuseSignalType
    assigned_to?: string
    limit?: number
    offset?: number
  }): Promise<AdminAbuseQueueList> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.severity) qs.set('severity', params.severity)
    if (params?.signal_type) qs.set('signal_type', params.signal_type)
    if (params?.assigned_to) qs.set('assigned_to', params.assigned_to)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAbuseQueueList>(`/admin/abuse/queue${suffix}`)
  }

  async scanAdminAbuseQueue(body: {
    window_days?: 7 | 30 | 90
    reason: string
    confirm: boolean
  }): Promise<AdminAbuseScanResponse> {
    return this.request<AdminAbuseScanResponse>('/admin/abuse/queue/scan', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async startAdminViewAsSession(body: {
    approval_id: string
    note?: string
  }): Promise<AdminViewAsStartResult> {
    return this.request<AdminViewAsStartResult>('/admin/view-as/sessions', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminViewAsSnapshot(
    sessionId: string,
    token: string,
    params?: { timelineLimit?: number; timelineOffset?: number },
  ): Promise<AdminViewAsSnapshot> {
    const query = new URLSearchParams()
    if (params?.timelineLimit != null) query.set('timeline_limit', String(params.timelineLimit))
    if (params?.timelineOffset != null) query.set('timeline_offset', String(params.timelineOffset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminViewAsSnapshot>(
      `/admin/view-as/sessions/${encodeURIComponent(sessionId)}${suffix}`,
      { headers: { 'X-View-As-Token': token } },
    )
  }

  async endAdminViewAsSession(sessionId: string, reason: string): Promise<AdminViewAsSession> {
    return this.request<AdminViewAsSession>(
      `/admin/view-as/sessions/${encodeURIComponent(sessionId)}/end`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async getAdminViewAsSessions(): Promise<AdminViewAsSessionList> {
    return this.request<AdminViewAsSessionList>('/admin/view-as/sessions')
  }

  async assignAdminAbuseItem(
    id: string,
    body: { assignee_id: string | null; reason: string; confirm: boolean },
  ): Promise<AdminAbuseQueueItem> {
    return this.request<AdminAbuseQueueItem>(
      `/admin/abuse/queue/${encodeURIComponent(id)}/assign`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async decideAdminAbuseItem(
    id: string,
    body: {
      decision: AdminAbuseDecision
      action?: AdminAbuseEnforcementAction
      reason: string
      confirm: boolean
      approval_id?: string
      note?: string
    },
  ): Promise<AdminAbuseDecisionResponse> {
    return this.request<AdminAbuseDecisionResponse>(
      `/admin/abuse/queue/${encodeURIComponent(id)}/decision`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async bulkUpdateAdminEntitlements(body: {
    approval_id: string
    changes: AdminBulkEntitlementChange[]
    note?: string
  }): Promise<{ approval: AdminApproval; entitlements: AdminEntitlementsState }> {
    return this.request<{ approval: AdminApproval; entitlements: AdminEntitlementsState }>(
      '/admin/entitlements/bulk',
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async getAdminUser360(
    id: string,
    params?: { timelineLimit?: number; timelineOffset?: number },
  ): Promise<AdminUser360> {
    const query = new URLSearchParams()
    if (params?.timelineLimit != null) query.set('timeline_limit', String(params.timelineLimit))
    if (params?.timelineOffset != null) query.set('timeline_offset', String(params.timelineOffset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminUser360>(`/admin/users/${encodeURIComponent(id)}/360${suffix}`)
  }

  async createFeedback(body: FeedbackCreateInput): Promise<FeedbackCreateResponse> {
    return this.request<FeedbackCreateResponse>('/feedback', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getAdminFeedback(params?: AdminFeedbackFilters): Promise<AdminFeedbackListResponse> {
    const query = buildAdminFeedbackQuery(params ?? {}, {
      limit: params?.limit ?? 25,
      offset: params?.offset ?? 0,
    })
    const suffix = query ? `?${query}` : ''
    return this.request<AdminFeedbackListResponse>(`/admin/feedback${suffix}`)
  }

  async getAdminFeedbackItem(id: string): Promise<AdminFeedbackItem> {
    return this.request<AdminFeedbackItem>(`/admin/feedback/${encodeURIComponent(id)}`)
  }

  async updateAdminFeedback(
    id: string,
    body: AdminFeedbackUpdateInput,
  ): Promise<AdminFeedbackItem> {
    return this.request<AdminFeedbackItem>(`/admin/feedback/${encodeURIComponent(id)}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    })
  }

  async downloadAdminFeedbackCsv(params?: AdminFeedbackFilters): Promise<Blob> {
    const query = buildAdminFeedbackQuery(params ?? {})
    const suffix = query ? `?${query}` : ''
    const res = await this.authedFetch(`${API_BASE}/admin/feedback/export.csv${suffix}`, {
      cache: 'no-store',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.blob()
  }

  async getAdminUserNotes(
    id: string,
    params?: {
      tag?: string
      authorUserId?: string
      visibility?: AdminUserNoteVisibility
      includeDeleted?: boolean
      limit?: number
      offset?: number
    },
  ): Promise<AdminUserNotesResponse> {
    const query = new URLSearchParams()
    if (params?.tag) query.set('tag', params.tag)
    if (params?.authorUserId) query.set('author_user_id', params.authorUserId)
    if (params?.visibility) query.set('visibility', params.visibility)
    if (params?.includeDeleted) query.set('include_deleted', 'true')
    if (params?.limit != null) query.set('limit', String(params.limit))
    if (params?.offset != null) query.set('offset', String(params.offset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminUserNotesResponse>(
      `/admin/users/${encodeURIComponent(id)}/notes${suffix}`,
    )
  }

  async createAdminUserNote(
    id: string,
    body: {
      body: string
      tags?: string[]
      visibility?: AdminUserNoteVisibility
      reason: string
    },
  ): Promise<AdminUserNote> {
    return this.request<AdminUserNote>(`/admin/users/${encodeURIComponent(id)}/notes`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async updateAdminUserNote(
    id: string,
    noteId: string,
    body: {
      expected_version: number
      body?: string
      tags?: string[]
      visibility?: AdminUserNoteVisibility
      reason: string
      confirm: true
    },
  ): Promise<AdminUserNote> {
    return this.request<AdminUserNote>(
      `/admin/users/${encodeURIComponent(id)}/notes/${encodeURIComponent(noteId)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async deleteAdminUserNote(
    id: string,
    noteId: string,
    body: { expected_version: number; reason: string; confirm: true },
  ): Promise<AdminUserNote> {
    return this.request<AdminUserNote>(
      `/admin/users/${encodeURIComponent(id)}/notes/${encodeURIComponent(noteId)}`,
      { method: 'DELETE', body: JSON.stringify(body) },
    )
  }

  async getAdminUserTags(
    id: string,
    params?: { includeRemoved?: boolean },
  ): Promise<AdminUserTagsResponse> {
    const query = new URLSearchParams()
    if (params?.includeRemoved) query.set('include_removed', 'true')
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminUserTagsResponse>(
      `/admin/users/${encodeURIComponent(id)}/tags${suffix}`,
    )
  }

  async createAdminUserTag(
    id: string,
    body: { tag: string; reason: string },
  ): Promise<AdminUserTag> {
    return this.request<AdminUserTag>(`/admin/users/${encodeURIComponent(id)}/tags`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async removeAdminUserTag(
    id: string,
    tagId: string,
    body: { reason: string; confirm: true },
  ): Promise<AdminUserTag> {
    return this.request<AdminUserTag>(
      `/admin/users/${encodeURIComponent(id)}/tags/${encodeURIComponent(tagId)}`,
      { method: 'DELETE', body: JSON.stringify(body) },
    )
  }

  async getAdminUserSupportTimeline(
    id: string,
    params?: {
      kind?: AdminUserSupportTimelineKind[]
      limit?: number
      offset?: number
    },
  ): Promise<AdminUserSupportTimeline> {
    const query = new URLSearchParams()
    for (const kind of params?.kind ?? []) query.append('kind', kind)
    if (params?.limit != null) query.set('limit', String(params.limit))
    if (params?.offset != null) query.set('offset', String(params.offset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminUserSupportTimeline>(
      `/admin/users/${encodeURIComponent(id)}/support-timeline${suffix}`,
    )
  }

  async revealAdminUserPii(
    id: string,
    field: 'email' | 'name',
    reason: string,
  ): Promise<{ field: 'email' | 'name'; value: string | null }> {
    return this.request<{ field: 'email' | 'name'; value: string | null }>(
      `/admin/users/${encodeURIComponent(id)}/reveal-pii`,
      { method: 'POST', body: JSON.stringify({ field, reason }) },
    )
  }

  async changeAdminUserPlan(
    id: string,
    body: { plan: string; status: string; reason: string },
  ): Promise<{ subscription_plan: string; subscription_status: string }> {
    return this.request<{ subscription_plan: string; subscription_status: string }>(
      `/admin/users/${encodeURIComponent(id)}/plan`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async resetAdminUserTrial(id: string, reason: string): Promise<{ trial_used: boolean; device_trials_reset: number }> {
    return this.request<{ trial_used: boolean; device_trials_reset: number }>(
      `/admin/users/${encodeURIComponent(id)}/trial/reset`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async resendAdminVerificationEmail(id: string, reason: string): Promise<AdminSupportActionResult> {
    return this.request<AdminSupportActionResult>(
      `/admin/users/${encodeURIComponent(id)}/support/resend-verification`,
      { method: 'POST', body: JSON.stringify({ reason, confirm: true }) },
    )
  }

  async sendAdminPasswordReset(id: string, reason: string): Promise<AdminSupportActionResult> {
    return this.request<AdminSupportActionResult>(
      `/admin/users/${encodeURIComponent(id)}/support/password-reset`,
      { method: 'POST', body: JSON.stringify({ reason, confirm: true }) },
    )
  }

  async searchAdminReceipts(params: AdminReceiptSearchParams): Promise<AdminReceiptSearchResult> {
    const qs = new URLSearchParams()
    if (params.payment_id) qs.set('payment_id', params.payment_id)
    if (params.subscription_id) qs.set('subscription_id', params.subscription_id)
    if (params.user_id) qs.set('user_id', params.user_id)
    if (params.email_hash) qs.set('email_hash', params.email_hash)
    if (params.limit != null) qs.set('limit', String(params.limit))
    return this.request<AdminReceiptSearchResult>(
      `/admin/receipts/search${qs.toString() ? `?${qs.toString()}` : ''}`,
    )
  }

  async getAdminPaymentReceipt(id: string, paymentId: string): Promise<AdminPaymentReceipt> {
    return this.request<AdminPaymentReceipt>(
      `/admin/users/${encodeURIComponent(id)}/payments/${encodeURIComponent(paymentId)}/receipt`,
    )
  }

  async resendAdminPaymentReceipt(
    id: string,
    paymentId: string,
    reason: string,
    idempotencyKey?: string,
  ): Promise<AdminSupportActionResult> {
    return this.request<AdminSupportActionResult>(
      `/admin/users/${encodeURIComponent(id)}/support/resend-receipt`,
      {
        method: 'POST',
        body: JSON.stringify({
          payment_id: paymentId,
          reason,
          confirm: true,
          ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}),
        }),
      },
    )
  }

  async grantAdminUserFeature(
    id: string,
    body: { feature_key: string; reason: string },
  ): Promise<AdminUserActionEffective> {
    return this.request<AdminUserActionEffective>(
      `/admin/users/${encodeURIComponent(id)}/features/grant`,
      { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) },
    )
  }

  async revokeAdminUserFeature(
    id: string,
    body: { feature_key: string; reason: string },
  ): Promise<AdminUserActionEffective> {
    return this.request<AdminUserActionEffective>(
      `/admin/users/${encodeURIComponent(id)}/features/revoke`,
      { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) },
    )
  }

  async extendAdminUserTrial(
    id: string,
    body: { days: number; reason: string },
  ): Promise<AdminUserTrialActionResult> {
    return this.request<AdminUserTrialActionResult>(
      `/admin/users/${encodeURIComponent(id)}/trial/extend`,
      { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) },
    )
  }

  async setAdminUserTrialEligibility(
    id: string,
    body: { eligible: boolean; reason: string },
  ): Promise<AdminUserTrialActionResult> {
    return this.request<AdminUserTrialActionResult>(
      `/admin/users/${encodeURIComponent(id)}/trial/eligibility`,
      { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) },
    )
  }

  async resetAdminUserQuota(
    id: string,
    body: { reason: string; dimension?: 'compilations' | 'optimizations' | 'ai_assists' },
  ): Promise<{
    dimensions: string[]
    deleted_keys: number
    results: Array<{
      dimension: string
      window: 'day' | 'month'
      period: string
      limit: number | null
      before_used: number
      after_used: number
      deleted: number
    }>
    quota: AdminUserQuotaSnapshot
  }> {
    return this.request(
      `/admin/users/${encodeURIComponent(id)}/quota/reset`,
      { method: 'POST', body: JSON.stringify({ ...body, confirm: true }) },
    )
  }

  async revokeAdminUserSessions(id: string, reason: string): Promise<{ revoked_sessions: number }> {
    return this.request<{ revoked_sessions: number }>(
      `/admin/users/${encodeURIComponent(id)}/sessions/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async revokeAdminUserPasskeys(id: string, reason: string): Promise<{ revoked_passkeys: number }> {
    return this.request<{ revoked_passkeys: number }>(
      `/admin/users/${encodeURIComponent(id)}/passkeys/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async revokeAdminUserApiKeys(
    id: string,
    body: { reason: string; scope: 'byok' | 'developer' | 'all' },
  ): Promise<{ revoked_byok_keys: number; revoked_developer_keys: number }> {
    return this.request<{ revoked_byok_keys: number; revoked_developer_keys: number }>(
      `/admin/users/${encodeURIComponent(id)}/api-keys/revoke`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async revokeAdminUserSession(
    id: string,
    sessionId: string,
    reason: string,
  ): Promise<AdminCredentialRevokeResponse> {
    return this.request<AdminCredentialRevokeResponse>(
      `/admin/users/${encodeURIComponent(id)}/sessions/${encodeURIComponent(sessionId)}/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async revokeAdminUserPasskey(
    id: string,
    passkeyId: string,
    reason: string,
  ): Promise<AdminCredentialRevokeResponse> {
    return this.request<AdminCredentialRevokeResponse>(
      `/admin/users/${encodeURIComponent(id)}/passkeys/${encodeURIComponent(passkeyId)}/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async revokeAdminUserByokKey(
    id: string,
    keyId: string,
    reason: string,
  ): Promise<AdminCredentialRevokeResponse> {
    return this.request<AdminCredentialRevokeResponse>(
      `/admin/users/${encodeURIComponent(id)}/byok-keys/${encodeURIComponent(keyId)}/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async revokeAdminUserDeveloperKey(
    id: string,
    keyId: string,
    reason: string,
  ): Promise<AdminCredentialRevokeResponse> {
    return this.request<AdminCredentialRevokeResponse>(
      `/admin/users/${encodeURIComponent(id)}/developer-keys/${encodeURIComponent(keyId)}/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async getAdminAudit(params?: {
    actor_user_id?: string
    action?: string
    target_type?: string
    target_id?: string
    created_after?: string
    created_before?: string
    limit?: number
    cursor?: string
  }): Promise<AdminAuditList> {
    const qs = new URLSearchParams()
    for (const key of ['actor_user_id', 'action', 'target_type', 'target_id', 'created_after', 'created_before'] as const) {
      const value = params?.[key]
      if (value) qs.set(key, value)
    }
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.cursor) qs.set('cursor', params.cursor)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminAuditList>(`/admin/audit${suffix}`)
  }

  async getAdminExports(): Promise<AdminExportsResponse> {
    return this.request<AdminExportsResponse>('/admin/exports')
  }

  async getAdminExportHistory(limit = 25): Promise<{ items: AdminExportHistoryItem[]; schema_version: string }> {
    return this.request<{ items: AdminExportHistoryItem[]; schema_version: string }>(
      `/admin/exports/history?limit=${encodeURIComponent(String(limit))}`,
    )
  }

  async createAdminExport(body: AdminExportCreateRequest): Promise<AdminExportCreateResponse> {
    return this.request<AdminExportCreateResponse>('/admin/exports', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async downloadAdminExportStream(params: AdminExportCreateRequest): Promise<Blob> {
    const qs = new URLSearchParams()
    qs.set('report', params.report)
    qs.set('format', params.format)
    if (params.days != null) qs.set('days', String(params.days))
    for (const key of ['start_date', 'end_date', 'plan', 'compiler', 'status', 'role', 'action', 'target_type'] as const) {
      const value = params[key]
      if (value) qs.set(key, value)
    }
    const response = await this.authedFetch(`${API_BASE}/admin/exports/stream?${qs.toString()}`)
    if (!response.ok) {
      throw new Error(`Admin export failed (${response.status})`)
    }
    return response.blob()
  }

  async downloadAdminExportToken(token: string): Promise<Blob> {
    const response = await this.authedFetch(
      `${API_BASE}/admin/exports/download?token=${encodeURIComponent(token)}`,
    )
    if (!response.ok) {
      throw new Error(`Admin export download failed (${response.status})`)
    }
    return response.blob()
  }

  async getAdminExportDigest(): Promise<AdminExportDigestResponse> {
    return this.request<AdminExportDigestResponse>('/admin/exports/digest')
  }

  async updateAdminExportDigest(body: AdminExportDigestUpdateRequest): Promise<AdminExportDigestConfig> {
    return this.request<AdminExportDigestConfig>('/admin/exports/digest', {
      method: 'PUT',
      body: JSON.stringify(body),
    })
  }

  async dryRunAdminExportDigest(body: {
    enabled?: boolean
    frequency: AdminDigestFrequency
    recipient_user_ids: string[]
    report: Exclude<AdminExportReport, 'audit'>
    format: AdminDigestFormat
    days?: number
    plan?: string
    compiler?: string
    status?: string
    role?: string
  }): Promise<AdminExportDigestDryRunResponse> {
    return this.request<AdminExportDigestDryRunResponse>('/admin/exports/digest/dry-run', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  /** Read-only history for feature flags, kill-switches and entitlement cells. */
  async getAdminChangeHistory(params?: {    key?: string
    target_id?: string
    actor_user_id?: string
    action?: string
    created_after?: string
    created_before?: string
    limit?: number
    cursor?: string
  }): Promise<AdminChangeHistoryList> {
    const qs = new URLSearchParams()
    for (const key of ['key', 'target_id', 'actor_user_id', 'action', 'created_after', 'created_before'] as const) {
      const value = params?.[key]
      if (value) qs.set(key, value)
    }
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.cursor) qs.set('cursor', params.cursor)
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<AdminChangeHistoryList>(`/admin/change-history${suffix}`)
  }

  // ---------------------------------------------------------------- //
  //  GDPR data-subject workflow                                      //
  // ---------------------------------------------------------------- //

  async getGdprPolicy(): Promise<GdprPolicy> {
    return this.request<GdprPolicy>('/account/gdpr/policy')
  }

  async getGdprRequests(limit = 50): Promise<GdprRequestList> {
    const suffix = limit ? `?limit=${encodeURIComponent(String(limit))}` : ''
    return this.request<GdprRequestList>(`/account/gdpr/requests${suffix}`)
  }

  async getGdprRequest(id: string): Promise<GdprRequestSummary> {
    return this.request<GdprRequestSummary>(
      `/account/gdpr/requests/${encodeURIComponent(id)}`,
    )
  }

  async requestGdprExport(): Promise<GdprExportResponse> {
    return this.request<GdprExportResponse>('/account/gdpr/exports', {
      method: 'POST',
    })
  }

  async requestGdprDeletion(body: {
    confirmation: string
    reason?: string
  }): Promise<GdprDeletionResponse> {
    return this.request<GdprDeletionResponse>('/account/gdpr/deletion', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async previewGdprDeletion(): Promise<GdprDeletionPreview> {
    return this.request<GdprDeletionPreview>('/account/gdpr/deletion/preview', {
      method: 'POST',
    })
  }

  async cancelGdprDeletion(id: string): Promise<GdprRequestSummary> {
    return this.request<GdprRequestSummary>(
      `/account/gdpr/deletion/${encodeURIComponent(id)}/cancel`,
      { method: 'POST' },
    )
  }

  async downloadGdprExport(id: string, token: string): Promise<Blob> {
    const response = await this.authedFetch(
      `${API_BASE}/account/gdpr/exports/${encodeURIComponent(id)}/download`,
      { headers: { 'X-GDPR-Export-Token': token } },
    )
    if (!response.ok) {
      const bodyText = await response.text().catch(() => '')
      throw new Error(`HTTP ${response.status}: ${parseApiErrorMessage(bodyText, response.statusText)}`)
    }
    return response.blob()
  }

  async getAdminGdprRequests(params?: {
    status?: GdprRequestStatus
    request_type?: GdprRequestType
    limit?: number
    offset?: number
  }): Promise<GdprRequestList> {
    const qs = new URLSearchParams()
    if (params?.status) qs.set('status', params.status)
    if (params?.request_type) qs.set('request_type', params.request_type)
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<GdprRequestList>(`/admin/gdpr/requests${suffix}`)
  }

  async reviewAdminGdprRequest(
    id: string,
    body: { decision: 'approved' | 'rejected'; note: string },
  ): Promise<GdprRequestSummary> {
    return this.request<GdprRequestSummary>(
      `/admin/gdpr/requests/${encodeURIComponent(id)}/review`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async executeAdminGdprDeletion(
    id: string,
    note?: string,
  ): Promise<GdprRequestSummary> {
    return this.request<GdprRequestSummary>(
      `/admin/gdpr/requests/${encodeURIComponent(id)}/execute`,
      {
        method: 'POST',
        body: JSON.stringify({ note: note || null }),
      },
    )
  }

  // ---------------------------------------------------------------- //
  //  Counsel-only legal cases, holds and case exports (#2142)        //
  // ---------------------------------------------------------------- //

  async listLegalCases(params?: { limit?: number; offset?: number }): Promise<LegalCaseList> {
    const qs = new URLSearchParams()
    if (params?.limit != null) qs.set('limit', String(params.limit))
    if (params?.offset != null) qs.set('offset', String(params.offset))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<LegalCaseList>(`/legal/cases${suffix}`)
  }

  async createLegalCase(body: {
    case_number: string
    title: string
    description?: string | null
  }): Promise<LegalCase> {
    return this.request<LegalCase>('/legal/cases', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getLegalCase(id: string): Promise<LegalCaseDetail> {
    return this.request<LegalCaseDetail>(`/legal/cases/${encodeURIComponent(id)}`)
  }

  async placeLegalHold(
    caseId: string,
    body: { scope_type: LegalScopeType; scope_id: string; reason: string },
  ): Promise<LegalHold> {
    return this.request<LegalHold>(`/legal/cases/${encodeURIComponent(caseId)}/holds`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async releaseLegalHold(holdId: string, reason: string): Promise<LegalHold> {
    return this.request<LegalHold>(`/legal/holds/${encodeURIComponent(holdId)}/release`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    })
  }

  async createLegalCaseExport(
    caseId: string,
    reason: string,
  ): Promise<LegalCaseExportIssueResponse> {
    return this.request<LegalCaseExportIssueResponse>(
      `/legal/cases/${encodeURIComponent(caseId)}/exports`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async revokeLegalCaseExport(exportId: string, reason: string): Promise<LegalCaseExport> {
    return this.request<LegalCaseExport>(
      `/legal/case-exports/${encodeURIComponent(exportId)}/revoke`,
      { method: 'POST', body: JSON.stringify({ reason }) },
    )
  }

  async downloadLegalCaseExport(
    exportId: string,
    token: string,
  ): Promise<{ blob: Blob; payloadSha256: string | null; bundleSha256: string | null }> {
    const response = await this.authedFetch(
      `${API_BASE}/legal/case-exports/${encodeURIComponent(exportId)}/download`,
      { headers: { 'X-Legal-Export-Token': token } },
    )
    if (!response.ok) {
      const bodyText = await response.text().catch(() => '')
      throw new Error(`HTTP ${response.status}: ${parseApiErrorMessage(bodyText, response.statusText)}`)
    }
    return {
      blob: await response.blob(),
      payloadSha256: response.headers.get('X-Legal-Export-Payload-SHA256'),
      bundleSha256: response.headers.get('X-Legal-Export-SHA256'),
    }
  }

  // ---------------------------------------------------------------- //
  //  Job Application Tracker                                          //
  // ---------------------------------------------------------------- //

  async createApplication(body: CreateApplicationRequest): Promise<JobApplication> {
    return this.request<JobApplication>('/tracker/applications', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async listApplications(statusFilter?: string): Promise<TrackerListResponse> {
    const params = statusFilter ? `?status=${encodeURIComponent(statusFilter)}` : ''
    return this.request<TrackerListResponse>(`/tracker/applications${params}`)
  }

  async getApplication(id: string): Promise<JobApplication> {
    return this.request<JobApplication>(`/tracker/applications/${encodeURIComponent(id)}`)
  }

  async getTrackerOutcomeCapabilities(): Promise<TrackerOutcomeCapabilities> {
    return this.request<TrackerOutcomeCapabilities>('/tracker/outcomes/capabilities')
  }

  async getApplicationOutcomes(id: string): Promise<ApplicationOutcomesResponse> {
    return this.request<ApplicationOutcomesResponse>(
      `/tracker/applications/${encodeURIComponent(id)}/outcomes`,
    )
  }

  async recordCandidateOutcome(
    id: string,
    body: CandidateOutcomeRecordRequest,
  ): Promise<CandidateOutcomeRecordResponse> {
    return this.request<CandidateOutcomeRecordResponse>(
      `/tracker/applications/${encodeURIComponent(id)}/outcomes`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async deleteCandidateOutcome(id: string, eventId: string): Promise<void> {
    return this.request<void>(
      `/tracker/applications/${encodeURIComponent(id)}/outcomes/${encodeURIComponent(eventId)}`,
      { method: 'DELETE' },
    )
  }

  async updateCandidateSignal(
    id: string,
    body: CandidateSignalUpdateRequest,
  ): Promise<ApplicationCandidateSignal> {
    return this.request<ApplicationCandidateSignal>(
      `/tracker/applications/${encodeURIComponent(id)}/candidate-signal`,
      { method: 'PUT', body: JSON.stringify(body) },
    )
  }

  /**
   * Public signal page fetch. Intentionally unauthenticated, no-store, and
   * free of business analytics/capture or credential headers.
   */
  async getPublicApplicationSignal(token: string): Promise<PublicApplicationSignalResponse> {
    const res = await fetch(
      `${API_BASE}/application-signal/${encodeURIComponent(token)}`,
      { method: 'GET', cache: 'no-store' },
    )
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.json() as Promise<PublicApplicationSignalResponse>
  }

  async updateApplication(id: string, body: Partial<CreateApplicationRequest>): Promise<JobApplication> {
    return this.request<JobApplication>(`/tracker/applications/${encodeURIComponent(id)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    })
  }

  async deleteApplication(id: string): Promise<void> {
    const res = await this.authedFetch(`${API_BASE}/tracker/applications/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
  }

  async updateApplicationStatus(id: string, status: string): Promise<JobApplication> {
    return this.request<JobApplication>(`/tracker/applications/${encodeURIComponent(id)}/status`, {
      method: 'PATCH',
      body: JSON.stringify({ status }),
    })
  }

  async getTrackerStats(): Promise<TrackerStats> {
    return this.request<TrackerStats>('/tracker/stats')
  }

  async listStaleApplications(days = 14): Promise<StaleApplication[]> {
    return this.request<StaleApplication[]>(`/tracker/stale-applications?days=${encodeURIComponent(days)}`)
  }

  async getStaleApplications(days = 14): Promise<StaleApplication[]> {
    return this.listStaleApplications(days)
  }

  async createOutreachDraft(body: OutreachDraftRequest): Promise<OutreachDraftResponse> {
    return this.request<OutreachDraftResponse>('/outreach/drafts', { method: 'POST', body: JSON.stringify(body) })
  }

  async parseTrackerEmailStatus(body: EmailStatusParseRequest): Promise<EmailStatusParseResponse> {
    return this.request<EmailStatusParseResponse>('/tracker/email-status/parse', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async createSavedJob(body: SavedJobCreateRequest): Promise<SavedJob> {
    return this.request<SavedJob>('/tracker/saved-jobs', { method: 'POST', body: JSON.stringify(body) })
  }

  async listSavedJobs(): Promise<SavedJob[]> {
    return this.request<SavedJob[]>('/tracker/saved-jobs')
  }

  async updateSavedJob(id: string, body: SavedJobUpdateRequest): Promise<SavedJob> {
    return this.request<SavedJob>(`/tracker/saved-jobs/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(body) })
  }

  async deleteSavedJob(id: string): Promise<void> {
    return this.request<void>(`/tracker/saved-jobs/${encodeURIComponent(id)}`, { method: 'DELETE' })
  }

  async bulkDeleteSavedJobs(ids: string[]): Promise<void> {
    const params = new URLSearchParams()
    ids.forEach((id) => params.append('ids', id))
    return this.request<void>(`/tracker/saved-jobs?${params.toString()}`, { method: 'DELETE' })
  }

  async trackSavedJob(id: string, body: TrackSavedJobRequest = {}): Promise<TrackSavedJobResponse> {
    return this.request<TrackSavedJobResponse>(`/tracker/saved-jobs/${encodeURIComponent(id)}/track`, { method: 'POST', body: JSON.stringify(body) })
  }

  async createAlert(body: JobAlertCreateRequest): Promise<JobAlert> {
    return this.request<JobAlert>('/tracker/alerts', { method: 'POST', body: JSON.stringify(body) })
  }

  async listAlerts(): Promise<JobAlert[]> {
    return this.request<JobAlert[]>('/tracker/alerts')
  }

  async updateAlert(id: string, body: JobAlertUpdateRequest): Promise<JobAlert> {
    return this.request<JobAlert>(`/tracker/alerts/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(body) })
  }

  async deleteAlert(id: string): Promise<void> {
    return this.request<void>(`/tracker/alerts/${encodeURIComponent(id)}`, { method: 'DELETE' })
  }

  async createApplicationReminder(applicationId: string, body: ReminderCreateRequest): Promise<ApplicationReminder> {
    return this.request<ApplicationReminder>(`/tracker/applications/${encodeURIComponent(applicationId)}/reminders`, { method: 'POST', body: JSON.stringify(body) })
  }

  async listApplicationReminders(applicationId: string): Promise<ApplicationReminder[]> {
    return this.request<ApplicationReminder[]>(`/tracker/applications/${encodeURIComponent(applicationId)}/reminders`)
  }

  async createReminder(applicationId: string, body: ReminderCreateRequest): Promise<ApplicationReminder> {
    return this.createApplicationReminder(applicationId, body)
  }

  async listReminders(applicationId: string): Promise<ApplicationReminder[]> {
    return this.listApplicationReminders(applicationId)
  }

  async deleteApplicationReminder(applicationId: string, reminderId: string): Promise<void> {
    return this.request<void>(`/tracker/applications/${encodeURIComponent(applicationId)}/reminders/${encodeURIComponent(reminderId)}`, { method: 'DELETE' })
  }

  async updateApplicationReminder(applicationId: string, reminderId: string, body: ReminderCreateRequest): Promise<ApplicationReminder> {
    return this.request<ApplicationReminder>(`/tracker/applications/${encodeURIComponent(applicationId)}/reminders/${encodeURIComponent(reminderId)}`, { method: 'PUT', body: JSON.stringify(body) })
  }

  async deleteReminder(applicationId: string, reminderId: string): Promise<void> {
    return this.deleteApplicationReminder(applicationId, reminderId)
  }

  async updateReminder(applicationId: string, reminderId: string, body: ReminderCreateRequest): Promise<ApplicationReminder> {
    return this.updateApplicationReminder(applicationId, reminderId, body)
  }

  async createApplicationInterview(applicationId: string, body: InterviewCreateRequest): Promise<ApplicationInterview> {
    return this.request<ApplicationInterview>(`/tracker/applications/${encodeURIComponent(applicationId)}/interviews`, { method: 'POST', body: JSON.stringify(body) })
  }

  async listApplicationInterviews(applicationId: string): Promise<ApplicationInterview[]> {
    return this.request<ApplicationInterview[]>(`/tracker/applications/${encodeURIComponent(applicationId)}/interviews`)
  }

  async createInterview(applicationId: string, body: InterviewCreateRequest): Promise<ApplicationInterview> {
    return this.createApplicationInterview(applicationId, body)
  }

  async listInterviews(applicationId: string): Promise<ApplicationInterview[]> {
    return this.listApplicationInterviews(applicationId)
  }

  async updateApplicationInterview(applicationId: string, interviewId: string, body: InterviewUpdateRequest): Promise<ApplicationInterview> {
    return this.request<ApplicationInterview>(`/tracker/applications/${encodeURIComponent(applicationId)}/interviews/${encodeURIComponent(interviewId)}`, { method: 'PUT', body: JSON.stringify(body) })
  }

  async deleteApplicationInterview(applicationId: string, interviewId: string): Promise<void> {
    return this.request<void>(`/tracker/applications/${encodeURIComponent(applicationId)}/interviews/${encodeURIComponent(interviewId)}`, { method: 'DELETE' })
  }

  async updateInterview(applicationId: string, interviewId: string, body: InterviewUpdateRequest): Promise<ApplicationInterview> {
    return this.updateApplicationInterview(applicationId, interviewId, body)
  }

  async deleteInterview(applicationId: string, interviewId: string): Promise<void> {
    return this.deleteApplicationInterview(applicationId, interviewId)
  }

  async downloadApplicationInterviewIcs(applicationId: string, interviewId: string): Promise<Blob> {
    const res = await this.authedFetch(`${API_BASE}/tracker/applications/${encodeURIComponent(applicationId)}/interviews/${encodeURIComponent(interviewId)}.ics`)
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.blob()
  }

  async downloadInterviewIcs(applicationId: string, interviewId: string): Promise<Blob> {
    return this.downloadApplicationInterviewIcs(applicationId, interviewId)
  }

  async createTrackerCompany(body: TrackerCompanyCreateRequest): Promise<TrackerCompany> {
    return this.request<TrackerCompany>('/tracker/companies', { method: 'POST', body: JSON.stringify(body) })
  }

  async listTrackerCompanies(): Promise<TrackerCompany[]> {
    return this.request<TrackerCompany[]>('/tracker/companies')
  }

  async createCompany(body: TrackerCompanyCreateRequest): Promise<TrackerCompany> {
    return this.createTrackerCompany(body)
  }

  async listCompanies(): Promise<TrackerCompany[]> {
    return this.listTrackerCompanies()
  }

  async updateTrackerCompany(id: string, body: TrackerCompanyUpdateRequest): Promise<TrackerCompany> {
    return this.request<TrackerCompany>(`/tracker/companies/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(body) })
  }

  async updateCompany(id: string, body: TrackerCompanyUpdateRequest): Promise<TrackerCompany> {
    return this.updateTrackerCompany(id, body)
  }

  async deleteTrackerCompany(id: string): Promise<void> {
    return this.request<void>(`/tracker/companies/${encodeURIComponent(id)}`, { method: 'DELETE' })
  }

  async deleteCompany(id: string): Promise<void> {
    return this.deleteTrackerCompany(id)
  }

  async createTrackerContact(body: TrackerContactCreateRequest): Promise<TrackerContact> {
    return this.request<TrackerContact>('/tracker/contacts', { method: 'POST', body: JSON.stringify(body) })
  }

  async listTrackerContacts(): Promise<TrackerContact[]> {
    return this.request<TrackerContact[]>('/tracker/contacts')
  }

  async createContact(body: TrackerContactCreateRequest): Promise<TrackerContact> {
    return this.createTrackerContact(body)
  }

  async listContacts(): Promise<TrackerContact[]> {
    return this.listTrackerContacts()
  }

  async updateTrackerContact(id: string, body: TrackerContactUpdateRequest): Promise<TrackerContact> {
    return this.request<TrackerContact>(`/tracker/contacts/${encodeURIComponent(id)}`, { method: 'PUT', body: JSON.stringify(body) })
  }

  async updateContact(id: string, body: TrackerContactUpdateRequest): Promise<TrackerContact> {
    return this.updateTrackerContact(id, body)
  }

  async deleteTrackerContact(id: string): Promise<void> {
    return this.request<void>(`/tracker/contacts/${encodeURIComponent(id)}`, { method: 'DELETE' })
  }

  async deleteContact(id: string): Promise<void> {
    return this.deleteTrackerContact(id)
  }

  // ---------------------------------------------------------------- //
  //  Interview Prep                                                  //
  // ---------------------------------------------------------------- //

  async generateInterviewPrep(body: GenerateInterviewPrepRequest, accountContext?: AccountPreferenceRequestContext): Promise<GenerateInterviewPrepApiResponse> {
    return this.request<GenerateInterviewPrepApiResponse>('/interview-prep/generate', {
      method: 'POST',
      body: JSON.stringify(body),
    }, accountContext)
  }

  async getInterviewPrep(prepId: string): Promise<InterviewPrepResponse> {
    return this.request<InterviewPrepResponse>(`/interview-prep/${encodeURIComponent(prepId)}`)
  }

  async listInterviewPrep(resumeId: string, accountContext?: AccountPreferenceRequestContext): Promise<InterviewPrepResponse[]> {
    return this.request<InterviewPrepResponse[]>(`/resumes/${encodeURIComponent(resumeId)}/interview-prep`, {}, accountContext)
  }

  async deleteInterviewPrep(prepId: string, accountContext?: AccountPreferenceRequestContext): Promise<void> {
    const res = await this.authedFetch(`${API_BASE}/interview-prep/${encodeURIComponent(prepId)}`, {
      method: 'DELETE',
    }, accountContext)
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
  }

  async evaluateInterviewSimulation(
    prepId: string,
    body: EvaluateInterviewSimulationRequest,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<EvaluateInterviewSimulationResponse> {
    return this.request<EvaluateInterviewSimulationResponse>(
      `/interview-prep/${encodeURIComponent(prepId)}/simulate`,
      { method: 'POST', body: JSON.stringify(body) },
      accountContext,
    )
  }

  // ---------------------------------------------------------------- //
  //  Account (me) + synced UI preferences                            //
  // ---------------------------------------------------------------- //

  async getMe(accountContext?: AccountPreferenceRequestContext): Promise<MeResponse> {
    // Match every other request: do not begin coalescing until AuthSync has
    // published the session identity (or the bounded gate falls through).
    await this.waitForAuthReady()
    this.assertAccountContextCurrent(accountContext)

    const authToken = this.authToken
    const tenantSlug = this.tenantSlug
    const contextVersion = this.meContextVersion
    let entry = this.meInFlight
    if (
      !entry
      || entry.authToken !== authToken
      || entry.tenantSlug !== tenantSlug
      || entry.contextVersion !== contextVersion
    ) {
      // Coalesce only while the request is actually in flight. The entry is
      // cleared on both fulfillment and rejection, so /me always reflects fresh
      // server state on the next call and failures retry normally. Context
      // changes bump meContextVersion and detach the entry, so a stale response
      // is rejected rather than handed to a different account/session.
      //
      // The shared network request intentionally carries no single caller's
      // AccountPreferenceRequestContext: one caller's ownership epoch going
      // stale must reject that caller without poisoning unrelated coalesced
      // callers. Every caller is validated before joining and again before
      // receiving the shared result below.
      const pending = this.request<MeResponse>('/me').then((result) => {
        if (this.meContextVersion !== contextVersion) {
          throw new Error('Account request context changed. Please retry.')
        }
        return result
      })
      entry = { authToken, tenantSlug, contextVersion, promise: pending }
      this.meInFlight = entry
      const clear = () => {
        if (this.meInFlight === entry) this.meInFlight = null
      }
      void pending.then(clear, clear)
    }

    if (!accountContext) return entry.promise
    return entry.promise.then((result) => {
      // Re-check after waiting: a caller-specific owner epoch/token can turn
      // stale while the shared request is in flight.
      this.assertAccountContextCurrent(accountContext)
      return result
    })
  }

  async updateMePreferences(
    prefs: UserPreferencesUpdate,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<MeResponse> {
    return this.request<MeResponse>('/me/preferences', {
      method: 'PATCH',
      body: JSON.stringify(prefs),
    }, accountContext)
  }

  // ---------------------------------------------------------------- //
  //  Notification preferences (Feature 19)                           //
  // ---------------------------------------------------------------- //

  async getNotificationPrefs(accountContext?: AccountPreferenceRequestContext): Promise<NotificationPrefs> {
    return this.request<NotificationPrefs>('/settings/notifications', {}, accountContext)
  }

  async updateNotificationPrefs(
    prefs: NotificationPrefs,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<NotificationPrefs> {
    return this.request<NotificationPrefs>('/settings/notifications', {
      method: 'PUT',
      body: JSON.stringify(prefs),
    }, accountContext)
  }

  // ---------------------------------------------------------------- //
  //  Job Board URL Scraper (Feature 33)                              //
  // ---------------------------------------------------------------- //

  async scrapeJobDescription(url: string): Promise<ScrapeJobResponse> {
    return this.request<ScrapeJobResponse>('/scrape-job-description', {
      method: 'POST',
      body: JSON.stringify({ url }),
    })
  }

  // ---------------------------------------------------------------- //
  //  GitHub Integration (Feature 37)                                  //
  // ---------------------------------------------------------------- //

  async getGitHubStatus(accountContext?: AccountPreferenceRequestContext): Promise<GitHubStatusResponse> {
    return this.request<GitHubStatusResponse>('/github/status', {}, accountContext)
  }

  async startGitHubOAuth(
    purpose: 'import' | 'sync' = 'import',
    returnTo?: string,
  ): Promise<OAuthStartResponse> {
    const params = new URLSearchParams({ purpose })
    if (returnTo) params.set('return_to', returnTo)
    return this.request<OAuthStartResponse>(`/github/connect?${params.toString()}`, {
      method: 'POST',
    })
  }

  async completeGitHubOAuth(ticket: string, accountContext?: AccountPreferenceRequestContext): Promise<{ success: boolean; message: string }> {
    return this.request('/github/complete', {
      method: 'POST',
      body: JSON.stringify({ ticket }),
    }, accountContext)
  }

  async disconnectGitHub(accountContext?: AccountPreferenceRequestContext): Promise<{ success: boolean; message: string }> {
    return this.request('/github/disconnect', { method: 'DELETE' }, accountContext)
  }

  async enableGitHubSync(resumeId: string, repoName = 'latexy-resumes'): Promise<GitHubResumeStatus> {
    return this.request<GitHubResumeStatus>(`/github/resumes/${encodeURIComponent(resumeId)}/enable`, {
      method: 'POST',
      body: JSON.stringify({ repo_name: repoName }),
    })
  }

  async disableGitHubSync(resumeId: string): Promise<GitHubResumeStatus> {
    return this.request<GitHubResumeStatus>(`/github/resumes/${encodeURIComponent(resumeId)}/disable`, {
      method: 'POST',
    })
  }

  async pushToGitHub(resumeId: string): Promise<GitHubSyncResponse> {
    return this.request<GitHubSyncResponse>(`/github/resumes/${encodeURIComponent(resumeId)}/push`, {
      method: 'POST',
    })
  }

  async pullFromGitHub(resumeId: string): Promise<GitHubPullResponse> {
    return this.request<GitHubPullResponse>(`/github/resumes/${encodeURIComponent(resumeId)}/pull`, {
      method: 'POST',
    })
  }

  /**
   * Start an async import of the user's top PUBLIC GitHub projects (F1). Returns
   * a job id to poll via {@link getGitHubImportResult}. Requires a connected
   * GitHub account (400 otherwise).
   */
  async importGitHubProjects(): Promise<{ job_id: string }> {
    return this.request<{ job_id: string }>('/github/import-projects', { method: 'POST' })
  }

  /** Poll a GitHub-import job for its ranked, AI-summarized ProjectEvidence. */
  async getGitHubImportResult(jobId: string): Promise<GitHubImportResult> {
    return this.request<GitHubImportResult>(`/github/import-projects/${encodeURIComponent(jobId)}`)
  }

  /**
   * Import projects from a public portfolio / personal-site URL (F1 Phase 2).
   * Synchronous — one SSRF-guarded fetch + one LLM call server-side.
   */
  async importFromUrl(url: string): Promise<{ projects: ProjectEvidence[] }> {
    return this.request<{ projects: ProjectEvidence[] }>('/sources/import-url', {
      method: 'POST',
      body: JSON.stringify({ url }),
    })
  }

  /**
   * Import projects from a user-uploaded LinkedIn data-export ZIP or resume file
   * (F1 Phase 3 — compliant, parsed locally server-side, never scrapes LinkedIn).
   */
  async importLinkedIn(file: File): Promise<{ projects: ProjectEvidence[] }> {
    const form = new FormData()
    form.append('file', file)
    const res = await this.authedFetch(`${API_BASE}/sources/import-linkedin`, {
      method: 'POST',
      body: form,
      credentials: 'include',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(`HTTP ${res.status}: ${parseApiErrorMessage(bodyText, res.statusText)}`)
    }
    return res.json()
  }

  // ---------------------------------------------------------------- //
  //  Dropbox Integration (Feature 77)                               //
  // ---------------------------------------------------------------- //

  async getDropboxStatus(accountContext?: AccountPreferenceRequestContext): Promise<DropboxStatusResponse> {
    return this.request<DropboxStatusResponse>('/dropbox/status', {}, accountContext)
  }

  async startDropboxOAuth(): Promise<OAuthStartResponse> {
    return this.request<OAuthStartResponse>('/dropbox/connect', { method: 'POST' })
  }

  async completeDropboxOAuth(ticket: string): Promise<{ success: boolean; message: string }> {
    return this.request('/dropbox/complete', {
      method: 'POST',
      body: JSON.stringify({ ticket }),
    })
  }

  async disconnectDropbox(accountContext?: AccountPreferenceRequestContext): Promise<{ success: boolean; message: string }> {
    return this.request('/dropbox/disconnect', { method: 'DELETE' }, accountContext)
  }

  async enableDropboxSync(resumeId: string): Promise<DropboxResumeStatus> {
    return this.request<DropboxResumeStatus>(`/dropbox/resumes/${encodeURIComponent(resumeId)}/enable`, {
      method: 'POST',
    })
  }

  async disableDropboxSync(resumeId: string): Promise<DropboxResumeStatus> {
    return this.request<DropboxResumeStatus>(`/dropbox/resumes/${encodeURIComponent(resumeId)}/disable`, {
      method: 'POST',
    })
  }

  async pushToDropbox(resumeId: string): Promise<DropboxSyncResponse> {
    return this.request<DropboxSyncResponse>(`/dropbox/resumes/${encodeURIComponent(resumeId)}/push`, {
      method: 'POST',
    })
  }

  async pullFromDropbox(resumeId: string): Promise<DropboxPullResponse> {
    return this.request<DropboxPullResponse>(`/dropbox/resumes/${encodeURIComponent(resumeId)}/pull`, {
      method: 'POST',
    })
  }

  // ---------------------------------------------------------------- //
  //  DigiLocker India identity verification pilot (#1343)           //
  // ---------------------------------------------------------------- //

  async getDigiLockerStatus(accountContext?: AccountPreferenceRequestContext): Promise<DigiLockerStatusResponse> {
    return this.request<DigiLockerStatusResponse>('/identity/digilocker/status', {}, accountContext)
  }

  async startDigiLockerVerification(): Promise<OAuthStartResponse> {
    return this.request<OAuthStartResponse>('/identity/digilocker/connect', { method: 'POST' })
  }

  async completeDigiLockerVerification(ticket: string): Promise<DigiLockerCompleteResponse> {
    return this.request<DigiLockerCompleteResponse>('/identity/digilocker/complete', {
      method: 'POST',
      body: JSON.stringify({ ticket }),
    })
  }

  async unlinkDigiLockerVerification(
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<{ success: boolean; message: string }> {
    return this.request('/identity/digilocker', { method: 'DELETE' }, accountContext)
  }

  // ---------------------------------------------------------------- //
  //  Google Drive export (B50a)                                      //
  // ---------------------------------------------------------------- //

  async getGoogleDriveStatus(accountContext?: AccountPreferenceRequestContext): Promise<GoogleDriveStatusResponse> {
    return this.request<GoogleDriveStatusResponse>('/google-drive/status', {}, accountContext)
  }

  async startGoogleDriveOAuth(): Promise<OAuthStartResponse> {
    return this.request<OAuthStartResponse>('/google-drive/connect', { method: 'POST' })
  }

  async completeGoogleDriveOAuth(ticket: string): Promise<{ success: boolean; message: string }> {
    return this.request('/google-drive/complete', {
      method: 'POST',
      body: JSON.stringify({ ticket }),
    })
  }

  async disconnectGoogleDrive(accountContext?: AccountPreferenceRequestContext): Promise<{ success: boolean; message: string }> {
    return this.request('/google-drive/disconnect', { method: 'DELETE' }, accountContext)
  }

  async exportResumeToGoogleDrive(resumeId: string): Promise<GoogleDriveExportResponse> {
    return this.request<GoogleDriveExportResponse>(
      `/google-drive/resumes/${encodeURIComponent(resumeId)}/export`,
      { method: 'POST', body: JSON.stringify({}) },
    )
  }

  // ---------------------------------------------------------------- //
  //  Zotero Integration (Feature 42)                                 //
  // ---------------------------------------------------------------- //

  async getZoteroStatus(accountContext?: AccountPreferenceRequestContext): Promise<ZoteroStatusResponse> {
    return this.request<ZoteroStatusResponse>('/zotero/status', {}, accountContext)
  }

  async startZoteroOAuth(): Promise<OAuthStartResponse> {
    return this.request<OAuthStartResponse>('/zotero/connect', { method: 'POST' })
  }

  async completeZoteroOAuth(ticket: string): Promise<{ success: boolean; message: string }> {
    return this.request('/zotero/complete', {
      method: 'POST',
      body: JSON.stringify({ ticket }),
    })
  }

  async disconnectZotero(accountContext?: AccountPreferenceRequestContext): Promise<{ success: boolean; message: string }> {
    return this.request('/zotero/disconnect', { method: 'DELETE' }, accountContext)
  }

  async getZoteroCollections(): Promise<ZoteroCollectionsResponse> {
    return this.request<ZoteroCollectionsResponse>('/zotero/collections')
  }

  async importFromZotero(resumeId: string, collectionKey?: string): Promise<ZoteroImportResponse> {
    return this.request<ZoteroImportResponse>('/zotero/import', {
      method: 'POST',
      body: JSON.stringify({ resume_id: resumeId, collection_key: collectionKey ?? null }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Mendeley Integration (Feature 42)                               //
  // ---------------------------------------------------------------- //

  async getMendeleyStatus(accountContext?: AccountPreferenceRequestContext): Promise<MendeleyStatusResponse> {
    return this.request<MendeleyStatusResponse>('/mendeley/status', {}, accountContext)
  }

  async startMendeleyOAuth(): Promise<OAuthStartResponse> {
    return this.request<OAuthStartResponse>('/mendeley/connect', { method: 'POST' })
  }

  async completeMendeleyOAuth(ticket: string): Promise<{ success: boolean; message: string }> {
    return this.request('/mendeley/complete', {
      method: 'POST',
      body: JSON.stringify({ ticket }),
    })
  }

  async disconnectMendeley(accountContext?: AccountPreferenceRequestContext): Promise<{ success: boolean; message: string }> {
    return this.request('/mendeley/disconnect', { method: 'DELETE' }, accountContext)
  }

  async importFromMendeley(resumeId: string, groupId?: string): Promise<MendeleyImportResponse> {
    return this.request<MendeleyImportResponse>('/mendeley/import', {
      method: 'POST',
      body: JSON.stringify({ resume_id: resumeId, group_id: groupId ?? null }),
    })
  }

  async clearResumeBibTeX(resumeId: string): Promise<{ success: boolean }> {
    return this.request(`/zotero/bibtex/${encodeURIComponent(resumeId)}`, { method: 'DELETE' })
  }

  // ---------------------------------------------------------------- //
  //  Translation (Feature 44)                                        //
  // ---------------------------------------------------------------- //

  async translateResume(body: TranslateResumeRequest): Promise<TranslateResumeResponse> {
    return this.request<TranslateResumeResponse>('/ai/translate', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // ---------------------------------------------------------------- //
  //  Collaboration (Feature 40)                                      //
  // ---------------------------------------------------------------- //

  async inviteCollaborator(resumeId: string, email: string, role = 'editor'): Promise<CollaboratorInfo> {
    return this.request<CollaboratorInfo>(`/resumes/${encodeURIComponent(resumeId)}/collaborators`, {
      method: 'POST',
      body: JSON.stringify({ email, role }),
    })
  }

  async listCollaborators(resumeId: string): Promise<CollaboratorInfo[]> {
    return this.request<CollaboratorInfo[]>(`/resumes/${encodeURIComponent(resumeId)}/collaborators`)
  }

  async updateCollaboratorRole(resumeId: string, collabUserId: string, role: string): Promise<CollaboratorInfo> {
    return this.request<CollaboratorInfo>(
      `/resumes/${encodeURIComponent(resumeId)}/collaborators/${encodeURIComponent(collabUserId)}`,
      { method: 'PATCH', body: JSON.stringify({ role }) },
    )
  }

  async removeCollaborator(resumeId: string, collabUserId: string): Promise<void> {
    const res = await this.authedFetch(`${API_BASE}/resumes/${encodeURIComponent(resumeId)}/collaborators/${encodeURIComponent(collabUserId)}`, {
      method: 'DELETE',
    })
    if (!res.ok) {
      const bodyText = await res.text().catch(() => '')
      throw new Error(parseApiErrorMessage(bodyText, res.statusText, `Failed to remove collaborator (${res.status})`))
    }
  }

  // ---------------------------------------------------------------- //
  //  Age Analysis (Feature 55)                                        //
  // ---------------------------------------------------------------- //

  async ageAnalysis(latex_content: string): Promise<AgeAnalysisResponse> {
    return this.request<AgeAnalysisResponse>('/ai/age-analysis', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ latex_content }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Contact Info Formatter (Feature 64)                              //
  // ---------------------------------------------------------------- //

  async formatContacts(latex_content: string): Promise<ContactFormatResponse> {
    return this.request<ContactFormatResponse>('/ai/format-contacts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ latex_content }),
    })
  }

  // ---------------------------------------------------------------- //
  //  Reference Page Generator (Feature 70)                            //
  // ---------------------------------------------------------------- //

  async generateReferences(
    resumeId: string,
    references: ReferenceContact[]
  ): Promise<GenerateReferencesResponse> {
    return this.request<GenerateReferencesResponse>(
      `/resumes/${encodeURIComponent(resumeId)}/generate-references`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ references }),
      }
    )
  }

  // ---------------------------------------------------------------- //
  //  Watermark compile (Feature 71)                                   //
  // ---------------------------------------------------------------- //

  async compileWatermarked(body: {
    latex_content: string
    watermark: string
    user_plan?: string
    device_fingerprint?: string
    compiler?: LatexCompiler
  }): Promise<JobSubmitResponse> {
    return this.request<JobSubmitResponse>('/jobs/compile-watermarked', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async pollJobUntilComplete(
    jobId: string,
    maxWaitMs = 120_000,
    intervalMs = 2_000,
  ): Promise<{ success: boolean }> {
    const deadline = Date.now() + maxWaitMs
    while (Date.now() < deadline) {
      const state = await this.request<{
        status: string
        stage: string
        percent: number
        last_updated: number
      }>(`/jobs/${encodeURIComponent(jobId)}/state`)
      if (state.status === 'completed') return { success: true }
      if (state.status === 'failed' || state.status === 'cancelled') return { success: false }
      await new Promise((r) => setTimeout(r, intervalMs))
    }
    throw new Error('Watermarked compile timed out')
  }

  async getResumeAnalytics(resumeId: string): Promise<ResumeAnalytics> {
    return this.request<ResumeAnalytics>(`/resumes/${encodeURIComponent(resumeId)}/analytics`)
  }

  // ---------------------------------------------------------------- //
  //  Salary Estimator (Feature 45)                                    //
  // ---------------------------------------------------------------- //

  async estimateSalary(params: SalaryEstimateRequest): Promise<SalaryEstimateResponse> {
    return this.request<SalaryEstimateResponse>('/ai/salary-estimate', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    })
  }

  // ---------------------------------------------------------------- //
  //  Batch Tailor (Feature 75)                                        //
  // ---------------------------------------------------------------- //

  async createBatchTailor(body: BatchTailorRequest): Promise<BatchTailorResponse> {
    return this.request<BatchTailorResponse>('/jobs/batch', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getBatchStatus(batchId: string): Promise<BatchStatusResponse> {
    return this.request<BatchStatusResponse>(`/jobs/batch/${encodeURIComponent(batchId)}`)
  }

  // ---------------------------------------------------------------- //
  //  Section Reorder (Feature 53)                                     //
  // ---------------------------------------------------------------- //

  async reorderSections(body: ReorderSectionsRequest): Promise<ReorderSectionsResponse> {
    return this.request<ReorderSectionsResponse>('/ai/reorder-sections', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
  }

  // ── Team Workspaces (Feature 66) ──────────────────────────────────────────

  async createWorkspace(name: string): Promise<WorkspaceResponse> {
    return this.request<WorkspaceResponse>('/workspaces', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    })
  }

  async listWorkspaces(): Promise<WorkspaceResponse[]> {
    return this.request<WorkspaceResponse[]>('/workspaces')
  }

  async getWorkspace(workspaceId: string): Promise<WorkspaceDetailResponse> {
    return this.request<WorkspaceDetailResponse>(`/workspaces/${workspaceId}`)
  }

  async updateWorkspace(workspaceId: string, name: string): Promise<WorkspaceResponse> {
    return this.request<WorkspaceResponse>(`/workspaces/${workspaceId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name }),
    })
  }

  async deleteWorkspace(workspaceId: string): Promise<void> {
    await this.request<void>(`/workspaces/${workspaceId}`, { method: 'DELETE' })
  }

  async inviteWorkspaceMember(
    workspaceId: string,
    email: string,
    role: 'editor' | 'viewer' = 'editor'
  ): Promise<WorkspaceMemberResponse> {
    return this.request<WorkspaceMemberResponse>(`/workspaces/${workspaceId}/members/invite`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, role }),
    })
  }

  async removeWorkspaceMember(workspaceId: string, targetUserId: string): Promise<void> {
    await this.request<void>(`/workspaces/${workspaceId}/members/${targetUserId}`, {
      method: 'DELETE',
    })
  }

  async updateWorkspaceMemberRole(
    workspaceId: string,
    targetUserId: string,
    role: 'editor' | 'viewer'
  ): Promise<WorkspaceMemberResponse> {
    return this.request<WorkspaceMemberResponse>(
      `/workspaces/${workspaceId}/members/${targetUserId}/role`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ role }),
      }
    )
  }

  async addResumeToWorkspace(workspaceId: string, resumeId: string): Promise<WorkspaceResumeItem> {
    return this.request<WorkspaceResumeItem>(`/workspaces/${workspaceId}/resumes/${resumeId}`, {
      method: 'POST',
    })
  }

  async removeResumeFromWorkspace(workspaceId: string, resumeId: string): Promise<void> {
    await this.request<void>(`/workspaces/${workspaceId}/resumes/${resumeId}`, {
      method: 'DELETE',
    })
  }

  async listWorkspaceResumes(workspaceId: string): Promise<WorkspaceResumeItem[]> {
    return this.request<WorkspaceResumeItem[]>(`/workspaces/${workspaceId}/resumes`)
  }

  async downloadWorkspaceResume(workspaceId: string, resumeId: string): Promise<Blob> {
    const response = await this.authedFetch(
      `${API_BASE}/workspaces/${encodeURIComponent(workspaceId)}/resumes/${encodeURIComponent(resumeId)}/download`,
    )
    if (!response.ok) {
      const body = await response.text().catch(() => '')
      throw new Error(`HTTP ${response.status}: ${parseApiErrorMessage(body, response.statusText)}`)
    }
    return response.blob()
  }

  // ── Recruiter Notes (Feature 73) ────────────────────────────────────────────

  async createRecruiterNote(
    workspaceId: string,
    resumeId: string,
    content: string
  ): Promise<RecruiterNoteResponse> {
    return this.request<RecruiterNoteResponse>(
      `/workspaces/${workspaceId}/resumes/${resumeId}/notes`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content }) }
    )
  }

  async listRecruiterNotes(
    workspaceId: string,
    resumeId: string
  ): Promise<RecruiterNoteResponse[]> {
    return this.request<RecruiterNoteResponse[]>(
      `/workspaces/${workspaceId}/resumes/${resumeId}/notes`
    )
  }

  async updateRecruiterNote(
    workspaceId: string,
    resumeId: string,
    noteId: string,
    content: string
  ): Promise<RecruiterNoteResponse> {
    return this.request<RecruiterNoteResponse>(
      `/workspaces/${workspaceId}/resumes/${resumeId}/notes/${noteId}`,
      { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content }) }
    )
  }

  async deleteRecruiterNote(
    workspaceId: string,
    resumeId: string,
    noteId: string
  ): Promise<void> {
    await this.request<void>(
      `/workspaces/${workspaceId}/resumes/${resumeId}/notes/${noteId}`,
      { method: 'DELETE' }
    )
  }

  // ── Resume Comments (Feature 74) ────────────────────────────────────────────

  async addComment(
    resumeId: string,
    content: string,
    opts?: { workspaceId?: string; lineNumber?: number; sectionTag?: string; mentionedUserIds?: string[] }
  ): Promise<CommentResponse> {
    return this.request<CommentResponse>(`/resumes/${resumeId}/comments`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        content,
        workspace_id: opts?.workspaceId ?? null,
        line_number: opts?.lineNumber ?? null,
        section_tag: opts?.sectionTag ?? null,
        mentioned_user_ids: opts?.mentionedUserIds ?? null,
      }),
    })
  }

  async listCommentParticipants(
    resumeId: string,
    workspaceId?: string,
  ): Promise<CommentMentionParticipant[]> {
    const qs = workspaceId ? `?workspace_id=${encodeURIComponent(workspaceId)}` : ''
    return this.request<CommentMentionParticipant[]>(
      `/resumes/${encodeURIComponent(resumeId)}/comments/participants${qs}`,
    )
  }

  async listComments(
    resumeId: string,
    workspaceId?: string
  ): Promise<CommentResponse[]> {
    const qs = workspaceId ? `?workspace_id=${encodeURIComponent(workspaceId)}` : ''
    return this.request<CommentResponse[]>(`/resumes/${resumeId}/comments${qs}`)
  }

  async updateComment(
    resumeId: string,
    commentId: string,
    content: string,
    mentionedUserIds?: string[],
  ): Promise<CommentResponse> {
    return this.request<CommentResponse>(`/resumes/${resumeId}/comments/${commentId}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ content, mentioned_user_ids: mentionedUserIds ?? null }),
    })
  }

  async deleteComment(resumeId: string, commentId: string): Promise<void> {
    await this.request<void>(`/resumes/${resumeId}/comments/${commentId}`, { method: 'DELETE' })
  }

  async resolveComment(resumeId: string, commentId: string): Promise<CommentResponse> {
    return this.request<CommentResponse>(
      `/resumes/${resumeId}/comments/${commentId}/resolve`,
      { method: 'PATCH' }
    )
  }

  // ── Portfolio (Features 67 & 68) ─────────────────────────────────────────

  async getPortfolio(username: string): Promise<PortfolioResponse> {
    return this.request<PortfolioResponse>(`/portfolio/${encodeURIComponent(username)}`)
  }

  async sendPortfolioContact(
    username: string,
    body: { name: string; email: string; message: string },
  ): Promise<{ success: boolean }> {
    return this.request<{ success: boolean }>(
      `/portfolio/${encodeURIComponent(username)}/contact`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async setupPortfolio(body: PortfolioSetupRequest): Promise<PortfolioSetupResponse> {
    return this.request<PortfolioSetupResponse>('/portfolio/setup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
  }

  async checkUsernameAvailability(username: string): Promise<UsernameAvailabilityResponse> {
    return this.request<UsernameAvailabilityResponse>(
      `/portfolio/check-username?username=${encodeURIComponent(username)}`
    )
  }

  async generatePortfolioSite(resumeId: string): Promise<GeneratePortfolioResponse> {
    const result = await this.request<GeneratePortfolioResponse>(
      `/resumes/${resumeId}/generate-portfolio`,
      { method: 'POST' }
    )
    captureAnalyticsEvent('portfolio_generated', { surface: 'portfolio' })
    return result
  }

  // ── Career Path (Feature 80) ───────────────────────────────────────────── //

  async analyzeCareerPath(resumeId: string, targetRoleTitle: string): Promise<CareerAnalysisResponse> {
    return this.request<CareerAnalysisResponse>('/career/analyze', {
      method: 'POST',
      body: JSON.stringify({ resume_id: resumeId, target_role_title: targetRoleTitle }),
    })
  }

  async listCareerAnalyses(resumeId: string): Promise<CareerAnalysisResponse[]> {
    return this.request<CareerAnalysisResponse[]>(`/career/analyses/${resumeId}`)
  }

  async getCareerAnalysis(analysisId: string): Promise<CareerAnalysisResponse> {
    return this.request<CareerAnalysisResponse>(`/career/analysis/${analysisId}`)
  }

  async searchCareerRoles(q: string): Promise<CareerRoleResponse[]> {
    const params = new URLSearchParams({ q })
    return this.request<CareerRoleResponse[]>(`/career/roles?${params}`)
  }

  async searchCareerSkills(
    q: string,
    language = 'en',
    limit = 8,
  ): Promise<CareerSkillSearchResponse> {
    const params = new URLSearchParams({ q, language, limit: String(limit) })
    return this.request<CareerSkillSearchResponse>(`/career/skills?${params}`)
  }

  // ── Benchmarking (Feature 81) ──────────────────────────────────────────── //

  async getBenchmark(atsScore: number, industry?: string): Promise<BenchmarkResult> {
    const params = new URLSearchParams({ ats_score: String(atsScore) })
    if (industry) params.set('industry', industry)
    return this.request<BenchmarkResult>(`/ats/benchmark?${params}`)
  }

  // ── Snippet Marketplace (Feature 82) ────────────────────────────────────────

  async listSnippets(opts?: {
    category?: string
    q?: string
    sort?: 'popular' | 'newest' | 'official'
    offset?: number
    limit?: number
  }): Promise<SnippetResponse[]> {
    const params = new URLSearchParams()
    if (opts?.category) params.set('category', opts.category)
    if (opts?.q) params.set('q', opts.q)
    if (opts?.sort) params.set('sort', opts.sort)
    if (opts?.offset != null) params.set('offset', String(opts.offset))
    if (opts?.limit != null) params.set('limit', String(opts.limit))
    const qs = params.toString()
    return this.request<SnippetResponse[]>(`/snippets${qs ? `?${qs}` : ''}`)
  }

  async getSnippet(snippetId: string): Promise<SnippetResponse> {
    return this.request<SnippetResponse>(`/snippets/${snippetId}`)
  }

  async createSnippet(body: SnippetCreate): Promise<SnippetResponse> {
    return this.request<SnippetResponse>('/snippets', { method: 'POST', body: JSON.stringify(body) })
  }

  async installSnippet(snippetId: string): Promise<void> {
    await this.request<void>(`/snippets/${snippetId}/install`, { method: 'POST' })
  }

  async uninstallSnippet(snippetId: string): Promise<void> {
    await this.request<void>(`/snippets/${snippetId}/install`, { method: 'DELETE' })
  }

  async upvoteSnippet(snippetId: string): Promise<void> {
    await this.request<void>(`/snippets/${snippetId}/upvote`, { method: 'POST' })
  }

  // ── Keyboard Macros (Feature 83) ─────────────────────────────────────────────

  async getMacros(): Promise<MacroResponse[]> {
    return this.request<MacroResponse[]>('/macros')
  }

  async createMacro(body: MacroCreateRequest): Promise<MacroResponse> {
    return this.request<MacroResponse>('/macros', { method: 'POST', body: JSON.stringify(body) })
  }

  async updateMacro(macroId: string, body: MacroUpdateRequest): Promise<MacroResponse> {
    return this.request<MacroResponse>(`/macros/${macroId}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    })
  }

  async deleteMacro(macroId: string): Promise<void> {
    await this.request<void>(`/macros/${macroId}`, { method: 'DELETE' })
  }

  async executeMacro(
    macroId: string,
    body: MacroExecuteRequest,
  ): Promise<MacroExecuteResponse> {
    return this.request<MacroExecuteResponse>(`/macros/${macroId}/execute`, {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  // ── Tenant / White-Label (Feature 85) ──────────────────────────────────────

  async getCurrentTenantContext(): Promise<CurrentContextResponse> {
    return this.request<CurrentContextResponse>('/tenants/current-context')
  }

  async resolveTenantHost(host: string): Promise<CurrentContextResponse> {
    const context = await this.request<CurrentContextResponse>(
      `/tenants/resolve-host?host=${encodeURIComponent(host)}`,
    )
    this.setTenantSlug(context.tenant?.slug ?? null)
    return context
  }

  async createTenant(body: {
    name: string
    slug: string
    plan_id?: string
    logo_url?: string | null
    primary_color?: string | null
  }, accountContext?: AccountPreferenceRequestContext): Promise<TenantResponse> {
    return this.request<TenantResponse>('/tenants', {
      method: 'POST',
      body: JSON.stringify(body),
    }, accountContext)
  }

  async listMyTenants(accountContext?: AccountPreferenceRequestContext): Promise<TenantResponse[]> {
    return this.request<TenantResponse[]>('/tenants/my', {}, accountContext)
  }

  async updateTenant(
    tenantId: string,
    body: {
      name?: string
      logo_url?: string | null
      primary_color?: string | null
      custom_domain?: string | null
      active?: boolean
    },
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<TenantResponse> {
    return this.request<TenantResponse>(`/tenants/${tenantId}`, {
      method: 'PATCH',
      body: JSON.stringify(body),
    }, accountContext)
  }

  async listTenantMembers(tenantId: string, accountContext?: AccountPreferenceRequestContext): Promise<MemberResponse[]> {
    return this.request<MemberResponse[]>(`/tenants/${tenantId}/members`, {}, accountContext)
  }

  async inviteTenantMember(
    tenantId: string,
    email: string,
    role: 'admin' | 'member' = 'member',
    cohortId?: string,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<TenantInvitationResponse> {
    return this.request<TenantInvitationResponse>(`/tenants/${tenantId}/members/invite`, {
      method: 'POST',
      body: JSON.stringify({ email, role, cohort_id: cohortId }),
    }, accountContext)
  }

  async removeTenantMember(tenantId: string, userId: string, accountContext?: AccountPreferenceRequestContext): Promise<void> {
    await this.request<void>(`/tenants/${tenantId}/members/${userId}`, {
      method: 'DELETE',
    }, accountContext)
  }

  async acceptTenantInvitation(token: string): Promise<MemberResponse> {
    return this.request<MemberResponse>(`/tenants/invitations/${encodeURIComponent(token)}/accept`, {
      method: 'POST',
    })
  }

  async leaveTenant(tenantId: string): Promise<void> {
    await this.request<void>(`/tenants/${tenantId}/membership`, { method: 'DELETE' })
  }

  async createTenantCohort(tenantId: string, name: string, accountContext?: AccountPreferenceRequestContext): Promise<TenantCohort> {
    return this.request<TenantCohort>(`/tenants/${tenantId}/cohorts`, {
      method: 'POST',
      body: JSON.stringify({ name }),
    }, accountContext)
  }

  async listTenantCohorts(tenantId: string, accountContext?: AccountPreferenceRequestContext): Promise<TenantCohort[]> {
    return this.request<TenantCohort[]>(`/tenants/${tenantId}/cohorts`, {}, accountContext)
  }

  async listCohortSubmissions(tenantId: string, cohortId: string, accountContext?: AccountPreferenceRequestContext): Promise<CohortSubmission[]> {
    return this.request<CohortSubmission[]>(
      `/tenants/${tenantId}/cohorts/${cohortId}/submissions`, {}, accountContext,
    )
  }

  async getTenantCohortEngagement(tenantId: string, cohortId: string, accountContext?: AccountPreferenceRequestContext): Promise<TenantCohortEngagement> {
    return this.request<TenantCohortEngagement>(
      `/tenants/${tenantId}/cohorts/${cohortId}/engagement`, {}, accountContext,
    )
  }

  async getTenantStats(tenantId: string, accountContext?: AccountPreferenceRequestContext): Promise<TenantStats> {
    return this.request<TenantStats>(`/tenants/${tenantId}/stats`, {}, accountContext)
  }

  async getTenantBilling(tenantId: string, accountContext?: AccountPreferenceRequestContext): Promise<TenantBilling> {
    return this.request<TenantBilling>(`/tenants/${tenantId}/billing`, {}, accountContext)
  }

  async recordTenantUpgradeIntent(
    tenantId: string,
    targetPlanId: string | null,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<TenantUpgradeIntentResponse> {
    return this.request<TenantUpgradeIntentResponse>(
      `/tenants/${tenantId}/billing/upgrade-intent`,
      {
        method: 'POST',
        body: JSON.stringify(targetPlanId ? { target_plan_id: targetPlanId } : {}),
      },
      accountContext,
    )
  }

  async verifyTenantDomain(tenantId: string, accountContext?: AccountPreferenceRequestContext): Promise<DomainVerifyResponse> {
    return this.request<DomainVerifyResponse>(`/tenants/${tenantId}/domain/verify`, {
      method: 'POST',
    }, accountContext)
  }

  async getTenantDomainHealth(tenantId: string, accountContext?: AccountPreferenceRequestContext): Promise<TenantDomainHealthResponse> {
    return this.request<TenantDomainHealthResponse>(`/tenants/${tenantId}/domain/health`, {}, accountContext)
  }

  async getTenantBenchmarkOptIn(
    tenantId: string,
    accountContext?: AccountPreferenceRequestContext,
  ): Promise<TenantBenchmarkOptInResponse> {
    return this.request<TenantBenchmarkOptInResponse>(
      `/tenants/${tenantId}/benchmark-opt-in`,
      {},
      accountContext,
    )
  }

  async updateTenantBenchmarkOptIn(
    tenantId: string,
    optedIn: boolean,
    accountContext?: AccountPreferenceRequestContext,
    reason?: string,
  ): Promise<TenantBenchmarkOptInResponse> {
    return this.request<TenantBenchmarkOptInResponse>(
      `/tenants/${tenantId}/benchmark-opt-in`,
      {
        method: 'PATCH',
        body: JSON.stringify(reason ? { opted_in: optedIn, reason } : { opted_in: optedIn }),
      },
      accountContext,
    )
  }

  // Platform-admin cross-tenant overview and opt-in aggregate benchmark.

  async getAdminTenantsOverview(
    params?: { limit?: number; offset?: number },
  ): Promise<AdminTenantOverviewResponse> {
    const query = new URLSearchParams()
    if (params?.limit !== undefined) query.set('limit', String(params.limit))
    if (params?.offset !== undefined) query.set('offset', String(params.offset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminTenantOverviewResponse>(`/admin/tenants/overview${suffix}`)
  }

  async getAdminTenantsBenchmark(): Promise<AdminTenantBenchmarkResponse> {
    return this.request<AdminTenantBenchmarkResponse>('/admin/tenants/benchmark')
  }

  // ── Feature 87 — One-Click Job Applications ──────────────────────────────

  async detectJobPlatform(jobUrl: string): Promise<DetectPlatformResponse> {
    return this.request<DetectPlatformResponse>('/apply/detect', {
      method: 'POST',
      body: JSON.stringify({ job_url: jobUrl }),
    })
  }

  async previewGreenhouseJob(jobUrl: string): Promise<JobPreviewResponse> {
    return this.request<JobPreviewResponse>('/apply/greenhouse/preview', {
      method: 'POST',
      body: JSON.stringify({ job_url: jobUrl }),
    })
  }

  async previewLeverJob(jobUrl: string): Promise<JobPreviewResponse> {
    return this.request<JobPreviewResponse>('/apply/lever/preview', {
      method: 'POST',
      body: JSON.stringify({ job_url: jobUrl }),
    })
  }

  async applyGreenhouse(body: GreenhouseApplyRequest): Promise<ApplicationSubmission> {
    return this.request<ApplicationSubmission>('/apply/greenhouse', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async applyLever(body: LeverApplyRequest): Promise<ApplicationSubmission> {
    return this.request<ApplicationSubmission>('/apply/lever', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async getSubmissions(params?: { platform?: string; status?: string; limit?: number }): Promise<ApplicationSubmission[]> {
    const qs = new URLSearchParams()
    if (params?.platform) qs.set('platform', params.platform)
    if (params?.status) qs.set('status', params.status)
    if (params?.limit) qs.set('limit', String(params.limit))
    const suffix = qs.toString() ? `?${qs}` : ''
    return this.request<ApplicationSubmission[]>(`/apply/submissions${suffix}`)
  }

  async getSubmission(id: string): Promise<ApplicationSubmission> {
    return this.request<ApplicationSubmission>(`/apply/submissions/${encodeURIComponent(id)}`)
  }

  // ── Feature 88 — Compile Error History ───────────────────────────────────

  async getErrorHistory(limit = 50): Promise<ErrorHistorySummary[]> {
    return this.request<ErrorHistorySummary[]>(
      `/resumes/error-history?limit=${limit}`
    )
  }

  // ── Feature 90 — Canva / Figma Export ────────────────────────────────────

  async exportCanva(resumeId: string, guidedBuilder = false): Promise<CanvaResumeExport> {
    const prefix = guidedBuilder ? '/export/builder/v1' : '/export'
    return this.request<CanvaResumeExport>(`${prefix}/${encodeURIComponent(resumeId)}/canva`)
  }

  async exportFigma(resumeId: string, guidedBuilder = false): Promise<FigmaResumeExport> {
    const prefix = guidedBuilder ? '/export/builder/v1' : '/export'
    return this.request<FigmaResumeExport>(`${prefix}/${encodeURIComponent(resumeId)}/figma`)
  }

  // ---------------------------------------------------------------- //
  //  Feature requests and voting board                                //
  // ---------------------------------------------------------------- //

  async getFeatureRequests(params?: {
    status?: FeatureRequestStatus
    sort?: FeatureRequestSort
    limit?: number
    offset?: number
  }): Promise<FeatureRequestListResponse> {
    const query = new URLSearchParams()
    if (params?.status) query.set('status', params.status)
    if (params?.sort) query.set('sort', params.sort)
    if (params?.limit != null) query.set('limit', String(params.limit))
    if (params?.offset != null) query.set('offset', String(params.offset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<FeatureRequestListResponse>(`/feature-requests${suffix}`)
  }

  async getTenantFeatureRequests(params?: {
    status?: FeatureRequestStatus
    sort?: FeatureRequestSort
    limit?: number
    offset?: number
  }): Promise<FeatureRequestListResponse> {
    const query = new URLSearchParams()
    if (params?.status) query.set('status', params.status)
    if (params?.sort) query.set('sort', params.sort)
    if (params?.limit != null) query.set('limit', String(params.limit))
    if (params?.offset != null) query.set('offset', String(params.offset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<FeatureRequestListResponse>(`/feature-requests/tenant${suffix}`)
  }

  async getFeatureRequest(id: string): Promise<PublicFeatureRequest> {
    return this.request<PublicFeatureRequest>(`/feature-requests/${encodeURIComponent(id)}`)
  }

  async createFeatureRequest(body: FeatureRequestCreateInput): Promise<PublicFeatureRequest> {
    return this.request<PublicFeatureRequest>('/feature-requests', {
      method: 'POST',
      body: JSON.stringify(body),
    })
  }

  async voteFeatureRequest(id: string): Promise<FeatureRequestVoteResponse> {
    return this.request<FeatureRequestVoteResponse>(
      `/feature-requests/${encodeURIComponent(id)}/vote`,
      { method: 'POST' },
    )
  }

  async getAdminFeatureRequests(params?: {
    status?: FeatureRequestStatus
    visibility?: FeatureRequestVisibility
    tenantId?: string
    authorUserId?: string
    search?: string
    sort?: AdminFeatureRequestSort
    includeDeleted?: boolean
    limit?: number
    offset?: number
  }): Promise<AdminFeatureRequestListResponse> {
    const query = new URLSearchParams()
    if (params?.status) query.set('status', params.status)
    if (params?.visibility) query.set('visibility', params.visibility)
    if (params?.tenantId) query.set('tenant_id', params.tenantId)
    if (params?.authorUserId) query.set('author_user_id', params.authorUserId)
    if (params?.search) query.set('search', params.search)
    if (params?.sort) query.set('sort', params.sort)
    if (params?.includeDeleted) query.set('include_deleted', 'true')
    if (params?.limit != null) query.set('limit', String(params.limit))
    if (params?.offset != null) query.set('offset', String(params.offset))
    const suffix = query.toString() ? `?${query.toString()}` : ''
    return this.request<AdminFeatureRequestListResponse>(`/admin/feature-requests${suffix}`)
  }

  async getAdminFeatureRequestMergeTargets(
    sourceRequestId: string,
    params?: { search?: string; limit?: number },
  ): Promise<AdminFeatureRequestMergeTargetListResponse> {
    const query = new URLSearchParams()
    query.set('source_request_id', sourceRequestId)
    if (params?.search) query.set('search', params.search)
    if (params?.limit != null) query.set('limit', String(params.limit))
    return this.request<AdminFeatureRequestMergeTargetListResponse>(
      `/admin/feature-requests/merge-targets?${query.toString()}`,
    )
  }

  async updateAdminFeatureRequest(
    id: string,
    body: AdminFeatureRequestUpdateInput,
  ): Promise<AdminFeatureRequest> {
    return this.request<AdminFeatureRequest>(
      `/admin/feature-requests/${encodeURIComponent(id)}`,
      { method: 'PATCH', body: JSON.stringify(body) },
    )
  }

  async mergeAdminFeatureRequest(
    id: string,
    body: AdminFeatureRequestMergeInput,
  ): Promise<AdminFeatureRequestMergeResponse> {
    return this.request<AdminFeatureRequestMergeResponse>(
      `/admin/feature-requests/${encodeURIComponent(id)}/merge`,
      { method: 'POST', body: JSON.stringify(body) },
    )
  }

  async deleteAdminFeatureRequest(
    id: string,
    body: AdminFeatureRequestDeleteInput,
  ): Promise<AdminFeatureRequest & { deleted: boolean }> {
    return this.request<AdminFeatureRequest & { deleted: boolean }>(
      `/admin/feature-requests/${encodeURIComponent(id)}`,
      { method: 'DELETE', body: JSON.stringify(body) },
    )
  }
}

export type FeatureRequestStatus =
  | 'open'
  | 'under_review'
  | 'planned'
  | 'in_progress'
  | 'completed'
  | 'declined'
  | 'duplicate'

export type FeatureRequestVisibility = 'public' | 'tenant'
export type FeatureRequestSort = 'top' | 'new'
export type AdminFeatureRequestSort = 'new' | 'top' | 'updated' | 'status'

export interface PublicFeatureRequest {
  id: string
  title: string
  body: string
  visibility: FeatureRequestVisibility
  status: FeatureRequestStatus
  vote_count: number
  viewer_has_voted: boolean
  merged_into_request_id: string | null
  created_at: string
  updated_at: string
  closed_at: string | null
  requested_id?: string
  canonical_request_id?: string
}

export interface FeatureRequestListResponse {
  items: PublicFeatureRequest[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  sort: FeatureRequestSort
  status: FeatureRequestStatus | null
}

export interface FeatureRequestCreateInput {
  title: string
  body: string
  visibility: FeatureRequestVisibility
  tenant_id?: string | null
}

export interface FeatureRequestVoteResponse {
  request_id: string
  status: FeatureRequestStatus
  vote_count: number
  viewer_has_voted: boolean
  already_voted: boolean
}

export interface AdminFeatureRequest {
  id: string
  title: string
  body: string
  visibility: FeatureRequestVisibility
  tenant_id: string | null
  author_user_id: string | null
  status: FeatureRequestStatus
  merged_into_request_id: string | null
  version: number
  vote_count: number
  created_at: string
  updated_at: string
  closed_at: string | null
  moderated_at: string | null
  moderated_by: string | null
  deleted_at: string | null
}

export interface AdminFeatureRequestListResponse {
  items: AdminFeatureRequest[]
  total: number
  limit: number
  offset: number
  has_more: boolean
  next_offset: number | null
  sort: AdminFeatureRequestSort
  include_deleted: boolean
}

export interface AdminFeatureRequestMergeTargetListResponse {
  items: AdminFeatureRequest[]
  total: number
  limit: number
  source_visibility: FeatureRequestVisibility
  source_tenant_id: string | null
}

export interface AdminFeatureRequestUpdateInput {
  expected_version: number
  status?: FeatureRequestStatus
  title?: string
  body?: string
  visibility?: FeatureRequestVisibility
  tenant_id?: string | null
  reason: string
  confirm?: boolean
}

export interface AdminFeatureRequestMergeInput {
  target_request_id: string
  expected_version: number
  reason: string
  confirm: true
}

export interface AdminFeatureRequestMergeResponse extends AdminFeatureRequest {
  source: AdminFeatureRequest
  target: AdminFeatureRequest
  target_request_id: string
  transferred_votes: number
  deduped_votes: number
  transferred_vote_count: number
  deduped_vote_count: number
  source_vote_count: number
  target_vote_count: number
}

export interface AdminFeatureRequestDeleteInput {
  expected_version: number
  reason: string
  confirm?: boolean
}

// Singleton
export const apiClient = new ApiClient()

// ── Snippet Marketplace types (Feature 82) ────────────────────────────────────

export interface SnippetResponse {
  id: string
  title: string
  description: string
  content: string
  category: string
  tags: string[]
  is_official: boolean
  installs_count: number
  upvotes_count: number
  author_name: string | null
  created_at: string
  installed_by_me: boolean
  upvoted_by_me: boolean
}

export interface SnippetCreate {
  title: string
  description: string
  content: string
  category: 'header' | 'experience' | 'skills' | 'education' | 'misc'
  tags?: string[]
}

// ── Keyboard Macro types (Feature 83) ────────────────────────────────────────

export interface MacroResponse {
  id: string
  name: string
  description?: string | null
  shortcut?: string | null
  actions: Record<string, unknown>[]
  script?: string | null
  script_version: number
  script_hash?: string | null
  /** True when pre-cap recorded actions were quarantined and cannot execute. */
  legacy_actions_available: boolean
  created_at: string
  updated_at: string
}

export interface MacroCreateRequest {
  name: string
  description?: string
  shortcut?: string
  actions: Record<string, unknown>[]
  script?: string | null
}

export interface MacroUpdateRequest {
  name?: string
  description?: string | null
  shortcut?: string | null
  actions?: Record<string, unknown>[]
  script?: string | null
  expected_script_version?: number
}

export interface MacroExecuteRequest {
  document: string
  expected_script_version?: number
}

export interface MacroExecuteResponse {
  document: string
  script_version: number
  script_hash: string
  operation_count: number
}

// ------------------------------------------------------------------ //
//  Device fingerprint utility                                         //
// ------------------------------------------------------------------ //

export function getDeviceFingerprint(): string {
  if (typeof window === 'undefined') return 'server'
  const key = 'latexy_device_fp'
  // Resolve through `window` first so hardened/test browser stubs that only
  // provide `window.localStorage` behave like a real browser.
  const storage =
    window.localStorage ??
    (typeof localStorage !== 'undefined' ? localStorage : null)
  let fp = storage?.getItem(key) ?? null
  if (!fp) {
    fp = `fp_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`
    storage?.setItem(key, fp)
  }
  return fp
}

// ------------------------------------------------------------------ //
//  WebSocket URL builder (used by ws-client.ts)                      //
// ------------------------------------------------------------------ //

/** Absolute ws(s):// origin every socket hangs off. */
export function getWebSocketBase(): string {
  return process.env.NEXT_PUBLIC_WS_URL ?? API_BASE.replace(/^http/, 'ws')
}

export function getWebSocketUrl(): string {
  return `${getWebSocketBase()}/ws/jobs`
}

/**
 * Base URL for the Y.js collaboration socket; y-websocket appends the room id.
 * Must share the /ws/ prefix with the jobs socket: in production
 * NEXT_PUBLIC_API_URL is the same-origin path "/api", and nginx's `location
 * /api/` caps concurrent connections per IP (limit_conn 10). A long-lived
 * editor socket routed there would burn one of those slots per open tab and
 * 503 all REST traffic for everyone behind the same NAT.
 */
export function getCollabWebSocketUrl(): string {
  return `${getWebSocketBase()}/ws/collab`
}

// ------------------------------------------------------------------ //
//  Template types                                                     //
// ------------------------------------------------------------------ //

export interface TemplateResponse {
  id: string
  name: string
  description: string | null
  category: string
  category_label: string
  tags: string[]
  thumbnail_url: string | null
  pdf_url: string | null
  sort_order: number
  document_type: 'resume' | 'presentation' | 'academic_cv'
}

export interface TemplateDetailResponse extends TemplateResponse {
  latex_content: string
}

export interface TemplateCategoryCount {
  category: string
  label: string
  count: number
}

// ------------------------------------------------------------------ //
//  Checkpoint / version history types                                 //
// ------------------------------------------------------------------ //

export interface CheckpointEntry {
  id: string
  created_at: string
  checkpoint_label: string | null
  is_checkpoint: boolean
  is_auto_save: boolean
  optimization_level: string | null
  ats_score: number | null
  changes_count: number
  has_content: boolean
}

export interface CheckpointContentResponse {
  original_latex: string
  optimized_latex: string
  checkpoint_label: string | null
}

// ------------------------------------------------------------------ //
//  Cover letter types                                                //
// ------------------------------------------------------------------ //

export type CoverLetterTone = 'formal' | 'conversational' | 'enthusiastic'
export type CoverLetterLength = '3_paragraphs' | '4_paragraphs' | 'detailed'

export interface GenerateCoverLetterRequest {
  resume_id: string
  job_description: string
  company_name?: string
  role_title?: string
  tone: CoverLetterTone
  length_preference: CoverLetterLength
}

export interface GenerateCoverLetterResponse {
  success: boolean
  job_id: string
  cover_letter_id: string
  message: string
}

export interface CoverLetterResponse {
  id: string
  user_id: string | null
  resume_id: string
  job_description: string | null
  company_name: string | null
  role_title: string | null
  tone: string
  length_preference: string
  latex_content: string | null
  pdf_path: string | null
  generation_job_id: string | null
  created_at: string
  updated_at: string
}

export interface CoverLetterListItem extends CoverLetterResponse {
  resume_title: string
}

export interface PaginatedCoverLettersResponse {
  cover_letters: CoverLetterListItem[]
  total: number
  page: number
  limit: number
  pages: number
}

export interface CoverLetterStatsResponse {
  total: number
}

export interface QuickScoreResponse {
  score: number
  grade: string
  sections_found: string[]
  missing_sections: string[]
  keyword_match_percent: number | null
}

export interface NotificationPrefs {
  job_completed: boolean
  job_failed: boolean
  share_viewed: boolean
  weekly_digest: boolean
  tracker_updates: boolean
  comment_mentions: boolean
}

// ------------------------------------------------------------------ //
//  Job Application Tracker types                                     //
// ------------------------------------------------------------------ //

export type CandidateOutcomeEventType = 'interview' | 'offer' | 'rejected' | 'withdrawn' | 'no_response'
export type EmployerOutcomeEventType = 'viewed' | 'downloaded' | 'responded' | 'rejected' | 'offer' | 'interview'
export type OutcomeEventSource = 'candidate' | 'employer'
export type OutcomeRejectionReason = 'qualifications' | 'experience' | 'timing' | 'role_closed' | 'other'

export interface ApplicationOutcomeEvent {
  id: string
  application_id: string
  source: OutcomeEventSource
  event: string
  reason_code: string | null
  note: string | null
  occurred_at: string
  received_at: string
}

export interface LatestEmployerOutcomeEvent {
  event: string
  occurred_at: string
  reason_code: string | null
}

export interface ApplicationOutcomeSummary {
  employer_viewed_at: string | null
  employer_downloaded_at: string | null
  first_employer_response_at: string | null
  days_to_first_employer_response: number | null
  latest_employer_event: LatestEmployerOutcomeEvent | null
  candidate_no_response_reported: boolean
  priority: boolean
  visible_to_employer: boolean
}

export interface ApplicationCandidateSignal {
  application_id?: string
  priority: boolean
  visible_to_employer: boolean
  share_url: string | null
  share_token_created_at: string | null
}

export interface ApplicationOutcomesResponse {
  application_id: string
  summary: ApplicationOutcomeSummary
  events: ApplicationOutcomeEvent[]
  candidate_signal: ApplicationCandidateSignal
}

export interface TrackerOutcomeCapabilities {
  candidate_outcomes: boolean
  candidate_signal: boolean
  employer_outcomes: boolean
}

export interface CandidateOutcomeRecordRequest {
  event: CandidateOutcomeEventType
  reason_code?: OutcomeRejectionReason | null
  note?: string | null
  occurred_at?: string | null
  update_tracker_status?: boolean
}

export interface CandidateOutcomeRecordResponse {
  event: ApplicationOutcomeEvent
  application: JobApplication
}

export interface CandidateSignalUpdateRequest {
  priority?: boolean
  visible_to_employer?: boolean
}

export interface PublicApplicationSignalResponse {
  priority: boolean
  label: string
  disclosure: string
}

export interface JobApplication {
  id: string
  user_id: string
  company_name: string
  role_title: string
  status: string
  resume_id: string | null
  ats_score_at_submission: number | null
  job_description_text: string | null
  job_url: string | null
  company_logo_url: string | null
  notes: string | null
  applied_at: string
  updated_at: string
  created_at: string
  outcome_summary?: ApplicationOutcomeSummary
}

export interface TrackerListResponse {
  by_status: Record<string, JobApplication[]>
}

export interface StaleApplication extends JobApplication {
  days_since_update: number
}

export interface TrackerStats {
  total_applications: number
  by_status: Record<string, number>
  avg_ats_score: number | null
  applications_this_week: number
  applications_this_month: number
  response_rate: number
  offer_rate: number
}

export interface CreateApplicationRequest {
  company_name: string
  role_title: string
  status?: string
  resume_id?: string
  job_description_text?: string
  job_url?: string
  notes?: string
  applied_at?: string
}

export interface SavedJob {
  id: string
  company_name: string
  role_title: string
  job_url: string | null
  job_description_text: string | null
  notes: string | null
  created_at: string
  updated_at: string
}

export interface SavedJobCreateRequest {
  company_name: string
  role_title: string
  job_url?: string | null
  job_description_text?: string | null
  notes?: string | null
}

export type SavedJobUpdateRequest = { [K in keyof SavedJobCreateRequest]?: SavedJobCreateRequest[K] | null }

export interface TrackSavedJobRequest {
  status?: string
  resume_id?: string
  applied_at?: string
}

export interface TrackSavedJobResponse {
  application_id: string
  saved_job_deleted: boolean
}

export interface JobAlert {
  id: string
  query: string
  company_name: string | null
  location: string | null
  source_url: string
  frequency: 'daily' | 'weekly'
  active: boolean
  last_notified_at: string | null
  created_at: string
  updated_at: string
}

export interface JobAlertCreateRequest {
  query: string
  company_name?: string | null
  location?: string | null
  source_url: string
  frequency?: 'daily' | 'weekly'
  active?: boolean
}

export type JobAlertUpdateRequest = { [K in keyof JobAlertCreateRequest]?: JobAlertCreateRequest[K] | null }

export interface ApplicationReminder {
  id: string
  application_id: string
  remind_at: string
  note: string | null
  sent_at: string | null
  created_at: string
}

export interface ReminderCreateRequest {
  remind_at: string
  note?: string | null
}

export type InterviewFormat = 'phone' | 'video' | 'onsite' | 'take_home' | 'other'

export interface ApplicationInterview {
  id: string
  application_id: string
  round_name: string
  interview_format: InterviewFormat
  starts_at: string
  duration_minutes: number
  timezone: string
  location: string | null
  interviewers: string[]
  notes: string | null
  created_at: string
  updated_at: string
}

export interface InterviewCreateRequest {
  round_name: string
  interview_format: InterviewFormat
  starts_at: string
  duration_minutes?: number
  timezone?: string
  location?: string | null
  interviewers?: string[]
  notes?: string | null
}

export type InterviewUpdateRequest = { [K in keyof InterviewCreateRequest]?: InterviewCreateRequest[K] | null }

export interface TrackerCompany {
  id: string
  name: string
  website: string | null
  notes: string | null
  created_at: string
}

export interface TrackerCompanyCreateRequest {
  name: string
  website?: string | null
  notes?: string | null
}

export type TrackerCompanyUpdateRequest = { [K in keyof TrackerCompanyCreateRequest]?: TrackerCompanyCreateRequest[K] | null }

export interface TrackerContact {
  id: string
  company_id: string | null
  name: string
  role_title: string | null
  email: string | null
  phone: string | null
  linkedin_url: string | null
  notes: string | null
  created_at: string
  updated_at: string
}

export interface TrackerContactCreateRequest {
  company_id?: string | null
  name: string
  role_title?: string | null
  email?: string | null
  phone?: string | null
  linkedin_url?: string | null
  notes?: string | null
}

export type TrackerContactUpdateRequest = { [K in keyof TrackerContactCreateRequest]?: TrackerContactCreateRequest[K] | null }

export type OutreachChannel = 'email' | 'linkedin'
export type OutreachPurpose = 'referral_request' | 'follow_up' | 'thank_you' | 'networking'

export interface OutreachDraftRequest {
  application_id: string
  contact_id?: string | null
  channel?: OutreachChannel
  purpose?: OutreachPurpose
  additional_context?: string | null
}

export interface OutreachDraftResponse {
  application_id: string
  contact_id: string | null
  recipient_name: string | null
  recipient_role: string | null
  company_name: string
  role_title: string
  stage: string
  channel: OutreachChannel
  purpose: OutreachPurpose
  subject: string
  body: string
  placeholders: string[]
  editable: boolean
  sent: boolean
}

export interface EmailStatusEvidence {
  signal: string
  source: string
}

export interface EmailStatusParseRequest {
  raw_email: string
}

export interface EmailStatusParseResponse {
  status: string | null
  company: string | null
  role: string | null
  confidence: number
  company_confidence: number
  role_confidence: number
  evidence: EmailStatusEvidence[]
  requires_review: boolean
}

export interface EmailDocumentResponse {
  status: 'accepted'
  recipient: 'verified_account_email'
  retry_behavior: 'provider_idempotent' | 'smtp_best_effort'
}

export interface DocumentEmailDeliveryStatus {
  id: string
  status: 'pending' | 'processing' | 'accepted' | 'failed'
  attempts: number
  retryable: boolean
  accepted_at: string | null
}

// ------------------------------------------------------------------ //
//  Interview Prep types                                              //
// ------------------------------------------------------------------ //

export interface InterviewQuestion {
  category: 'behavioral' | 'technical' | 'motivational' | 'difficult'
  question: string
  what_interviewer_assesses: string
  star_hint: string | null
  /** Present on screening-prep sessions generated after the B11b rollout. */
  ideal_response_outline?: string[]
  spoken_answer_tip?: string
  recommended_seconds?: number
}

export interface InterviewPrepResponse {
  id: string
  user_id: string | null
  resume_id: string
  job_description: string | null
  company_name: string | null
  role_title: string | null
  questions: InterviewQuestion[]
  generation_job_id: string | null
  created_at: string
  updated_at: string
}

export interface GenerateInterviewPrepRequest {
  resume_id: string
  job_description?: string
  company_name?: string
  role_title?: string
}

export interface GenerateInterviewPrepApiResponse {
  success: boolean
  job_id: string
  prep_id: string
  message: string
}

export type InterviewSimulationMode = 'coach' | 'mock'

export interface InterviewSimulationAnswer {
  question_index: number
  answer: string
}

export interface InterviewSimulationFeedback {
  question_index: number
  score: number
  strengths: string[]
  improvements: string[]
  suggested_outline: string[]
}

export interface EvaluateInterviewSimulationRequest {
  mode: InterviewSimulationMode
  answers: InterviewSimulationAnswer[]
}

export interface EvaluateInterviewSimulationResponse {
  mode: InterviewSimulationMode
  feedback: InterviewSimulationFeedback[]
  average_score: number
  overall_feedback: string
}

// Feature 43 — Resume View Analytics
export interface DayCount {
  date: string   // "YYYY-MM-DD"
  count: number
}
export interface CountryCount {
  country_code: string | null
  count: number
}
export interface ReferrerCount {
  referrer: string | null
  count: number
}
export interface ResumeAnalytics {
  total_views: number
  views_last_7_days: number
  views_last_30_days: number
  views_by_day: DayCount[]
  views_by_country: CountryCount[]
  views_by_referrer: ReferrerCount[]
  first_viewed_at: string | null
  last_viewed_at: string | null
}

// ------------------------------------------------------------------ //
//  Zotero / Mendeley types (Feature 42)                              //
// ------------------------------------------------------------------ //

export interface ZoteroStatusResponse {
  connected: boolean
  username: string | null
  user_id: string | null
}

export interface MendeleyStatusResponse {
  connected: boolean
  name: string | null
}

export interface ZoteroCollection {
  key: string
  name: string
}

export interface ZoteroCollectionsResponse {
  collections: ZoteroCollection[]
}

export interface ZoteroImportResponse {
  success: boolean
  entries_count: number
  bibtex: string
  message: string
  source: ReferenceLibrarySource
}

export interface MendeleyImportResponse {
  success: boolean
  entries_count: number
  bibtex: string
  message: string
  source: ReferenceLibrarySource
}

export interface ReferenceLibrarySource {
  provider: 'zotero' | 'mendeley'
  scope: 'library' | 'collection' | 'group'
  scope_id: string | null
  filename: 'references.bib'
  read_only: true
  synced_at: string
}

// ------------------------------------------------------------------ //
//  Batch Tailor (Feature 75)                                         //
// ------------------------------------------------------------------ //

export interface BatchJobItem {
  company_name: string
  role_title: string
  job_description: string
  job_url?: string
}

export interface BatchTailorRequest {
  resume_id: string
  jobs: BatchJobItem[]
}

export interface BatchTailorResponse {
  batch_id: string
  job_ids: string[]
}

export interface BatchJobStatus {
  job_id: string
  company_name: string
  role_title: string
  status: string
  variant_resume_id?: string
}

export interface BatchStatusResponse {
  batch_id: string
  status: string
  jobs: BatchJobStatus[]
}

// ------------------------------------------------------------------ //
//  Translation (Feature 44)                                          //
// ------------------------------------------------------------------ //

export interface TranslateResumeRequest {
  resume_id: string
  target_language: string   // e.g. "French"
  language_code: string     // e.g. "fr"
}

export interface TranslateResumeResponse {
  success: boolean
  variant_resume_id: string
  cached: boolean
}

// ------------------------------------------------------------------ //
//  Section Reorder (Feature 53)                                       //
// ------------------------------------------------------------------ //

export interface ReorderSectionsRequest {
  resume_latex: string
  job_description?: string
  career_stage?: string        // "entry_level" | "mid" | "senior" | "executive"
  forced_order?: string[]      // When set, backend skips LLM and applies this order directly
}

export interface ReorderSectionsResponse {
  current_order: string[]
  suggested_order: string[]
  rationale: string
  reordered_latex: string
  cached: boolean
}

// ------------------------------------------------------------------ //
//  Publications (Feature 58)                                          //
// ------------------------------------------------------------------ //

export interface GeneratePublicationsRequest {
  source?: string          // "orcid" only for MVP
  identifier: string       // ORCID ID: 0000-0000-0000-0000
  year_from?: number | null
  year_to?: number | null
  pub_types?: string[]     // ["journal", "conference", "preprint", "book_chapter"]
  citation_style?: 'cv' | 'apa' | 'ieee'
}

export interface PublicationOut {
  title: string
  authors: string[]
  venue: string
  year: number | null
  doi: string | null
  url: string | null
  pub_type: string
  latex_entry: string
}

export interface GeneratePublicationsResponse {
  publications: PublicationOut[]
  latex_section: string
  cached: boolean
}

// ------------------------------------------------------------------ //
//  Team Workspaces (Feature 66)                                       //
// ------------------------------------------------------------------ //

export interface WorkspaceResponse {
  id: string
  name: string
  owner_id: string
  plan_id: string
  max_members: number
  member_count: number
  resume_count: number
  created_at: string
}

export interface WorkspaceMemberResponse {
  user_id: string
  email?: string
  name?: string
  role: string
  invited_at?: string
  joined_at?: string
}

export interface WorkspaceDetailResponse extends WorkspaceResponse {
  members: WorkspaceMemberResponse[]
}

export interface WorkspaceResumeItem {
  id: string
  title: string
  owner_id: string
  shared_by?: string
  shared_at: string
  opened_at?: string | null
  opened_actor?: 'candidate' | null
  opened_source?: 'candidate_self' | null
  downloaded_at?: string | null
  downloaded_actor?: 'candidate' | null
  downloaded_source?: 'candidate_self' | null
}

// ------------------------------------------------------------------ //
//  Recruiter Notes (Feature 73)                                       //
// ------------------------------------------------------------------ //

export interface RecruiterNoteResponse {
  id: string
  workspace_id: string
  resume_id: string
  author_id: string
  author_name?: string
  author_email?: string
  content: string
  created_at: string
  updated_at: string
}

// ------------------------------------------------------------------ //
//  Resume Comments (Feature 74)                                       //
// ------------------------------------------------------------------ //

export interface CommentResponse {
  id: string
  resume_id: string
  workspace_id?: string
  author_id: string
  author_name?: string
  author_email?: string
  content: string
  line_number?: number
  section_tag?: string
  resolved: boolean
  created_at: string
  updated_at: string
  mentions: CommentMention[]
}

export interface CommentMention {
  user_id: string
  display_name: string
}

export interface CommentMentionParticipant extends CommentMention {
  email?: string | null
}

// ------------------------------------------------------------------ //
//  Portfolio (Features 67 & 68)                                       //
// ------------------------------------------------------------------ //

export interface PublicResumeOut {
  id: string
  title: string
  created_at: string
  updated_at: string
  accessible_text: string
}

export interface PortfolioResponse {
  username: string
  name?: string
  tagline?: string
  theme: string
  resumes: PublicResumeOut[]
}

export interface PortfolioSetupRequest {
  public_username: string
  portfolio_enabled?: boolean
  theme?: string
  tagline?: string
}

export interface PortfolioSetupResponse {
  public_username: string
  portfolio_enabled: boolean
  theme: string
  tagline?: string
  portfolio_url: string
}

export interface UsernameAvailabilityResponse {
  username: string
  available: boolean
}

export interface GeneratePortfolioResponse {
  portfolio_url: string
}

// ── Career Path (Feature 80) ───────────────────────────────────────────────

export interface CareerRoleResponse {
  id: string
  title: string
  level: string
  industry: string
  required_skills: string[]
  typical_yoe_min?: number | null
  typical_yoe_max?: number | null
}

export interface CareerAnalysisResponse {
  id: string
  resume_id: string
  target_role_id?: string | null
  target_role_freetext?: string | null
  current_skills: string[]
  gap_skills: string[]
  skill_taxonomy?: string | null
  skill_taxonomy_language?: string | null
  skill_taxonomy_mappings?: CareerSkillTaxonomyMapping[] | null
  path_role_ids?: string[] | null
  timeline_months?: number | null
  llm_analysis?: string | null
  created_at: string
  path_roles?: CareerRoleResponse[] | null
  target_role?: CareerRoleResponse | null
}

export interface CareerSkillTaxonomyMapping {
  input: string
  preferred_label: string
  uri?: string | null
  matched: boolean
}

export interface CareerSkillSearchResult {
  uri: string
  preferred_label: string
  alternative_labels: string[]
  language: string
}

export interface CareerSkillSearchResponse {
  taxonomy: string
  language: string
  results: CareerSkillSearchResult[]
}

// ── Tenant / White-Label (Feature 85) ─────────────────────────────────────────

export interface TenantResponse {
  id: string
  slug: string
  name: string
  logo_url?: string | null
  primary_color?: string | null
  custom_domain?: string | null
  domain_verified: boolean
  plan_id: string
  max_members: number
  active: boolean
  owner_id: string
  created_at: string
  branding?: TenantBrandingSummary | null
}

export interface MemberResponse {
  user_id: string
  email: string
  name?: string | null
  role: string
  joined_at: string
}

export interface TenantTrendPoint {
  date: string
  members_joined: number
  submissions: number
  active_members: number
}

export type TenantTrendPeriod = 7 | 30 | 90

export interface TenantActivationStats {
  submitted: number
  opened: number
  downloaded: number
  submitting_members: number
  activation_rate: number
}

export interface TenantSuppressionStats {
  minimum_cohort_size: number
  suppressed_cohorts: number
  cohort_breakdown_visible: boolean
  note: string
}

export interface TenantStats {
  /** Retained for older callers; equal to seats_used. */
  member_count: number
  seats_used: number
  seats_available: number
  seat_limit: number
  seat_utilization: number
  invited_members: number
  pending_invites_available: boolean
  accepted_members: number
  active_members: number
  active_members_window_days: number
  cohort_count: number
  cohort_member_count: number
  cohorts_with_submissions: number
  submission_count: number
  activation: TenantActivationStats
  trends: Record<'7' | '30' | '90', TenantTrendPoint[]>
  suppression: TenantSuppressionStats
  generated_at: string
}

export interface TenantBillingPlan {
  plan_id: string
  name: string
  max_seats: number
  tenant_status: 'active' | 'inactive'
  status_source: 'tenant_record'
}

export interface TenantBillingSeats {
  active: number
  invited: number | null
  available: number
  used: number
  max: number
  utilization_percent: number
  over_capacity: number
  invited_available: boolean
  invited_reason?: string | null
  basis: 'active_and_invited' | 'active_only'
}

export interface TenantBillingInviteConversion {
  available: boolean
  reason?: string | null
  minimum_cohort_size: number
  accepted: number | null
  invited: number | null
  conversion_percent: number | null
}

export interface TenantBillingSubscription {
  available: boolean
  status: string | null
  renewal_at: string | null
  reason?: string | null
  detail?: string | null
}

export interface TenantBillingUpgrade {
  cta_visible: boolean
  threshold_percent: number
  threshold_seats: number
  utilization_percent: number
  target_plan_id: string | null
  target_plan_name: string | null
  cta_label: string | null
  reason: string
}

export interface TenantBillingMapping {
  seats: { status: string; source: string }
  subscription: { status: string; reason: string }
  team_seats: { status: string; reason: string; detail?: string }
}

export interface TenantBilling {
  tenant_id: string
  generated_at: string
  plan: TenantBillingPlan
  seats: TenantBillingSeats
  invite_conversion: TenantBillingInviteConversion
  subscription: TenantBillingSubscription
  upgrade: TenantBillingUpgrade
  mapping: TenantBillingMapping
}

export interface TenantUpgradeIntentResponse {
  recorded: boolean
  action: string
  tenant_id: string
  target_plan_id: string | null
  target_plan_name: string | null
  threshold_percent: number
  utilization_percent: number
  message: string
}

export interface TenantInvitationResponse {
  email: string
  role: string
  expires_in_seconds: number
  cohort_id?: string | null
  invite_preview_url?: string | null
  message: string
}

export interface TenantCohort {
  id: string
  name: string
  member_count: number
  resume_count: number
  created_at: string
  progress?: TenantCohortProgress | null
}

export interface TenantCohortProgressSuppression {
  suppressed: boolean
  reason: string | null
  minimum_cohort_size: number
  minimum_submissions: number
  cohort_size: number
  submissions: number
  note: string
}

export interface TenantCohortFunnel {
  submitted: number
  candidate_opened: number
  candidate_downloaded: number
  reviewed: number
}

export interface TenantCohortProgress {
  cohort_id: string
  generated_at: string
  suppressed: boolean
  suppression: TenantCohortProgressSuppression
  submissions: number
  reviewed: number | null
  unreviewed: number | null
  reviewer_count: number | null
  reviewer_actions: number | null
  reviewer_coverage: number | null
  median_time_to_review_hours: number | null
  stale_submissions: number | null
  stale_after_days: number
  funnel: TenantCohortFunnel | null
}

export interface CohortEngagementTrendPoint {
  date: string
  submissions: number
  reviewed: number
  reviewer_actions: number
}

export interface TenantCohortEngagement {
  cohort_id: string
  generated_at: string
  summary: TenantCohortProgress
  trends: Record<string, CohortEngagementTrendPoint[]> | null
}

export interface CohortSubmission {
  resume_id: string
  title: string
  student_user_id: string
  student_email: string
  student_name?: string | null
  started_at: string
  opened_at?: string | null
  opened_actor?: 'candidate' | null
  opened_source?: 'candidate_self' | null
  downloaded_at?: string | null
  downloaded_actor?: 'candidate' | null
  downloaded_source?: 'candidate_self' | null
}

export interface DomainVerifyResponse {
  domain: string
  verified: boolean
  branding?: TenantBrandingSummary | null
  txt_record_name: string
  txt_record_value: string
  instructions: string
}

export type TenantDomainHealthStatus =
  | 'not_configured'
  | 'unverified'
  | 'healthy'
  | 'stale'
  | 'unhealthy'

export type TenantDomainErrorClass = 'txt_missing' | 'dns_unavailable'

export interface TenantDomainHealthHistoryEntry {
  id: string
  domain: string
  event_type: 'verified' | 'failed' | 'error' | 'removed'
  error_class: TenantDomainErrorClass | null
  checked_at: string
}

export interface TenantDomainHealthWarning {
  code: string
  severity: 'warning' | 'critical'
  message: string
  error_class?: TenantDomainErrorClass | null
}

export interface TenantDomainExpiryHealth {
  domain_expires_at: string | null
  certificate_expires_at: string | null
  domain_state: 'unknown' | 'valid' | 'expiring' | 'expired'
  certificate_state: 'unknown' | 'valid' | 'expiring' | 'expired'
  domain_days_until_expiry: number | null
  certificate_days_until_expiry: number | null
}

export interface TenantDomainHealthResponse {
  tenant_id: string
  domain: string | null
  status: TenantDomainHealthStatus
  verified: boolean
  verified_at: string | null
  last_checked_at: string | null
  last_success_at: string | null
  verification_age_days: number | null
  stale_after_days: number
  history: TenantDomainHealthHistoryEntry[]
  warnings: TenantDomainHealthWarning[]
  expiry: TenantDomainExpiryHealth
  generated_at: string
}

export type TenantBenchmarkOptInState = 'opted_in' | 'opted_out' | 'unknown'

export interface TenantBenchmarkOptInResponse {
  tenant_id: string
  opted_in: boolean | null
  state: TenantBenchmarkOptInState
  updated_at: string | null
}

export interface AdminTenantDomainHealthSummary {
  status: TenantDomainHealthStatus
  verified: boolean
  last_checked_at: string | null
  verified_at: string | null
  last_success_at: string | null
}

export interface AdminTenantOverviewItem {
  tenant_id: string
  slug: string
  name: string
  plan_id: string
  active: boolean
  accepted_members: number
  active_members: number
  active_members_window_days: number
  cohort_count: number
  workspace_count: number
  cohort_member_count: number
  cohorts_with_submissions: number
  submission_count: number
  resume_count: number
  seats_used: number
  seat_limit: number
  seats_available: number
  seat_utilization: number
  activation: TenantActivationStats
  domain_health: AdminTenantDomainHealthSummary
}

export interface AdminTenantOverviewResponse {
  generated_at: string
  items: AdminTenantOverviewItem[]
  total: number
  limit: number
  offset: number
  has_more: boolean
}

export interface AdminTenantBenchmarkTotals {
  seats_used: number
  seat_limit: number
  seats_available: number
  accepted_members: number
  active_members: number
  cohort_count: number
  cohort_member_count: number
  cohorts_with_submissions: number
  submission_count: number
  resume_count: number
  submitted: number
  opened: number
  downloaded: number
  submitting_members: number
}

export interface AdminTenantBenchmarkAverages {
  seats_used: number
  seat_limit: number
  seats_available: number
  seat_utilization: number
  accepted_members: number
  active_members: number
  cohort_count: number
  submission_count: number
  activation_rate: number
}

export interface AdminTenantBenchmarkRates {
  seat_utilization: number
  activation_rate: number
}

export interface AdminTenantBenchmarkPercentiles {
  seat_utilization: { p50: number; p90: number }
  submission_count: { p50: number; p90: number }
  accepted_members: { p50: number; p90: number }
}

export interface AdminTenantBenchmarkMetrics {
  tenant_count: number
  distinct_user_count: number
  totals: AdminTenantBenchmarkTotals
  averages: AdminTenantBenchmarkAverages
  rates: AdminTenantBenchmarkRates
  percentiles: AdminTenantBenchmarkPercentiles
}

export interface AdminTenantBenchmarkGroup extends AdminTenantBenchmarkMetrics {
  plan_id: string
}

export interface AdminTenantBenchmarkSuppression {
  suppressed: boolean
  reason: string | null
  minimum_tenants: number
  minimum_distinct_users: number
  suppressed_groups: number
  groups_suppressed: number
  complementary_suppressed_groups: number
  note: string
}

export interface AdminTenantBenchmarkResponse {
  generated_at: string
  read_only: boolean
  group_by: 'plan_id'
  minimum_cohort: {
    tenants: number
    distinct_users: number
  }
  suppressed: boolean
  suppression: AdminTenantBenchmarkSuppression
  summary: AdminTenantBenchmarkMetrics | null
  groups: AdminTenantBenchmarkGroup[]
}

export interface CurrentContextResponse {
  tenant: {
    id: string
    slug: string
    name: string
    logo_url?: string | null
    primary_color?: string | null
    custom_domain?: string | null
    plan_id: string
    max_members: number
  } | null
}


// ── Feature 87 — One-Click Application types ─────────────────────────────────

export interface DetectPlatformResponse {
  platform: 'greenhouse' | 'lever' | 'unknown'
  company: string | null
  job_id: string | null
}

export interface JobPreviewResponse {
  platform: string
  company: string
  job_id?: string
  posting_id?: string
  title: string
  location: string
  team?: string
  apply_url: string
}

export interface GreenhouseApplyRequest {
  job_url: string
  resume_id: string
  first_name: string
  last_name: string
  email: string
  phone: string
  cover_letter?: string
}

export interface LeverApplyRequest {
  job_url: string
  resume_id: string
  name: string
  email: string
  phone: string
  org?: string
  cover_letter?: string
}

export interface ApplicationSubmission {
  id: string
  user_id: string
  resume_id: string | null
  job_tracker_id: string | null
  platform: string
  platform_job_id: string | null
  application_url: string
  job_title: string | null
  company_name: string | null
  status: 'pending' | 'submitted' | 'failed'
  submitted_at: string | null
  error_message: string | null
  created_at: string
}

// ── Feature 88 — Compile Error History ───────────────────────────────────────

export interface ErrorHistorySummary {
  error_type: string
  count: number
  last_seen: string
  last_resume_id: string | null
  last_resume_title: string | null
  example_line: string
  resolved: boolean
}

// ── Feature 90 — Canva / Figma Export ────────────────────────────────────────

export interface CanvaElement {
  type: 'HEADING' | 'TEXT' | 'DIVIDER'
  text: string
  style: Record<string, unknown>
}

export interface CanvaResumeExport {
  type: 'DESIGN'
  elements: CanvaElement[]
}

export interface FigmaEntry {
  heading: string
  subheading: string
  date: string
  bullets: string[]
}

export interface FigmaSection {
  title: string
  entries: FigmaEntry[]
}

export interface FigmaResumeExport {
  sections: FigmaSection[]
}
