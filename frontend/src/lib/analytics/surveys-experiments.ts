/**
 * Consent-gated survey/experiment exposure and completion transport (issue #2167).
 *
 * Only an opaque browser consent id, a bounded item type/id, an allowlisted
 * event name, an optional registered feature key, an allowlisted product
 * surface and an optional numeric score (0-10) leave the browser. No email,
 * name, account id, document text, prompt, token, URL, free-text survey
 * response or replay secret is read or sent by this module.
 *
 * Capture is blocked on document, share, portfolio and guest-editor surfaces
 * in addition to the shared analytics consent gate. The backend verifies the
 * latest first-party consent choice again and deduplicates per subject/item/
 * event/UTC-day.
 */

import { apiClient } from '@/lib/api-client'
import { consentAnonymousId, normalizeConsentIdentifier } from './consent'
import { readAnalyticsConsent } from './posthog'

export const POSTHOG_SURVEY_EXPERIMENT_EVENT_PATH = '/analytics/posthog/events'

export const SURVEY_EXPERIMENT_PLAN_FAMILIES = [
  'free',
  'basic',
  'pro',
  'byok',
  'team',
] as const

export const SURVEY_EXPERIMENT_EVENT_TYPES = [
  'exposure',
  'completion',
  'dismissal',
] as const

export const SURVEY_EXPERIMENT_SURFACES = [
  'app',
  'dashboard',
  'tracker',
  'settings',
  'templates',
  'billing',
  'pricing',
  'byok',
  'account',
  'admin',
  'other',
] as const

export type SurveyExperimentItemType = 'survey' | 'experiment'
export type SurveyExperimentEventType = (typeof SURVEY_EXPERIMENT_EVENT_TYPES)[number]
export type SurveyExperimentSurface = (typeof SURVEY_EXPERIMENT_SURFACES)[number]

export interface SurveyExperimentEventInput {
  itemType: SurveyExperimentItemType
  itemId: string
  event: SurveyExperimentEventType
  anonymousId?: string | null
  featureKey?: string | null
  surface?: SurveyExperimentSurface | null
  score?: number | null
}

export interface SurveyExperimentEventPayload {
  anonymous_id: string
  item_type: SurveyExperimentItemType
  item_id: string
  event: SurveyExperimentEventType
  feature_key?: string
  surface?: SurveyExperimentSurface
  score?: number
}

const BLOCKED_SURVEY_SURFACE = /^\/(?:workspace|workspaces|try|r|u|share|portfolio)(?:\/|$)/i
const ITEM_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/
const FEATURE_KEY_PATTERN = /^[a-z][a-z0-9_]{1,63}$/
const SURFACE_SET = new Set<string>(SURVEY_EXPERIMENT_SURFACES)

/** Document, share, portfolio and guest-editor surfaces never record events. */
export function isBlockedSurveySurface(pathname: string | null | undefined): boolean {
  if (typeof pathname !== 'string') return true
  const trimmed = pathname.trim()
  if (!trimmed.startsWith('/')) return true
  return BLOCKED_SURVEY_SURFACE.test(trimmed)
}

export function normalizeSurveyExperimentItemId(value: unknown): string | null {
  if (typeof value === 'number' && Number.isInteger(value) && value >= 0) {
    return String(value)
  }
  if (typeof value !== 'string') return null
  const trimmed = value.trim()
  return ITEM_ID_PATTERN.test(trimmed) ? trimmed : null
}

/**
 * Build the exact allowlisted event payload or null when anything required is
 * invalid. Unknown fields are never copied, so a caller cannot smuggle PII.
 */
export function buildSurveyExperimentEventPayload(
  input: SurveyExperimentEventInput
): SurveyExperimentEventPayload | null {
  if (input.itemType !== 'survey' && input.itemType !== 'experiment') return null
  if (!SURVEY_EXPERIMENT_EVENT_TYPES.includes(input.event)) return null
  if (input.event === 'dismissal' && input.itemType !== 'survey') return null

  const anonymousId = normalizeConsentIdentifier(input.anonymousId)
  if (!anonymousId) return null
  const itemId = normalizeSurveyExperimentItemId(input.itemId)
  if (!itemId) return null

  const payload: SurveyExperimentEventPayload = {
    anonymous_id: anonymousId,
    item_type: input.itemType,
    item_id: itemId,
    event: input.event,
  }

  if (typeof input.featureKey === 'string') {
    const featureKey = input.featureKey.trim()
    if (FEATURE_KEY_PATTERN.test(featureKey)) payload.feature_key = featureKey
  }
  if (typeof input.surface === 'string' && SURFACE_SET.has(input.surface)) {
    payload.surface = input.surface as SurveyExperimentSurface
  }
  if (
    input.score != null &&
    input.itemType === 'survey' &&
    input.event === 'completion' &&
    typeof input.score === 'number' &&
    Number.isInteger(input.score) &&
    input.score >= 0 &&
    input.score <= 10
  ) {
    payload.score = input.score
  }
  return payload
}

