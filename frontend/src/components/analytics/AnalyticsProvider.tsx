'use client'

import { useEffect, useRef, useState } from 'react'
import { usePathname } from 'next/navigation'
import { useSession } from '@/lib/auth-client'
import {
  ANALYTICS_CONSENT_EVENT,
  ANALYTICS_CONSENT_KEY,
  analyticsPersonKey,
  capturePageview,
  disableAnalytics,
  identifyAnalyticsUser,
  initializeAnalytics,
  isAnalyticsConfigured,
  readAnalyticsConsent,
  resetAnalyticsUser,
  type AnalyticsConsent,
} from '@/lib/analytics/posthog'
import { resolveLandingContext } from '@/lib/analytics/landing'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import AnalyticsConsentBanner from './AnalyticsConsentBanner'
import { apiClient } from '@/lib/api-client'
import {
  captureFirstPartyTraffic,
  claimTrafficAttribution,
  hasPendingTrafficAttribution,
} from '@/lib/analytics/traffic-source'

/**
 * Mounts once at the root. It is deliberately inert until the visitor grants
 * analytics consent, and it re-checks consent on every route change.
 */
export default function AnalyticsProvider() {
  const pathname = usePathname()
  const { data: session } = useSession()
  // The effective plan is resolved with billing-status rules by the
  // entitlements endpoint. Waiting for it prevents a transient
  // `plan=unknown` person property (#2307).
  const { plan: planFamily, loading: entitlementsLoading } = useEntitlements()
  const [consent, setConsent] = useState<AnalyticsConsent>(null)
  const [ready, setReady] = useState(false)
  const [initialized, setInitialized] = useState(false)
  const lastTrackedPath = useRef<string | null>(null)
  const pathnameRef = useRef(pathname)
  const identifiedUserId = useRef<string | null>(null)
  const identifiedPerson = useRef<string | null>(null)
  const previousConsent = useRef<AnalyticsConsent>(null)
  const optedOutUserId = useRef<string | null>(null)

  useEffect(() => {
    pathnameRef.current = pathname
  }, [pathname])

  const activate = (path: string) => {
    // First-party landing capture must not depend on PostHog being configured;
    // it still runs only after explicit analytics consent.
    captureFirstPartyTraffic()
    if (hasPendingTrafficAttribution()) {
      // Covers the "grant consent after signing in" path, where AuthSync's
      // session effect already ran before a landing row existed.
      void claimTrafficAttribution(apiClient.getAuthToken())
    }
    void initializeAnalytics().then((ok) => {
      if (!ok) return
      setInitialized(true)
      if (lastTrackedPath.current !== path) {
        lastTrackedPath.current = path
        capturePageview(path, resolveLandingContext(path))
      }
    })
  }

  useEffect(() => {
    const stored = readAnalyticsConsent()
    setConsent(stored)
    setReady(true)
    if (stored === 'granted') activate(pathnameRef.current)

    const applyConsent = (next: AnalyticsConsent) => {
      setConsent(next)
      if (next === 'granted') {
        activate(pathnameRef.current)
      } else {
        setInitialized(false)
        lastTrackedPath.current = null
        identifiedUserId.current = null
        identifiedPerson.current = null
        disableAnalytics()
      }
    }
    const onConsent = (event: Event) => {
      applyConsent((event as CustomEvent<AnalyticsConsent>).detail ?? null)
    }
    // Consent may be withdrawn or granted in another tab. Keep open tabs from
    // capturing after a withdrawal even before the next reload.
    const onStorage = (event: StorageEvent) => {
      if (event.key !== ANALYTICS_CONSENT_KEY && event.key !== null) return
      applyConsent(readAnalyticsConsent())
    }
    window.addEventListener(ANALYTICS_CONSENT_EVENT, onConsent)
    window.addEventListener('storage', onStorage)
    return () => {
      window.removeEventListener(ANALYTICS_CONSENT_EVENT, onConsent)
      window.removeEventListener('storage', onStorage)
    }
    // The initial path is read once; later path changes are handled below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    if (!ready || consent !== 'granted' || !initialized) return
    if (lastTrackedPath.current === pathname) return
    lastTrackedPath.current = pathname
    capturePageview(pathname, resolveLandingContext(pathname))
  }, [pathname, ready, consent, initialized])

  // Signed-in consent withdrawal also enqueues PostHog server-side opt-out
  // propagation once per withdrawal. Anonymous visitors stay unchanged.
  useEffect(() => {
    if (!ready) return
    const userId = session?.user?.id ?? null
    if (consent === 'granted') {
      optedOutUserId.current = null
    } else if (
      previousConsent.current === 'granted' &&
      userId &&
      optedOutUserId.current !== userId
    ) {
      optedOutUserId.current = userId
      void apiClient.recordAnalyticsOptOut().catch(() => undefined)
    }
    previousConsent.current = consent
  }, [consent, ready, session?.user?.id])

  useEffect(() => {
    if (!ready || consent !== 'granted' || !initialized) return
    const user = session?.user
    if (!user?.id) {
      identifiedUserId.current = null
      identifiedPerson.current = null
      resetAnalyticsUser()
      return
    }
    // Never identify before the effective plan resolves. If the entitlement
    // lookup fails, `loading` becomes false with plan=null and the person is
    // identified without a plan property (never as `unknown`).
    if (entitlementsLoading) return
    // Reset between distinct accounts so a shared device's anonymous
    // $device_id does not silently link the previous person's events.
    if (identifiedUserId.current && identifiedUserId.current !== user.id) {
      resetAnalyticsUser()
      identifiedPerson.current = null
    }
    identifiedUserId.current = user.id
    const personKey = analyticsPersonKey(user.id, planFamily)
    if (identifiedPerson.current === personKey) return
    identifiedPerson.current = personKey
    identifyAnalyticsUser({
      id: user.id,
      plan: planFamily,
      role: (user as { role?: string }).role,
      createdAt: user.createdAt,
    })
  }, [ready, consent, initialized, session?.user, planFamily, entitlementsLoading])

  if (!isAnalyticsConfigured() || consent !== null) return null
  return <AnalyticsConsentBanner />
}
