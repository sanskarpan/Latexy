/**
 * Pure URL builders for pre-filtered PostHog session-replay triage links.
 *
 * This module intentionally has no browser, SDK, or environment access: callers
 * pass the configured project id, UI host, and active date range, so every link
 * can be unit tested and audited. Nothing here ever carries a token, an email,
 * or document content — the filter values are low-cardinality enums and
 * already-templated route paths only.
 *
 * The generated URLs point at the replay home (`/replay/home`) with a `filters`
 * search param whose JSON follows PostHog's universal recording-filters shape
 * (`RecordingUniversalFilters`). PostHog fills any omitted defaults (such as the
 * minimum active-seconds filter and `filter_test_accounts`) on load.
 */

export const DEFAULT_POSTHOG_UI_HOST = 'https://us.posthog.com'

/** Sessions kept only when they contain more active seconds than this. */
export const LONG_SESSION_MIN_ACTIVE_SECONDS = 120

export interface ReplayLinkConfig {
  /** PostHog numeric project id (e.g. `756020`). */
  projectId: string
  /** PostHog app host, without a trailing slash. */
  uiHost?: string
  /** Selected admin date range, in whole days; encoded as a relative `date_from`. */
  days: number
}

export interface ReplayEventFilter {
  id: string
  type: 'events'
  order: number
  name: string
}

export interface ReplayPropertyFilter {
  key: string
  operator: 'exact' | 'icontains'
  type: 'event' | 'person' | 'log_entry'
  value: string | string[]
}

export interface ReplayDurationFilter {
  key: 'active_seconds' | 'duration' | 'inactive_seconds'
  operator: 'gt' | 'lt'
  type: 'recording'
  value: number
}

export interface ReplayUniversalFilter {
  date_from: string
  date_to: null
  duration?: ReplayDurationFilter[]
  filter_group: {
    type: 'AND'
    values: Array<{
      type: 'AND'
      values: Array<ReplayEventFilter | ReplayPropertyFilter>
    }>
  }
}

export interface ReplayTriageLink {
  label: string
  href: string
}

export interface ReplayTriageLinks {
  checkoutFailures: string
  jsErrors: string
  longSessions: string
  routes: ReplayTriageLink[]
  plans: ReplayTriageLink[]
}

/**
 * Routes surfaced for route-specific triage. Paths are the sanitized values the
 * analytics boundary already sends to PostHog (`sanitizeAnalyticsPath`), so a
 * link never exposes a résumé, share, or workspace id. Document, share,
 * portfolio, and guest-editor surfaces are deliberately absent: replay is
 * blocked there, so a triage link would only return an empty list.
 */
export const REPLAY_TRIAGE_ROUTES: ReadonlyArray<{ label: string; path: string }> = [
  { label: 'Dashboard', path: '/dashboard' },
  { label: 'Templates', path: '/templates' },
  { label: 'Tracker', path: '/tracker' },
  { label: 'Billing', path: '/billing' },
  { label: 'Pricing', path: '/pricing' },
  { label: 'Settings', path: '/settings' },
]

/** Plan families surfaced for plan-specific triage, matching the `plan` person property. */
export const REPLAY_TRIAGE_PLANS: ReadonlyArray<{ label: string; key: string }> = [
  { label: 'Free', key: 'free' },
  { label: 'Basic', key: 'basic' },
  { label: 'Pro', key: 'pro' },
  { label: 'BYOK', key: 'byok' },
  { label: 'Team', key: 'team' },
]

function baseFilter(config: ReplayLinkConfig): ReplayUniversalFilter {
  return {
    date_from: `-${config.days}d`,
    date_to: null,
    filter_group: { type: 'AND', values: [{ type: 'AND', values: [] }] },
  }
}

function andGroup(values: Array<ReplayEventFilter | ReplayPropertyFilter>): ReplayUniversalFilter['filter_group'] {
  return { type: 'AND', values: [{ type: 'AND', values }] }
}

/**
 * Build a replay-home URL for the configured project and date range, applying
 * `overrides` on top of the default universal filter and URL-encoding the
 * resulting JSON into the `filters` search param.
 */
export function buildReplayUrl(
  config: ReplayLinkConfig,
  overrides: Partial<ReplayUniversalFilter> = {},
): string {
  const host = (config.uiHost ?? DEFAULT_POSTHOG_UI_HOST).replace(/\/+$/, '')
  const filters: ReplayUniversalFilter = { ...baseFilter(config), ...overrides }
  const encoded = encodeURIComponent(JSON.stringify(filters))
  return `${host}/project/${config.projectId}/replay/home?filters=${encoded}`
}

