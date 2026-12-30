import { afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import {
  buildLocalizationEventPayload,
  createLocalizationTelemetryClient,
  LOCALIZATION_EVENT_PATH,
  normalizeLocalizationMessageKey,
  resetLocalizationSession,
  setLocalizationAuthToken,
  trackLocalizationEvent,
  type LocalizationEventPayload,
} from '@/lib/analytics/localization'
import { sanitizeAnalyticsEvent, sanitizeAnalyticsProperties } from '@/lib/analytics/posthog'
import { currentUiLocale } from '@/lib/ui-locale'
import { trackFirstPartyPageview } from '@/lib/analytics/landing'
import { apiClient } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
const ANON = '550e8400-e29b-41d4-a716-446655440000'
const EVENT = '7c9e6679-7425-40de-944b-e07fc1f90ae7'

afterEach(() => {
  resetLocalizationSession()
  setLocalizationAuthToken(null)
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

function stubBrowser(
  consent: string | null,
  cookie = '',
  localValues: Record<string, string> = {},
) {
  const local = new Map<string, string>()
  if (consent) local.set('latexy-analytics-consent', consent)
  for (const [key, value] of Object.entries(localValues)) local.set(key, value)
  const session = new Map<string, string>()
  const makeStorage = (store: Map<string, string>) => ({
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, value)
    },
    removeItem: (key: string) => {
      store.delete(key)
    },
  })
  vi.stubGlobal('window', {
    innerWidth: 1440,
    localStorage: makeStorage(local),
    sessionStorage: makeStorage(session),
    location: { search: '' },
  })
  vi.stubGlobal('document', {
    cookie,
    documentElement: { lang: '' },
  })
}

describe('localization event payload boundary', () => {
  it('builds only allowlisted enum and bounded key fields', () => {
    const payload = buildLocalizationEventPayload({
      action: 'fallback_en',
      uiLocale: 'hi',
      messageKey: 'workspace.noSearchResults',
      anonymousId: ANON,
      eventId: EVENT,
    })
    expect(payload).toEqual({
      action: 'fallback_en',
      ui_locale: 'hi',
      message_key: 'workspace.noSearchResults',
      reason: 'missing_override',
      anonymous_id: ANON,
      event_id: EVENT,
    })
    expect(Object.keys(payload ?? {}).sort()).toEqual([
      'action',
      'anonymous_id',
      'event_id',
      'message_key',
      'reason',
      'ui_locale',
    ])

    const switchPayload = buildLocalizationEventPayload({
      action: 'locale_switch',
      uiLocale: 'mr',
      fromLocale: 'en',
      reason: 'user_selected',
      anonymousId: ANON,
      eventId: EVENT,
    })
    expect(switchPayload).toEqual({
      action: 'locale_switch',
      ui_locale: 'mr',
      from_locale: 'en',
      reason: 'user_selected',
      anonymous_id: ANON,
      event_id: EVENT,
    })
  })

  it('bounds unknown message keys to the literal unknown and rejects invalid enums', () => {
    expect(normalizeLocalizationMessageKey('person@example.com')).toBe('unknown')
    expect(normalizeLocalizationMessageKey('some free text')).toBe('unknown')
    expect(normalizeLocalizationMessageKey('nav.dashboard')).toBe('nav.dashboard')

    const payload = buildLocalizationEventPayload({
      action: 'missing_key',
      uiLocale: 'bn',
      messageKey: 'secret free-form message text',
      anonymousId: ANON,
      eventId: EVENT,
    })
    expect(payload?.message_key).toBe('unknown')
    expect(JSON.stringify(payload)).not.toContain('secret')
    expect(JSON.stringify(payload)).not.toContain('free-form')

    const base = {
      action: 'missing_key' as const,
      uiLocale: 'hi',
      messageKey: 'nav.dashboard',
      anonymousId: ANON,
      eventId: EVENT,
    }
    expect(buildLocalizationEventPayload({ ...base, uiLocale: 'fr' })).toBeNull()
    expect(buildLocalizationEventPayload({ ...base, uiLocale: 'person@example.com' })).toBeNull()
    expect(buildLocalizationEventPayload({ ...base, action: 'locale_changed' })).toBeNull()
    expect(buildLocalizationEventPayload({ ...base, anonymousId: 'has spaces' })).toBeNull()
    expect(buildLocalizationEventPayload({ ...base, eventId: 'has spaces' })).toBeNull()
    expect(
      buildLocalizationEventPayload({
        action: 'locale_switch',
        uiLocale: 'hi',
        fromLocale: 'fr',
        anonymousId: ANON,
        eventId: EVENT,
      }),
    ).toBeNull()
  })
})

describe('localization consent gating and dedupe', () => {
  it('sends nothing without a granted analytics consent', () => {
    const sent: LocalizationEventPayload[] = []
    for (const consent of ['denied', null] as const) {
      const client = createLocalizationTelemetryClient({
        readConsent: () => consent,
        anonymousId: () => ANON,
        eventId: () => EVENT,
        send: (payload) => sent.push(payload),
      })
      expect(
        client.track({
          action: 'locale_switch',
          uiLocale: 'hi',
          fromLocale: 'en',
        }),
      ).toBe(false)
      expect(
        client.track({
          action: 'fallback_en',
          uiLocale: 'hi',
          messageKey: 'nav.dashboard',
        }),
      ).toBe(false)
    }
    expect(sent).toEqual([])
  })

  it('sends allowlisted payloads after a grant and dedupes errors once per key/session', () => {
    const sent: LocalizationEventPayload[] = []
    let nextId = 0
    const client = createLocalizationTelemetryClient({
      readConsent: () => 'granted',
      anonymousId: () => ANON,
      eventId: () => `event-${++nextId}`,
      send: (payload) => sent.push(payload),
    })

    expect(
      client.track({
        action: 'missing_key',
        uiLocale: 'hi',
        messageKey: 'nav.dashboard',
      }),
    ).toBe(true)
    expect(
      client.track({
        action: 'missing_key',
        uiLocale: 'hi',
        messageKey: 'nav.dashboard',
      }),
    ).toBe(false)
    expect(
      client.track({
        action: 'missing_key',
        uiLocale: 'hi',
        messageKey: 'another free-form key',
      }),
    ).toBe(true)
    expect(
      client.track({
        action: 'fallback_en',
        uiLocale: 'hi',
        messageKey: 'nav.dashboard',
      }),
    ).toBe(true)
    expect(
      client.track({
        action: 'locale_switch',
        uiLocale: 'hi',
        fromLocale: 'en',
      }),
    ).toBe(true)
    expect(
      client.track({
        action: 'locale_switch',
        uiLocale: 'mr',
        fromLocale: 'hi',
      }),
    ).toBe(true)

    expect(sent).toEqual([
      {
        action: 'missing_key',
        ui_locale: 'hi',
        message_key: 'nav.dashboard',
        reason: 'unknown_key',
        anonymous_id: ANON,
        event_id: 'event-1',
      },
      {
        action: 'missing_key',
        ui_locale: 'hi',
        message_key: 'unknown',
        reason: 'unknown_key',
        anonymous_id: ANON,
        event_id: 'event-3',
      },
      {
        action: 'fallback_en',
        ui_locale: 'hi',
        message_key: 'nav.dashboard',
        reason: 'missing_override',
        anonymous_id: ANON,
        event_id: 'event-4',
      },
      {
        action: 'locale_switch',
        ui_locale: 'hi',
        from_locale: 'en',
        reason: 'user_selected',
        anonymous_id: ANON,
        event_id: 'event-5',
      },
      {
        action: 'locale_switch',
        ui_locale: 'mr',
        from_locale: 'hi',
        reason: 'user_selected',
        anonymous_id: ANON,
        event_id: 'event-6',
      },
    ])
  })

  it('trackLocalizationEvent respects denied consent and posts after grant', () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)

    stubBrowser('denied')
    expect(
      trackLocalizationEvent({ action: 'locale_switch', uiLocale: 'hi', fromLocale: 'en' }),
    ).toBe(false)
    expect(fetchMock).not.toHaveBeenCalled()

    stubBrowser('granted', 'latexy-ui-locale=hi')
    expect(
      trackLocalizationEvent({ action: 'locale_switch', uiLocale: 'hi', fromLocale: 'en' }),
    ).toBe(true)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toContain(LOCALIZATION_EVENT_PATH)
    expect(init.method).toBe('POST')
    expect(init.credentials).toBe('include')
  })

  it('sends the mirrored session bearer token with capture requests', () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)
    stubBrowser('granted')
    setLocalizationAuthToken('session-token-123')

    expect(
      trackLocalizationEvent({ action: 'locale_switch', uiLocale: 'hi', fromLocale: 'en' }),
    ).toBe(true)
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    const headers = init.headers as Record<string, string>
    expect(headers.Authorization).toBe('Bearer session-token-123')
    expect(init.credentials).toBe('include')
  })
})

