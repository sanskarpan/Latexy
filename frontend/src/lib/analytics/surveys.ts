/**
 * Privacy-safe client helpers for in-app NPS/CSAT surveys (issue #2159).
 *
 * The prompt never renders a free-text field and never sends survey answers to
 * PostHog. It is gated by the shared analytics consent state (granted only) and
 * is hidden on document/editor/public surfaces. Response writes carry only the
 * allowlisted payload plus the existing opaque first-party consent identifiers
 * so the backend can verify the latest consent decision at write time.
 */

import type { EligibleSurvey, SurveyKind } from '@/lib/api-client'

export const SURVEYS_ELIGIBLE_PATH = '/surveys/eligible'

export type SurveySurface =
  | 'app'
  | 'dashboard'
  | 'tracker'
  | 'settings'
  | 'templates'
  | 'billing'
  | 'byok'
  | 'account'
  | 'admin'

const SURFACE_BY_SEGMENT: Record<string, SurveySurface> = {
  dashboard: 'dashboard',
  tracker: 'tracker',
  settings: 'settings',
  templates: 'templates',
  billing: 'billing',
  byok: 'byok',
  account: 'account',
  admin: 'admin',
}

export const SURVEY_TRIGGER_EVENTS = [
  'page_view',
  'dashboard_view',
  'compile_completed',
  'optimization_completed',
  'export_completed',
  'session_start',
  'manual',
] as const

export const SURVEY_BLOCKED_SURFACE =
  /^\/(?:workspace|workspaces|try|r|u|share|portfolio)(?:\/|$)|(?:^|\/)editor(?:\/|$)/i

export const SURVEY_BLOCKED_PREFIXES = [
  '/workspace',
  '/workspaces',
  '/try',
  '/r',
  '/u',
  '/share',
  '/portfolio',
  '/editor',
] as const

export type SurveyConsent = 'granted' | 'denied' | null

export interface SurveyResponsePayload {
  survey_key?: string
  score: number
  trigger_event?: string
  surface?: string
  consent_anonymous_id?: string | null
  consent_session_id?: string | null
}

export function isSurveyBlockedSurface(pathname: string | null | undefined): boolean {
  const path = (pathname || '').split('?')[0].split('#')[0]
  if (!path) return false
  return SURVEY_BLOCKED_SURFACE.test(path)
}

/** Map a route to its allowlisted survey surface; unknown/marketing pages return null. */
export function surveySurfaceForPathname(
  pathname: string | null | undefined,
): SurveySurface | null {
  const path = (pathname || '').split('?')[0].split('#')[0]
  if (!path || isSurveyBlockedSurface(path)) return null
  const segment = path.split('/').filter(Boolean)[0]?.toLowerCase() || ''
  return SURFACE_BY_SEGMENT[segment] ?? null
}

/** Page-level trigger events relevant to the current route. */
export function surveyTriggersForSurface(surface: SurveySurface): string[] {
  return surface === 'dashboard' ? ['dashboard_view', 'page_view'] : ['page_view']
}

/**
 * Client-side gate before any eligible-survey request or display.
 * Both conditions must hold: authenticated user presence is checked by caller.
 */
export function canShowSurveys(
  consent: SurveyConsent,
  pathname: string | null | undefined,
  authenticated = true,
): boolean {
  return (
    authenticated &&
    consent === 'granted' &&
    !isSurveyBlockedSurface(pathname) &&
    surveySurfaceForPathname(pathname) !== null
  )
}

export function surveyScoreRange(kind: SurveyKind): { min: number; max: number } {
  return kind === 'nps' ? { min: 0, max: 10 } : { min: 1, max: 5 }
}

export function surveyScoreScale(kind: SurveyKind): number[] {
  const { min, max } = surveyScoreRange(kind)
  return Array.from({ length: max - min + 1 }, (_, index) => min + index)
}

export function isValidSurveyScore(kind: SurveyKind, score: unknown): score is number {
  if (typeof score !== 'number' || !Number.isInteger(score)) return false
  const { min, max } = surveyScoreRange(kind)
  return score >= min && score <= max
}

/** Pure builder for the only fields a survey response may send. */
export function buildSurveyResponsePayload(input: {
  surveyKey?: string | null
  score: number
  kind: SurveyKind
  triggerEvent?: string | null
  surface?: string | null
  anonymousId?: string | null
  sessionId?: string | null
}): SurveyResponsePayload | null {
  if (!isValidSurveyScore(input.kind, input.score)) return null
  const payload: SurveyResponsePayload = { score: input.score }
  const surveyKey = input.surveyKey?.trim()
  if (surveyKey) payload.survey_key = surveyKey.slice(0, 64)
  const trigger = input.triggerEvent?.trim()
  if (trigger) payload.trigger_event = trigger.slice(0, 64)
  const surface = input.surface?.trim()
  if (surface) payload.surface = surface.slice(0, 64)
  const anonymousId = input.anonymousId?.trim()
  if (anonymousId) payload.consent_anonymous_id = anonymousId.slice(0, 128)
  const sessionId = input.sessionId?.trim()
  if (sessionId) payload.consent_session_id = sessionId.slice(0, 128)
  return payload
}

export function buildSurveyDismissPayload(snoozeDays?: number | null): {
  snooze_days?: number
} {
  if (
    typeof snoozeDays === 'number' &&
    Number.isInteger(snoozeDays) &&
    snoozeDays >= 1 &&
    snoozeDays <= 365
  ) {
    return { snooze_days: snoozeDays }
  }
  return {}
}

export function surveyResponsePath(surveyId: string): string {
  return `/surveys/${encodeURIComponent(surveyId)}/responses`
}

export function surveyDismissPath(surveyId: string): string {
  return `/surveys/${encodeURIComponent(surveyId)}/dismiss`
}

export function surveyDisplayStorageKey(surveyId: string): string {
  return `latexy-survey-display:${surveyId}`
}

/** True while the local display counter is below the survey display cap. */
export function withinSurveyDisplayCap(count: number, cap: number): boolean {
  const normalizedCap = Number.isFinite(cap) && cap > 0 ? Math.floor(cap) : 1
  const normalizedCount = Number.isFinite(count) && count > 0 ? Math.floor(count) : 0
  return normalizedCount < normalizedCap
}

export function pickPromptSurvey(
  surveys: EligibleSurvey[] | null | undefined,
): EligibleSurvey | null {
  if (!Array.isArray(surveys) || surveys.length === 0) return null
  const candidate = surveys[0]
  if (
    !candidate ||
    typeof candidate.id !== 'string' ||
    typeof candidate.prompt !== 'string' ||
    (candidate.kind !== 'nps' && candidate.kind !== 'csat')
  ) {
    return null
  }
  return candidate
}