/** Replays that fired a `checkout_failed` event. */
export function checkoutFailureReplayUrl(config: ReplayLinkConfig): string {
  return buildReplayUrl(config, {
    filter_group: andGroup([{ id: 'checkout_failed', type: 'events', order: 0, name: 'checkout_failed' }]),
  })
}

/** Replays with a browser console error. */
export function jsErrorReplayUrl(config: ReplayLinkConfig): string {
  return buildReplayUrl(config, {
    filter_group: andGroup([{ key: 'level', operator: 'exact', type: 'log_entry', value: ['error'] }]),
  })
}

/** Replays that visited a given (already-sanitized) route path. */
export function routeReplayUrl(config: ReplayLinkConfig, path: string): string {
  return buildReplayUrl(config, {
    filter_group: andGroup([{ key: '$current_url', operator: 'icontains', type: 'event', value: path }]),
  })
}

/** Replays from users on a given plan family, via the `plan` person property. */
export function planReplayUrl(config: ReplayLinkConfig, plan: string): string {
  return buildReplayUrl(config, {
    filter_group: andGroup([{ key: 'plan', operator: 'exact', type: 'person', value: [plan] }]),
  })
}

/** Replays longer than `minActiveSeconds` of active time. */
export function longSessionReplayUrl(
  config: ReplayLinkConfig,
  minActiveSeconds: number = LONG_SESSION_MIN_ACTIVE_SECONDS,
): string {
  return buildReplayUrl(config, {
    duration: [{ key: 'active_seconds', operator: 'gt', type: 'recording', value: minActiveSeconds }],
  })
}

/** Every pre-filtered triage link for the admin Analytics tab. */
export function replayTriageLinks(config: ReplayLinkConfig): ReplayTriageLinks {
  return {
    checkoutFailures: checkoutFailureReplayUrl(config),
    jsErrors: jsErrorReplayUrl(config),
    longSessions: longSessionReplayUrl(config),
    routes: REPLAY_TRIAGE_ROUTES.map((route) => ({
      label: route.label,
      href: routeReplayUrl(config, route.path),
    })),
    plans: REPLAY_TRIAGE_PLANS.map((plan) => ({
      label: plan.label,
      href: planReplayUrl(config, plan.key),
    })),
  }
}

/* -------------------------------------------------------------------------- */
/*  Product feedback replay/person links (issue #2160)                        */
/* -------------------------------------------------------------------------- */

export type FeedbackLinkUnavailableReason =
  | 'project_not_configured'
  | 'no_consent'
  | 'missing_session'
  | 'missing_submitter'
  | 'invalid_session'
  | 'invalid_submitter'

export type FeedbackLinkState =
  | {
      status: 'available'
      href: string
      reason: null
      message: string
    }
  | {
      status: 'unavailable'
      href: null
      reason: FeedbackLinkUnavailableReason
      message: string
    }

export interface FeedbackLinkInput {
  /** Configured public PostHog project/date range, or null when unavailable. */
  config: ReplayLinkConfig | null
  /** Whether the submitter granted first-party analytics/replay consent. */
  analyticsConsentGranted: boolean
  /** Consent-verified opaque analytics session id, when retained. */
  analyticsSessionId?: string | null
  /** Submitter account id, only for the person-investigation link. */
  submitterUserId?: string | null
}

const POSTHOG_PROJECT_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/
const FEEDBACK_OPAQUE_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/
const FEEDBACK_UUID_PATTERN =
  /^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$/
const FEEDBACK_PERSON_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/
const FEEDBACK_SECRET_PREFIX = /^(?:phc_|phx_|sk-|sk_|bearer|ghp_|github_pat_|xox[a-z]-)/i

function safeFeedbackProjectId(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const id = value.trim()
  if (!id || !POSTHOG_PROJECT_ID_PATTERN.test(id) || FEEDBACK_SECRET_PREFIX.test(id)) return null
  return id
}

