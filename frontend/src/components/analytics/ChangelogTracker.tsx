'use client'

import { useEffect } from 'react'
import { getDeviceFingerprint } from '@/lib/api-client'
import {
    ANALYTICS_CONSENT_EVENT,
    ANALYTICS_CONSENT_KEY,
    readAnalyticsConsent,
} from '@/lib/analytics/posthog'
import {
    isAllowedChangelogEntryId,
    trackChangelogEvent,
} from '@/lib/analytics/changelog'

const ENTRY_SELECTOR = '[data-changelog-entry-id]'
const LINK_SELECTOR = 'a[data-changelog-entry-link]'

function deviceFingerprint(): string | null {
    try {
        return getDeviceFingerprint()
    } catch {
        // Hardened browser contexts can block localStorage; tracking is optional.
        return null
    }
}

/**
 * Consent-gated changelog visibility and link-click tracker.
 *
 * `/updates` and `UpdatesContent` stay server/static rendered. This client
 * component renders nothing and only reads stable `data-changelog-entry-id`
 * markers. IntersectionObserver records at most one view per entry per page
 * load; a delegated click listener records at most one click per linked entry
 * per page load. Nothing is emitted and no device fingerprint is created before
 * analytics consent; already-visible entries are re-checked if consent is
 * granted later on the same page.
 */
export default function ChangelogTracker() {
    useEffect(() => {
        const entries = Array.from(document.querySelectorAll<HTMLElement>(ENTRY_SELECTOR))
        if (entries.length === 0) return

        const sentViews = new Set<string>()
        const sentClicks = new Set<string>()
        const visible = new Map<Element, string>()
        const observer =
            typeof IntersectionObserver === 'function'
                ? new IntersectionObserver((observed) => {
                      for (const item of observed) {
                          const element = item.target as HTMLElement
                          const entryId = element.dataset.changelogEntryId
                          if (!isAllowedChangelogEntryId(entryId)) continue
                          if (item.isIntersecting) {
                              visible.set(element, entryId)
                              if (sentViews.has(entryId)) continue
                              if (
                                  trackChangelogEvent({
                                      event: 'view',
                                      entryId,
                                      getFingerprint: deviceFingerprint,
                                  })
                              ) {
                                  sentViews.add(entryId)
                                  observer?.unobserve(element)
                              }
                          } else {
                              visible.delete(element)
                          }
                      }
                  })
                : null

        if (observer) {
            for (const element of entries) observer.observe(element)
        } else {
            // Older/hardened browsers without IntersectionObserver: the entry
            // is present on the page, so record the view once after consent.
            for (const element of entries) {
                const entryId = element.dataset.changelogEntryId
                if (!isAllowedChangelogEntryId(entryId) || sentViews.has(entryId)) continue
                if (
                    trackChangelogEvent({
                        event: 'view',
                        entryId,
                        getFingerprint: deviceFingerprint,
                    })
                ) {
                    sentViews.add(entryId)
                }
            }
        }

        const onClick = (event: MouseEvent) => {
            const target = event.target
            if (!(target instanceof Element)) return
            const link = target.closest<HTMLElement>(LINK_SELECTOR)
            if (!link) return
            const container = link.closest<HTMLElement>(ENTRY_SELECTOR)
            const entryId = container?.dataset.changelogEntryId
            if (!isAllowedChangelogEntryId(entryId)) return
            if (sentClicks.has(entryId)) return
            if (
                trackChangelogEvent({
                    event: 'click',
                    entryId,
                    getFingerprint: deviceFingerprint,
                })
            ) {
                sentClicks.add(entryId)
            }
        }
        document.addEventListener('click', onClick)

        const onConsentChange = () => {
            if (readAnalyticsConsent() !== 'granted') return
            for (const [element, entryId] of visible) {
                if (sentViews.has(entryId)) continue
                if (
                    trackChangelogEvent({
                        event: 'view',
                        entryId,
                        getFingerprint: deviceFingerprint,
                    })
                ) {
                    sentViews.add(entryId)
                    observer?.unobserve(element)
                }
            }
            if (!observer) {
                for (const element of entries) {
                    const entryId = element.dataset.changelogEntryId
                    if (!isAllowedChangelogEntryId(entryId) || sentViews.has(entryId)) continue
                    if (
                        trackChangelogEvent({
                            event: 'view',
                            entryId,
                            getFingerprint: deviceFingerprint,
                        })
                    ) {
                        sentViews.add(entryId)
                    }
                }
            }
        }
        const onStorage = (event: StorageEvent) => {
            if (event.key !== ANALYTICS_CONSENT_KEY && event.key !== null) return
            onConsentChange()
        }
        window.addEventListener(ANALYTICS_CONSENT_EVENT, onConsentChange)
        window.addEventListener('storage', onStorage)

        return () => {
            observer?.disconnect()
            document.removeEventListener('click', onClick)
            window.removeEventListener(ANALYTICS_CONSENT_EVENT, onConsentChange)
            window.removeEventListener('storage', onStorage)
        }
    }, [])

    return null
}
