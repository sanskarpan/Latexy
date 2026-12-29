/**
 * Privacy-safe localization usage and error telemetry (issue #2150).
 *
 * Only the explicit UI locale enum, a bounded message-key ID (or the literal
 * "unknown"), a bounded reason enum, and opaque client event/anonymous IDs
 * leave the browser. Interpolation values, translated strings, message text,
 * document content, URLs, emails and free-form properties are never accepted
 * by the payload builder.
 *
 * The shared analytics consent gate is checked before anything is sent: a
 * denied or withdrawn visitor produces no localization event at all. Missing
 * key and English-fallback counts are deduplicated once per key per browser
 * session so repeated renders cannot inflate the aggregate counters.
 */

import { createTraceHeaders } from '@/lib/telemetry'
import { isUiLocale, type UiLocale } from '@/lib/ui-locale'
import { isUiMessageKey } from '@/lib/ui-message-keys'
import {
  consentAnonymousId,
  normalizeConsentIdentifier,
  randomConsentId,
} from './consent'
import { readAnalyticsConsent } from './posthog'

const API_BASE =
  (typeof process === 'undefined' ? '' : process.env.NEXT_PUBLIC_API_URL) ||
  'http://localhost:8030'

export const LOCALIZATION_EVENT_PATH = '/analytics/i18n/events'
export const UNKNOWN_MESSAGE_KEY = 'unknown'

export const LOCALIZATION_ACTIONS = [
  'locale_switch',
  'missing_key',
  'fallback_en',
] as const
export type LocalizationEventAction = (typeof LOCALIZATION_ACTIONS)[number]

export const LOCALIZATION_REASONS = [
  'user_selected',
  'missing_override',
  'unknown_key',
  'unknown',
] as const
export type LocalizationReason = (typeof LOCALIZATION_REASONS)[number]

const ACTION_SET = new Set<string>(LOCALIZATION_ACTIONS)
const REASON_SET = new Set<string>(LOCALIZATION_REASONS)

export interface LocalizationEventPayload {
  action: LocalizationEventAction
  ui_locale: UiLocale
  message_key?: string
  from_locale?: UiLocale
  reason: LocalizationReason
  anonymous_id: string
  event_id: string
}

export interface LocalizationEventInput {
  action: LocalizationEventAction | string
  uiLocale: UiLocale | string | null | undefined
  messageKey?: string | null
  fromLocale?: UiLocale | string | null
  reason?: LocalizationReason | string | null
  anonymousId?: string | null
  eventId?: string | null
}

/** Map any untrusted key candidate onto the bounded key vocabulary. */
export function normalizeLocalizationMessageKey(
  value: string | null | undefined,
): string {
  const candidate = typeof value === 'string' ? value.trim() : ''
  return isUiMessageKey(candidate) ? candidate : UNKNOWN_MESSAGE_KEY
}

function defaultReason(action: LocalizationEventAction): LocalizationReason {
  if (action === 'locale_switch') return 'user_selected'
  if (action === 'fallback_en') return 'missing_override'
  if (action === 'missing_key') return 'unknown_key'
  return 'unknown'
}

export function normalizeLocalizationReason(
  value: string | null | undefined,
  action: LocalizationEventAction,
): LocalizationReason {
  const raw = typeof value === 'string' ? value.trim().toLowerCase() : ''
  return REASON_SET.has(raw) ? (raw as LocalizationReason) : defaultReason(action)
}

export function isLocalizationEventAction(
  value: unknown,
): value is LocalizationEventAction {
  return typeof value === 'string' && ACTION_SET.has(value)
}

/**
 * Build the exact allowlisted payload, or return null when a required enum or
 * opaque identifier is invalid. There is no extension point for arbitrary
 * properties or content.
 */
export function buildLocalizationEventPayload(
  input: LocalizationEventInput,
): LocalizationEventPayload | null {
  if (!isLocalizationEventAction(input.action)) return null
  if (!isUiLocale(input.uiLocale)) return null

  const anonymousId = normalizeConsentIdentifier(input.anonymousId)
  if (!anonymousId) return null
  const eventId = normalizeConsentIdentifier(input.eventId)
  if (!eventId) return null

  const payload: LocalizationEventPayload = {
    action: input.action,
    ui_locale: input.uiLocale,
    reason: normalizeLocalizationReason(input.reason, input.action),
    anonymous_id: anonymousId,
    event_id: eventId,
  }

  if (input.action === 'locale_switch') {
    if (input.fromLocale !== undefined && input.fromLocale !== null && input.fromLocale !== '') {
      if (!isUiLocale(input.fromLocale)) return null
      payload.from_locale = input.fromLocale
    }
  } else {
    payload.message_key = normalizeLocalizationMessageKey(input.messageKey)
  }

  return payload
}