function safeFeedbackHost(value: string | undefined): string {
  const raw = (value ?? DEFAULT_POSTHOG_UI_HOST).trim().replace(/\/+$/, '')
  if (!raw) return DEFAULT_POSTHOG_UI_HOST
  try {
    const url = new URL(raw)
    if (url.protocol !== 'https:' && url.protocol !== 'http:') return DEFAULT_POSTHOG_UI_HOST
    if (url.username || url.password || url.search || url.hash) return DEFAULT_POSTHOG_UI_HOST
    const path = url.pathname.replace(/\/+$/, '')
    return `${url.origin}${path}`
  } catch {
    return DEFAULT_POSTHOG_UI_HOST
  }
}

export function normalizeFeedbackSessionId(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const id = value.trim()
  if (!id || !FEEDBACK_OPAQUE_ID_PATTERN.test(id)) return null
  if (FEEDBACK_SECRET_PREFIX.test(id) || id.includes('@')) return null
  return id
}

export function normalizeFeedbackSubmitterId(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const id = value.trim()
  if (!id || !FEEDBACK_PERSON_ID_PATTERN.test(id)) return null
  if (FEEDBACK_SECRET_PREFIX.test(id) || id.includes('@')) return null
  if (id.includes('-')) {
    return FEEDBACK_UUID_PATTERN.test(id) ? id : null
  }
  return id
}

function projectFeedbackConfig(input: FeedbackLinkInput):
  | { ok: true; projectId: string; host: string; days: number }
  | { ok: false; state: FeedbackLinkState } {
  const projectId = input.config ? safeFeedbackProjectId(input.config.projectId) : null
  if (!input.config || !projectId) {
    return {
      ok: false,
      state: {
        status: 'unavailable',
        href: null,
        reason: 'project_not_configured',
        message: 'PostHog project is not configured; replay and person links are unavailable.',
      },
    }
  }
  if (!input.analyticsConsentGranted) {
    return {
      ok: false,
      state: {
        status: 'unavailable',
        href: null,
        reason: 'no_consent',
        message: 'Replay and person links are unavailable because analytics consent was not granted.',
      },
    }
  }
  return {
    ok: true,
    projectId,
    host: safeFeedbackHost(input.config.uiHost),
    days: Number.isFinite(input.config.days) && input.config.days > 0 ? Math.min(90, Math.round(input.config.days)) : 30,
  }
}

/**
 * Session-replay link for one feedback row. Requires configured project,
 * explicit analytics consent and a valid retained session id; otherwise an
 * explicit unavailable state is returned rather than an empty link.
 */
export function feedbackReplayLink(input: FeedbackLinkInput): FeedbackLinkState {
  const project = projectFeedbackConfig(input)
  if (!project.ok) return project.state
  if (input.analyticsSessionId == null || String(input.analyticsSessionId).trim() === '') {
    return {
      status: 'unavailable',
      href: null,
      reason: 'missing_session',
      message: 'No consented replay session is attached to this feedback.',
    }
  }
  const sessionId = normalizeFeedbackSessionId(input.analyticsSessionId)
  if (!sessionId) {
    return {
      status: 'unavailable',
      href: null,
      reason: 'invalid_session',
      message: 'The attached replay session id is not a valid opaque identifier.',
    }
  }
  const config: ReplayLinkConfig = {
    projectId: project.projectId,
    uiHost: project.host,
    days: project.days,
  }
  const href = buildReplayUrl(config, {
    filter_group: andGroup([
      { key: '$session_id', operator: 'exact', type: 'event', value: [sessionId] },
    ]),
  })
  return {
    status: 'available',
    href,
    reason: null,
    message: 'Open consented session replay for this feedback.',
  }
}

/**
 * PostHog person-investigation link. The submitter id is only included when
 * analytics consent is recorded and the id is a bounded safe identifier.
 */
export function feedbackPersonLink(input: FeedbackLinkInput): FeedbackLinkState {
  const project = projectFeedbackConfig(input)
  if (!project.ok) return project.state
  if (input.submitterUserId == null || String(input.submitterUserId).trim() === '') {
    return {
      status: 'unavailable',
      href: null,
      reason: 'missing_submitter',
      message: 'No submitter account is associated with this feedback.',
    }
  }
  const submitterId = normalizeFeedbackSubmitterId(input.submitterUserId)
  if (!submitterId) {
    return {
      status: 'unavailable',
      href: null,
      reason: 'invalid_submitter',
      message: 'The submitter id is not a valid bounded identifier.',
    }
  }
  const href = `${project.host}/project/${encodeURIComponent(project.projectId)}/persons?search=${encodeURIComponent(submitterId)}`
  return {
    status: 'available',
    href,
    reason: null,
    message: 'Open the submitter person search in PostHog.',
  }
}
