import { afterEach, describe, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import {
  UI_LOCALE_LABELS,
  UI_LOCALES,
  UI_MESSAGES,
  UNKNOWN_UI_MESSAGE,
  currentUiLocale,
  formatUiMessage,
  formatUiPlural,
  isUiLocale,
  negotiateUiLocale,
  normalizeUiLocale,
  readPersistedUiLocale,
} from '@/lib/i18n'
import {
  LOCALIZATION_EVENT_PATH,
  resetLocalizationSession,
} from '@/lib/analytics/localization'

function stubBrowser(options: {
  consent?: string | null
  cookie?: string
  storedLocale?: string | null
  lang?: string
}) {
  const local = new Map<string, string>()
  if (options.consent) local.set('latexy-analytics-consent', options.consent)
  if (options.storedLocale) local.set('latexy-ui-locale', options.storedLocale)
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
    cookie: options.cookie ?? '',
    documentElement: { lang: options.lang ?? '' },
  })
}

afterEach(() => {
  resetLocalizationSession()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('B55 UI localisation contract', () => {
  it('negotiates persisted UI language before browser preference and safely falls back', () => {
    expect(negotiateUiLocale('mr', 'hi-IN,hi;q=0.9')).toBe('mr')
    expect(negotiateUiLocale(undefined, 'te-IN,te;q=0.9,en;q=0.8')).toBe('te')
    expect(negotiateUiLocale(undefined, 'fr-FR,fr;q=0.9')).toBe('en')
    expect(negotiateUiLocale('not-a-locale', 'bn-BD')).toBe('bn')
    expect(negotiateUiLocale('%E0%A4%A', 'hi-IN')).toBe('hi')
    expect(normalizeUiLocale('fr-FR')).toBe('en')
    expect(isUiLocale('xx')).toBe(false)
  })

  it('ignores malformed percent-encoded and invalid locale cookies without throwing', () => {
    stubBrowser({ cookie: 'latexy-ui-locale=%E0%A4%A; other=1', storedLocale: 'mr' })
    expect(readPersistedUiLocale()).toBe('mr')
    expect(currentUiLocale()).toBe('mr')

    stubBrowser({ cookie: 'latexy-ui-locale=fr-FR', lang: 'te' })
    expect(readPersistedUiLocale()).toBeNull()
    expect(currentUiLocale()).toBe('te')

    stubBrowser({ cookie: 'latexy-ui-locale=%E0%A4%A' })
    expect(readPersistedUiLocale()).toBeNull()
    expect(currentUiLocale()).toBe('en')
  })

  it('keeps every supported locale fully covered with safe interpolation', () => {
    const keys = Object.keys(UI_MESSAGES.en).sort()
    for (const locale of UI_LOCALES) expect(Object.keys(UI_MESSAGES[locale]).sort()).toEqual(keys)
    expect(formatUiMessage('hi', 'workspace.noSearchResults', { query: '<script>' })).toContain('<script>')
    expect(formatUiPlural('bn', 'workspace.resumeCount', 1)).toContain('1')
    expect(formatUiPlural('bn', 'workspace.resumeCount', 2)).toContain('2')
    expect(formatUiMessage('te', 'onboarding.next')).toBe('తదుపరి')
  })

  it('does not make UI locale the document translation locale', () => {
    expect(formatUiMessage('hi', 'locale.documentLanguageHint')).toMatch(/इंटरफ़ेस|रिज़्यूमे/)
    expect(UI_MESSAGES.en['workspace.documentLanguage']).toBe('Document language')
  })

  it('preserves native UTF-8 locale labels and an uncorrupted unknown-key placeholder', () => {
    expect(UI_LOCALE_LABELS).toEqual({
      en: 'English',
      hi: 'हिन्दी',
      mr: 'मराठी',
      te: 'తెలుగు',
      pa: 'ਪੰਜਾਬੀ',
      bn: 'বাংলা',
    })
    for (const label of Object.values(UI_LOCALE_LABELS)) {
      expect(label).not.toContain('?')
      expect(label).not.toContain('\uFFFD')
    }
    expect(UNKNOWN_UI_MESSAGE).toBe('…')
    const source = readFileSync(new URL('../lib/i18n.ts', import.meta.url), 'utf8')
    expect(source).not.toContain('???')
    expect(source).not.toContain("UNKNOWN_UI_MESSAGE = '?'")
  })
})

describe('localization missing-key and fallback telemetry', () => {
  it('reports a missing key at most once per key/session without leaking values or text', () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)
    stubBrowser({ consent: 'granted' })
    resetLocalizationSession()

    const first = formatUiMessage('hi', 'private.missing.key' as never, {
      query: 'secret@example.com',
    })
    const second = formatUiMessage('hi', 'private.missing.key' as never, {
      query: 'another secret value',
    })

    expect(typeof first).toBe('string')
    expect(second).toBe(first)
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
    expect(url).toContain(LOCALIZATION_EVENT_PATH)
    const body = JSON.parse(String(init.body)) as Record<string, unknown>
    expect(body).toMatchObject({
      action: 'missing_key',
      ui_locale: 'hi',
      message_key: 'unknown',
      reason: 'unknown_key',
    })
    expect(Object.keys(body).sort()).toEqual([
      'action',
      'anonymous_id',
      'event_id',
      'message_key',
      'reason',
      'ui_locale',
    ])
    const serialized = JSON.stringify(body)
    expect(serialized).not.toContain('secret')
    expect(serialized).not.toContain('@example.com')
    expect(/^[\x20-\x7E]*$/.test(serialized)).toBe(true)
  })

  it('falls back to safe English once and reports fallback_en without translated text', () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)
    stubBrowser({ consent: 'granted' })
    resetLocalizationSession()

    const original = UI_MESSAGES.hi['workspace.noSearchResults']
    delete (UI_MESSAGES.hi as Record<string, string>)['workspace.noSearchResults']
    try {
      const first = formatUiMessage('hi', 'workspace.noSearchResults', {
        query: 'private query',
      })
      const second = formatUiMessage('hi', 'workspace.noSearchResults', {
        query: 'private query',
      })
      expect(first).toBe('No results for “private query”.')
      expect(second).toBe(first)
    } finally {
      UI_MESSAGES.hi['workspace.noSearchResults'] = original
    }

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const body = JSON.parse(
      String((fetchMock.mock.calls[0] as [string, RequestInit])[1].body),
    ) as Record<string, unknown>
    expect(body).toMatchObject({
      action: 'fallback_en',
      ui_locale: 'hi',
      message_key: 'workspace.noSearchResults',
      reason: 'missing_override',
    })
    const serialized = JSON.stringify(body)
    expect(serialized).not.toContain('private query')
    expect(serialized).not.toContain('कोई परिणाम')
  })

  it('does not emit localization telemetry before or after consent denial', () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)
    resetLocalizationSession()

    stubBrowser({ consent: null })
    formatUiMessage('hi', 'unknown.key' as never)
    expect(fetchMock).not.toHaveBeenCalled()

    stubBrowser({ consent: 'denied' })
    formatUiMessage('hi', 'unknown.key' as never)
    expect(fetchMock).not.toHaveBeenCalled()
  })
})
