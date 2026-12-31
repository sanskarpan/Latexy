/**
 * Selectable TUI layouts and appearance themes (#1096).
 *
 * Kept dependency-free so config parsing, stores and components can all share
 * the same allow-lists and normalisers. Unknown values from a hand-edited
 * config.toml fall back to the defaults instead of breaking startup.
 */
export const LAYOUTS = ['workbench', 'console', 'cockpit'] as const
export type LayoutName = (typeof LAYOUTS)[number]
export const DEFAULT_LAYOUT: LayoutName = 'workbench'

export const THEMES = ['default', 'amber', 'ocean'] as const
export type ThemeName = (typeof THEMES)[number]
export const DEFAULT_THEME: ThemeName = 'default'

export function isLayoutName(value: unknown): value is LayoutName {
  return typeof value === 'string' && (LAYOUTS as readonly string[]).includes(value)
}

export function isThemeName(value: unknown): value is ThemeName {
  return typeof value === 'string' && (THEMES as readonly string[]).includes(value)
}

export function normalizeLayout(value: unknown): LayoutName {
  return isLayoutName(value) ? value : DEFAULT_LAYOUT
}

export function normalizeTheme(value: unknown): ThemeName {
  return isThemeName(value) ? value : DEFAULT_THEME
}

export const LAYOUT_INFO: Record<LayoutName, { label: string; description: string }> = {
  workbench: {
    label: 'Workbench',
    description: 'Classic transcript + /workbench Miller columns and job dock',
  },
  console: {
    label: 'Console',
    description: 'Conversation-first transcript with a dense speaker rail',
  },
  cockpit: {
    label: 'Cockpit',
    description: 'Numbered multi-pane overview (1-5) with jobs, preview and ATS',
  },
}

export const THEME_INFO: Record<ThemeName, { label: string; description: string }> = {
  default: { label: 'Default', description: 'Blue brand and accent on the terminal palette' },
  amber: { label: 'Amber', description: 'Warm amber accent with high-contrast highlights' },
  ocean: { label: 'Ocean', description: 'Cyan / teal accent for a cooler shell' },
}