describe('UI locale propagation', () => {
  it('validates ui_locale in PostHog properties and before-send events', () => {
    expect(
      sanitizeAnalyticsProperties({
        feature_key: 'f01',
        ui_locale: 'hi',
        email: 'person@example.com',
      }),
    ).toEqual({ feature_key: 'f01', ui_locale: 'hi' })
    expect(sanitizeAnalyticsProperties({ ui_locale: 'fr' })).toEqual({})
    expect(sanitizeAnalyticsProperties({ ui_locale: 'person@example.com' })).toEqual({})
    expect(sanitizeAnalyticsProperties({ ui_locale: 'HI' })).toEqual({ ui_locale: 'hi' })

    const sanitized = sanitizeAnalyticsEvent({
      event: '$pageview',
      properties: {
        $current_url: 'https://latexy.xyz/pricing',
        ui_locale: 'te',
      },
    })
    expect(sanitized?.properties?.ui_locale).toBe('te')

    const invalid = sanitizeAnalyticsEvent({
      event: '$pageview',
      properties: {
        $current_url: 'https://latexy.xyz/pricing',
        ui_locale: 'fr',
      },
    })
    expect(invalid?.properties?.ui_locale).toBeUndefined()
  })

  it('includes the safely-read UI locale in first-party pageviews', () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)
    stubBrowser('granted', 'latexy-ui-locale=%E0%A4%A')

    trackFirstPartyPageview({ page: 'landing', pathname: '/' })
    expect(currentUiLocale()).toBe('en')
    let [url] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toContain('ui_locale=en')

    fetchMock.mockClear()
    stubBrowser('granted', 'latexy-ui-locale=hi')
    trackFirstPartyPageview({ page: 'landing', pathname: '/' })
    ;[url] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toContain('ui_locale=hi')
  })

  it('wires ui_locale into PostHog pageviews, feature events, and provider switches', () => {
    const posthog = read('../lib/analytics/posthog.ts')
    const landing = read('../lib/analytics/landing.ts')
    const client = read('../lib/api-client.ts')
    const provider = read('../components/I18nProvider.tsx')
    const authSync = read('../components/AuthSync.tsx')

    expect(posthog).toContain('ui_locale: currentUiLocale()')
    expect(posthog).toContain('currentUiLocale()')
    expect(posthog).toContain("if (key === 'ui_locale')")
    expect(posthog).toContain("'ui_locale'")
    expect(landing).toContain('ui_locale:')
    expect(client).toContain('ui_locale: uiLocale')
    expect(client).toContain('readAnalyticsConsent')
    expect(client).toContain('device_fingerprint')
    expect(client).toContain('/analytics/track/feature-usage')
    expect(authSync).toContain('setLocalizationAuthToken(token)')
    expect(provider).toContain("action: 'locale_switch'")
    expect(provider).toContain('fromLocale: previous')
  })

  it('only attaches locale analytics and device fingerprint to feature usage with granted consent', async () => {
    const fetchMock = vi.fn<typeof fetch>(async () =>
      new Response(JSON.stringify({ message: 'Feature usage tracked successfully' }), {
        status: 201,
        headers: { 'content-type': 'application/json' },
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    stubBrowser('denied', 'latexy-ui-locale=hi', { latexy_device_fp: 'fp_test_device' })
    await apiClient.trackFeatureUsage('compile')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    let url = new URL(String(fetchMock.mock.calls[0]?.[0]))
    expect(url.pathname).toBe('/analytics/track/feature-usage')
    expect(url.searchParams.get('feature')).toBe('compile')
    expect(url.searchParams.has('ui_locale')).toBe(false)
    expect(url.searchParams.has('device_fingerprint')).toBe(false)

    fetchMock.mockClear()
    stubBrowser('granted', 'latexy-ui-locale=hi', { latexy_device_fp: 'fp_test_device' })
    await apiClient.trackFeatureUsage('compile')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    url = new URL(String(fetchMock.mock.calls[0]?.[0]))
    expect(url.searchParams.get('feature')).toBe('compile')
    expect(url.searchParams.get('ui_locale')).toBe('hi')
    expect(url.searchParams.get('device_fingerprint')).toBe('fp_test_device')
  })
})

describe('admin localization dashboard boundary', () => {
  const component = read('../components/admin/AdminLocalization.tsx')
  const adminPage = read('../app/admin/page.tsx')
  const apiClientSource = read('../lib/api-client.ts')

  it('reads the aggregate endpoint and mounts in the admin analytics tab', () => {
    expect(apiClientSource).toContain('getAdminAnalyticsLocalization')
    expect(apiClientSource).toContain('/admin/analytics/localization')
    expect(adminPage).toContain(
      "import AdminLocalization from '@/components/admin/AdminLocalization'",
    )
    expect(adminPage).toContain('<AdminLocalization days={analyticsDays} />')
    expect(component).toContain('getAdminAnalyticsLocalization')
    expect(component).toContain('by_locale')
    expect(component).toContain('locale_switch_rate')
    expect(component).toContain('switches_per_100_active_users')
    expect(component).toContain('coverage_gaps')
    expect(component).toContain('suppressed_cells')
    expect(component).toContain('Counts of 1-4 are suppressed')
  })

  it('never renders identifiers or translated content', () => {
    const serialized = component.toLowerCase()
    for (const forbidden of [
      'anonymous_id',
      'session_id',
      'event_id',
      'event_metadata',
      'device_fingerprint',
      'user_agent',
      'row.email',
      'row.name',
    ]) {
      expect(serialized).not.toContain(forbidden)
    }
  })

  it('sends the cohort query only when enabled', async () => {
    const fetchMock = vi.fn<typeof fetch>(async () => {
      return new Response('{}', {
        status: 200,
        headers: { 'content-type': 'application/json' },
      })
    })
    vi.stubGlobal('fetch', fetchMock)

    await apiClient.getAdminAnalyticsLocalization({ days: 7 })
    let url = new URL(String(fetchMock.mock.calls[0]?.[0]))
    expect(url.pathname).toBe('/admin/analytics/localization')
    expect(url.searchParams.get('days')).toBe('7')
    expect(url.searchParams.has('include_internal')).toBe(false)

    fetchMock.mockClear()
    await apiClient.getAdminAnalyticsLocalization({ days: 30, include_internal: true })
    url = new URL(String(fetchMock.mock.calls[0]?.[0]))
    expect(url.searchParams.get('days')).toBe('30')
    expect(url.searchParams.get('include_internal')).toBe('true')
  })
})
