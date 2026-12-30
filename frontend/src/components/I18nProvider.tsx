'use client'

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import {
  formatUiMessage,
  formatUiPlural,
  normalizeUiLocale,
  readPersistedUiLocale,
  UI_LOCALE_COOKIE,
  type UiLocale,
  type UiMessageKey,
} from '@/lib/i18n'
import { trackLocalizationEvent } from '@/lib/analytics/localization'

export { UI_LOCALE_COOKIE }

interface I18nContextValue {
  locale: UiLocale
  setLocale: (locale: UiLocale) => void
  t: (key: UiMessageKey, values?: Record<string, string | number>) => string
  tp: (key: 'workspace.updatedDays' | 'workspace.resumeCount', count: number) => string
}

const I18nContext = createContext<I18nContextValue | null>(null)

export function I18nProvider({ children, initialLocale = 'en' }: { children: React.ReactNode; initialLocale?: UiLocale }) {
  const [locale, setLocaleState] = useState<UiLocale>(() => normalizeUiLocale(initialLocale))
  const localeRef = useRef<UiLocale>(locale)

  useEffect(() => {
    const persisted = readPersistedUiLocale()
    if (persisted && persisted !== initialLocale) {
      localeRef.current = persisted
      setLocaleState(persisted)
    }
  }, [initialLocale])

  useEffect(() => {
    localeRef.current = locale
    document.documentElement.lang = locale
  }, [locale])

  const setLocale = useCallback((next: UiLocale) => {
    const safeLocale = normalizeUiLocale(next)
    const previous = localeRef.current
    if (previous !== safeLocale) {
      trackLocalizationEvent({
        action: 'locale_switch',
        uiLocale: safeLocale,
        fromLocale: previous,
        reason: 'user_selected',
      })
    }
    localeRef.current = safeLocale
    setLocaleState(safeLocale)
    document.cookie = `${UI_LOCALE_COOKIE}=${encodeURIComponent(safeLocale)}; Path=/; Max-Age=31536000; SameSite=Lax`
    try {
      window.localStorage.setItem(UI_LOCALE_COOKIE, safeLocale)
    } catch {
      // Private browsing and blocked storage should not prevent the selector.
    }
  }, [])

  const value = useMemo<I18nContextValue>(() => ({
    locale,
    setLocale,
    t: (key, values) => formatUiMessage(locale, key, values),
    tp: (key, count) => formatUiPlural(locale, key, count),
  }), [locale, setLocale])

  return <I18nContext.Provider value={value}>{children}</I18nContext.Provider>
}

export function useI18n(): I18nContextValue {
  const context = useContext(I18nContext)
  if (!context) throw new Error('useI18n must be used within I18nProvider')
  return context
}