export interface LocalizationTelemetryClientOptions {
  readConsent: () => 'granted' | 'denied' | null
  anonymousId: () => string
  eventId: () => string
  send: (payload: LocalizationEventPayload) => void
}

export interface LocalizationTelemetryClient {
  track: (input: Omit<LocalizationEventInput, 'anonymousId' | 'eventId'>) => boolean
  reset: () => void
}

export function createLocalizationTelemetryClient(
  options: LocalizationTelemetryClientOptions,
): LocalizationTelemetryClient {
  const seen = new Set<string>()
  const storedKeys: string[] = []
  let lastWindow: unknown

  function alreadyReported(dedupeKey: string): boolean {
    if (typeof window !== 'undefined') {
      if (window !== lastWindow) {
        seen.clear()
        lastWindow = window
      }
      try {
        const storage = window.sessionStorage
        if (storage) {
          const storageKey = `latexy-localization-seen:${dedupeKey}`
          if (storage.getItem(storageKey)) return true
          storage.setItem(storageKey, '1')
          storedKeys.push(storageKey)
          return false
        }
      } catch {
        // Blocked storage falls through to the in-memory session set.
      }
    }
    if (seen.has(dedupeKey)) return true
    seen.add(dedupeKey)
    return false
  }

  return {
    track(input) {
      if (options.readConsent() !== 'granted') return false
      const payload = buildLocalizationEventPayload({
        ...input,
        anonymousId: options.anonymousId(),
        eventId: options.eventId(),
      })
      if (!payload) return false

      if (payload.action !== 'locale_switch') {
        const dedupeKey = `${payload.action}:${payload.ui_locale}:${payload.message_key ?? UNKNOWN_MESSAGE_KEY}`
        if (alreadyReported(dedupeKey)) return false
      }
      options.send(payload)
      return true
    },
    reset() {
      seen.clear()
      lastWindow = undefined
      if (typeof window !== 'undefined') {
        try {
          const storage = window.sessionStorage
          if (storage) for (const key of storedKeys.splice(0)) storage.removeItem(key)
        } catch {
          // Storage unavailable.
        }
      }
      storedKeys.length = 0
    },
  }
}

let localizationAuthToken: string | null = null

/**
 * Mirror the API client's Better Auth token so the capture request can resolve
 * the optional signed-in session server-side (used only to classify internal
 * traffic). The cookie is still sent with `credentials: include`.
 */
export function setLocalizationAuthToken(token: string | null): void {
  localizationAuthToken = typeof token === 'string' && token.trim() ? token : null
}

function sendLocalizationEvent(payload: LocalizationEventPayload): void {
  try {
    const headers: Record<string, string> = {
      'Content-Type': 'application/json',
      ...createTraceHeaders(),
    }
    if (localizationAuthToken) {
      headers.Authorization = `Bearer ${localizationAuthToken}`
    }
    void fetch(`${API_BASE}${LOCALIZATION_EVENT_PATH}`, {
      method: 'POST',
      headers,
      body: JSON.stringify(payload),
      credentials: 'include',
      keepalive: true,
    }).catch(() => undefined)
  } catch {
    // Analytics must never break rendering or locale switching.
  }
}

export const localizationTelemetry = createLocalizationTelemetryClient({
  readConsent: readAnalyticsConsent,
  anonymousId: consentAnonymousId,
  eventId: randomConsentId,
  send: sendLocalizationEvent,
})

export function trackLocalizationEvent(
  input: Omit<LocalizationEventInput, 'anonymousId' | 'eventId'>,
): boolean {
  if (typeof window === 'undefined') return false
  if (typeof process !== 'undefined' && process.env.NEXT_PUBLIC_PLAYWRIGHT_TEST === '1') {
    return false
  }
  return localizationTelemetry.track(input)
}

/** Test/operator seam: allow the same key to be reported again this session. */
export function resetLocalizationSession(): void {
  localizationTelemetry.reset()
}
