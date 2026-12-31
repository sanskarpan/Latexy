/**
 * Live appearance state (#1096): selected shell layout and colour theme.
 *
 * Persistence lives at the command/overlay/startup edges (writeConfig /
 * readConfig) so tests and the settings screen can preview immediately without
 * coupling the store to disk I/O.
 */
import { atom } from 'nanostores'
import {
  DEFAULT_LAYOUT,
  DEFAULT_THEME,
  normalizeLayout,
  normalizeTheme,
  type LayoutName,
  type ThemeName,
} from '../lib/appearance.js'
import { applyTheme } from '../lib/theme.js'

export const $layout = atom<LayoutName>(DEFAULT_LAYOUT)
export const $themeName = atom<ThemeName>(DEFAULT_THEME)

export function setLayout(layout: unknown): LayoutName {
  const next = normalizeLayout(layout)
  $layout.set(next)
  return next
}

export function setThemeName(theme: unknown): ThemeName {
  const next = normalizeTheme(theme)
  applyTheme(next)
  $themeName.set(next)
  return next
}

/** Apply both persisted settings at startup or from the settings screen. */
export function applyAppearanceSettings(layout: unknown, theme: unknown): void {
  setLayout(layout)
  setThemeName(theme)
}

/** Restore defaults in memory (used by tests and logout-style resets). */
export function resetAppearance(): void {
  setLayout(DEFAULT_LAYOUT)
  setThemeName(DEFAULT_THEME)
}
