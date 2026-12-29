import { changelog } from '@/data/changelog'
import { captureAnalyticsEvent, readAnalyticsConsent } from './posthog'

/**
 * Consent-gated changelog analytics boundary.
 *
 * Only the stable allowlisted entry id and the anonymous device-local trial
 * fingerprint leave the browser. No title, release note, URL, email, name,
 * document content, IP or user agent is sent from this module.
 */

export type ChangelogAnalyticsEvent = 'view' | 'click'

export const CHANGELOG_VIEW_EVENT = 'changelog_viewed'
export const CHANGELOG_CLICK_EVENT = 'changelog_item_clicked'

const EVENT_NAME: Record<ChangelogAnalyticsEvent, string> = {
    view: CHANGELOG_VIEW_EVENT,
    click: CHANGELOG_CLICK_EVENT,
}

const ENTRY_IDS = new Set(changelog.map(entry => entry.id))

export function isAllowedChangelogEntryId(value: unknown): value is string {
    return typeof value === 'string' && ENTRY_IDS.has(value)
}

export function isChangelogAnalyticsEvent(value: unknown): value is ChangelogAnalyticsEvent {
    return value === 'view' || value === 'click'
}

export interface TrackChangelogEventOptions {
    event: ChangelogAnalyticsEvent
    entryId: string
    fingerprint?: string | null
}

/**
 * Emit one consent-gated changelog view or link click.
 *
 * Returns whether the first-party request was initiated. When consent is not
 * granted, nothing is sent to PostHog or the first-party endpoint.
 */
export function trackChangelogEvent(options: TrackChangelogEventOptions): boolean {
    if (typeof window === 'undefined') return false
    if (!isChangelogAnalyticsEvent(options.event)) return false
    if (!isAllowedChangelogEntryId(options.entryId)) return false
    if (readAnalyticsConsent() !== 'granted') return false

    captureAnalyticsEvent(EVENT_NAME[options.event], {
        entry_id: options.entryId,
        surface: 'updates',
    })

    const payload: { event: ChangelogAnalyticsEvent; entry_id: string; device_fingerprint?: string } = {
        event: options.event,
        entry_id: options.entryId,
    }
    if (options.fingerprint) payload.device_fingerprint = options.fingerprint

    const base =
        typeof process === 'undefined'
            ? ''
            : (process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8030')
    const query = new URLSearchParams({ event: options.event, entry_id: options.entryId })
    if (options.fingerprint) query.set('device_fingerprint', options.fingerprint)
    const url = `${base}/analytics/track/changelog?${query.toString()}`

    try {
        // keepalive lets the request survive navigation. fetch (rather than
        // beacon) carries the Better Auth cookie so an authenticated visitor
        // links the view to the account without storing IP or user agent.
        void fetch(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
            credentials: 'include',
            keepalive: true,
        }).catch(() => undefined)
        return true
    } catch {
        // Analytics must never break navigation.
        return false
    }
}
