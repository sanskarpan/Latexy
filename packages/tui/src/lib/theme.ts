import { normalizeTheme, type LayoutName, type ThemeName } from './appearance.js'

export const brandMark = '└┐'

export interface ThemePalette {
  brand: string
  accent: string
  success: string
  warning: string
  error: string
  muted: string
  border: string
  health: {
    healthy: string
    degraded: string
    unhealthy: string
    unknown: string
  }
  plan: {
    free: string
    basic: string
    pro: string
    byok: string
    team: string
  }
  /** Per-shell accent colour (Console / Cockpit / Workbench). */
  shell: Record<LayoutName, string>
}

const BASE_THEME: ThemePalette = {
  brand: 'blueBright',
  accent: 'blue',
  success: 'green',
  warning: 'yellow',
  error: 'red',
  muted: 'gray',
  border: 'blueBright',
  health: {
    healthy: 'green',
    degraded: 'yellow',
    unhealthy: 'red',
    unknown: 'gray',
  },
  plan: {
    free: 'gray',
    basic: 'blue',
    pro: 'cyan',
    byok: 'magenta',
    team: 'green',
  },
  shell: {
    workbench: 'blueBright',
    console: 'cyan',
    cockpit: 'magenta',
  },
}

export const THEME_VARIANTS: Record<ThemeName, ThemePalette> = {
  default: BASE_THEME,
  amber: {
    ...BASE_THEME,
    brand: 'yellowBright',
    accent: 'yellow',
    border: 'yellow',
    shell: {
      workbench: 'yellowBright',
      console: 'yellow',
      cockpit: 'yellowBright',
    },
  },
  ocean: {
    ...BASE_THEME,
    brand: 'cyanBright',
    accent: 'cyan',
    border: 'cyanBright',
    shell: {
      workbench: 'cyanBright',
      console: 'cyan',
      cockpit: 'cyanBright',
    },
  },
}

let activeTheme: ThemeName = 'default'

/**
 * Semantic theme tokens. The shape and default values are unchanged from the
 * original single-theme export; selecting another theme mutates the same object
 * in place so every existing component keeps reading live tokens.
 */
export const theme: ThemePalette = {
  ...BASE_THEME,
  health: { ...BASE_THEME.health },
  plan: { ...BASE_THEME.plan },
  shell: { ...BASE_THEME.shell },
}

export function activeThemeName(): ThemeName {
  return activeTheme
}

/** Apply one of the selectable palettes live. Unknown names fall back safely. */
export function applyTheme(name: unknown): ThemeName {
  const nextName = normalizeTheme(name)
  const next = THEME_VARIANTS[nextName]
  activeTheme = nextName
  theme.brand = next.brand
  theme.accent = next.accent
  theme.success = next.success
  theme.warning = next.warning
  theme.error = next.error
  theme.muted = next.muted
  theme.border = next.border
  theme.health = { ...next.health }
  theme.plan = { ...next.plan }
  theme.shell = { ...next.shell }
  return nextName
}

/** Accent associated with a shell/layout. */
export function shellAccent(layout: LayoutName): string {
  return theme.shell[layout] ?? theme.accent
}