/**
 * Record one exposure/completion/dismissal after explicit analytics consent.
 * Best effort: a denied consent, blocked surface or network failure returns
 * false and never blocks the page.
 */
export function recordSurveyExperimentEvent(input: SurveyExperimentEventInput): boolean {
  if (typeof window === 'undefined') return false
  if (typeof process !== 'undefined' && process.env.NEXT_PUBLIC_PLAYWRIGHT_TEST === '1') {
    return false
  }
  if (readAnalyticsConsent() !== 'granted') return false
  if (isBlockedSurveySurface(window.location?.pathname ?? '')) return false

  const payload = buildSurveyExperimentEventPayload({
    ...input,
    anonymousId: input.anonymousId ?? consentAnonymousId(),
  })
  if (!payload) return false

  try {
    // Use the shared authenticated API client so the same Bearer session token,
    // auth-ready gate and base URL path are used as every other API request.
    void apiClient
      .recordPostHogSurveyExperimentEvent(payload)
      .catch(() => undefined)
    return true
  } catch {
    return false
  }
}

export interface InAppSurveyDefinition {
  itemId: string
  name: string
  description: string
  headline: string
  ratingQuestionId: string
  ratingQuestion: string
}

/** Shipped in-app survey rendered by SurveyPrompt (registered in backend catalog). */
export const PRODUCT_FEEDBACK_SURVEY: InAppSurveyDefinition = {
  itemId: 'latexy-product-feedback',
  name: 'Product feedback',
  description: 'One quick question about your experience.',
  headline: 'How likely are you to recommend Latexy to a friend or colleague?',
  ratingQuestionId: 'recommend_score',
  ratingQuestion: 'Rate from 0 (not likely) to 10 (extremely likely)',
}

/** Map the current route to an allowlisted capture surface, or null if blocked. */
export function resolveSurveySurface(pathname: string | null | undefined): SurveyExperimentSurface | null {
  if (typeof pathname !== 'string') return null
  if (isBlockedSurveySurface(pathname)) return null
  const normalized = pathname.trim().toLowerCase()
  if (normalized === '/dashboard' || normalized.startsWith('/dashboard/')) return 'dashboard'
  if (normalized === '/tracker' || normalized.startsWith('/tracker/')) return 'tracker'
  if (normalized === '/templates' || normalized.startsWith('/templates/')) return 'templates'
  if (normalized === '/settings' || normalized.startsWith('/settings/')) return 'settings'
  if (normalized === '/billing' || normalized.startsWith('/billing/')) return 'billing'
  if (normalized === '/pricing' || normalized.startsWith('/pricing/')) return 'pricing'
  if (normalized === '/byok' || normalized.startsWith('/byok/')) return 'byok'
  if (normalized === '/account' || normalized.startsWith('/account/')) return 'account'
  if (normalized === '/admin' || normalized.startsWith('/admin/')) return 'admin'
  return 'other'
}

export function recordSurveyExposure(
  definition: Pick<InAppSurveyDefinition, 'itemId'>,
  pathname: string | null | undefined
): boolean {
  const surface = resolveSurveySurface(pathname)
  if (!surface) return false
  return recordSurveyExperimentEvent({
    itemType: 'survey',
    itemId: definition.itemId,
    event: 'exposure',
    surface,
  })
}

export function recordSurveyDismissal(
  definition: Pick<InAppSurveyDefinition, 'itemId'>,
  pathname: string | null | undefined
): boolean {
  const surface = resolveSurveySurface(pathname)
  if (!surface) return false
  return recordSurveyExperimentEvent({
    itemType: 'survey',
    itemId: definition.itemId,
    event: 'dismissal',
    surface,
  })
}

export function recordSurveyCompletion(
  definition: Pick<InAppSurveyDefinition, 'itemId'>,
  pathname: string | null | undefined,
  score: number | null | undefined
): boolean {
  const surface = resolveSurveySurface(pathname)
  if (!surface) return false
  return recordSurveyExperimentEvent({
    itemType: 'survey',
    itemId: definition.itemId,
    event: 'completion',
    surface,
    score:
      typeof score === 'number' &&
      Number.isInteger(score) &&
      score >= 0 &&
      score <= 10
        ? score
        : null,
  })
}
