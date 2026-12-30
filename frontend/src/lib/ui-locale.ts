/**
 * Canonical UI locale vocabulary shared by the i18n catalog, analytics and
 * privacy sanitizers. UI locale is a closed, low-cardinality enum: it is the
 * language the visitor explicitly chose for Latexy's chrome, never an inferred
 * user attribute or the document translation language.
 */
export const UI_LOCALES = ['en', 'hi', 'mr', 'te', 'pa', 'bn'] as const
export type UiLocale = (typeof UI_LOCALES)[number]

export const UI_LOCALE_COOKIE = 'latexy-ui-locale'

const UI_LOCALE_SET = new Set<string>(UI_LOCALES)

export function isUiLocale(value: unknown): value is UiLocale {
  return typeof value === 'string' && UI_LOCALE_SET.has(value)
}

/** Parse a persisted or negotiated locale, returning null for unsupported values. */
export function parseUiLocale(value: string | null | undefined): UiLocale | null {
  const base = (value ?? '').trim().toLowerCase().split('-')[0]
  return isUiLocale(base) ? base : null
}

export function normalizeUiLocale(value: string | null | undefined): UiLocale {
  return parseUiLocale(value) ?? 'en'
}

export function negotiateUiLocale(
  cookieValue: string | null | undefined,
  acceptLanguage: string | null | undefined,
): UiLocale {
  const persisted = parseUiLocale(cookieValue)
  if (persisted) return persisted
  for (const part of (acceptLanguage ?? '').split(',')) {
    const candidate = part.trim().split(';')[0]
    const locale = parseUiLocale(candidate)
    if (locale) return locale
  }
  return 'en'
}

/**
 * Read the persisted UI locale from the same cookie/localStorage pair the
 * provider writes. Malformed percent-encoding and unsupported cookies are
 * ignored rather than thrown so analytics and rendering keep working.
 */
export function readPersistedUiLocale(): UiLocale | null {
  if (typeof document !== 'undefined') {
    const match = document.cookie?.match(/(?:^|;\s*)latexy-ui-locale=([^;]+)/)?.[1]
    if (match !== undefined) {
      try {
        const decoded = decodeURIComponent(match)
        const parsed = parseUiLocale(decoded)
        if (parsed) return parsed
      } catch {
        // Ignore malformed client-controlled cookie values.
      }
    }
  }
  if (typeof window !== 'undefined') {
    try {
      const stored = window.localStorage.getItem(UI_LOCALE_COOKIE)
      if (stored) {
        const parsed = parseUiLocale(stored)
        if (parsed) return parsed
      }
    } catch {
      // Private browsing and blocked storage fall through to the default.
    }
  }
  return null
}

/**
 * Best-effort current UI locale for browser telemetry. Reads the persisted
 * cookie/localStorage choice first, then the <html lang> the provider keeps in
 * sync (which also covers the server-negotiated initial locale).
 */
export function currentUiLocale(): UiLocale {
  const persisted = readPersistedUiLocale()
  if (persisted) return persisted
  if (typeof document !== 'undefined') {
    const parsed = parseUiLocale(document.documentElement?.lang)
    if (parsed) return parsed
  }
  return 'en'
}
