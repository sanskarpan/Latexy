/**
 * Appearance settings overlay (#1096) — choose the shell layout and colour
 * theme. Applies the selection live and persists it to config.toml.
 */
import React, { useMemo, useRef, useState } from 'react'
import { Box, Text, useInput } from 'ink'
import { useStore } from '@nanostores/react'
import { closeOverlay } from '../../stores/overlay.js'
import { $layout, $themeName, setLayout, setThemeName } from '../../stores/appearance.js'
import {
  LAYOUTS,
  LAYOUT_INFO,
  THEMES,
  THEME_INFO,
  type LayoutName,
  type ThemeName,
} from '../../lib/appearance.js'
import { writeConfig } from '../../lib/config.js'
import { useOverlaySize } from '../../lib/overlay-size.js'
import { theme } from '../../lib/theme.js'

export type AppearanceOption =
  | { kind: 'layout'; layout: LayoutName; label: string; detail: string }
  | { kind: 'theme'; theme: ThemeName; label: string; detail: string }

export const APPEARANCE_OPTIONS: AppearanceOption[] = [
  ...LAYOUTS.map((layout): AppearanceOption => ({
    kind: 'layout',
    layout,
    label: LAYOUT_INFO[layout].label,
    detail: LAYOUT_INFO[layout].description,
  })),
  ...THEMES.map((theme): AppearanceOption => ({
    kind: 'theme',
    theme,
    label: THEME_INFO[theme].label,
    detail: THEME_INFO[theme].description,
  })),
]

/** Apply one option live and persist just that key through the atomic writer. */
export async function applyAppearanceChoice(option: AppearanceOption): Promise<void> {
  if (option.kind === 'layout') {
    setLayout(option.layout)
    await writeConfig({ layout: option.layout })
  } else {
    setThemeName(option.theme)
    await writeConfig({ theme: option.theme })
  }
}

export interface AppearanceOverlayProps {
  initialCursor?: number
}

export function AppearanceOverlay({ initialCursor = 0 }: AppearanceOverlayProps = {}): React.ReactElement {
  const activeLayout = useStore($layout)
  const activeTheme = useStore($themeName)
  const [cursor, setCursor] = useState(() => Math.max(0, Math.min(APPEARANCE_OPTIONS.length - 1, initialCursor)))
  const [status, setStatus] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const mounted = useRef(true)
  const { width: boxWidth } = useOverlaySize()

  const layoutCount = LAYOUTS.length
  const labelWidth = useMemo(() => Math.max(...APPEARANCE_OPTIONS.map((o) => o.label.length)), [])

  React.useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false }
  }, [])

  const apply = (option: AppearanceOption): void => {
    setError(null)
    setStatus(null)
    const appliedLabel = option.kind === 'layout' ? `${option.label} layout` : `${option.label} theme`
    void applyAppearanceChoice(option)
      .then(() => {
        if (!mounted.current) return
        setStatus(`Applied: ${appliedLabel} · saved`)
      })
      .catch((err: unknown) => {
        if (!mounted.current) return
        setStatus(`Applied: ${appliedLabel} · not saved`)
        setError(`Could not save config: ${err instanceof Error ? err.message : String(err)}`)
      })
  }

  useInput((input, key) => {
    if (key.escape) {
      closeOverlay()
      return
    }
    if (key.upArrow || input === 'k') {
      setCursor((c) => (c - 1 + APPEARANCE_OPTIONS.length) % APPEARANCE_OPTIONS.length)
      return
    }
    if (key.downArrow || input === 'j') {
      setCursor((c) => (c + 1) % APPEARANCE_OPTIONS.length)
      return
    }
    if (key.return) {
      const option = APPEARANCE_OPTIONS[cursor]
      if (option) apply(option)
    }
  })

  const renderOption = (option: AppearanceOption, index: number): React.ReactElement => {
    const active = option.kind === 'layout'
      ? option.layout === activeLayout
      : option.theme === activeTheme
    const selected = index === cursor
    return (
      <Box key={`${option.kind}-${index}`} gap={1}>
        <Text color={selected ? theme.accent : undefined}>{selected ? '▸' : ' '}</Text>
        <Box width={Math.max(10, labelWidth + 1)}>
          <Text bold={selected} color={selected ? theme.accent : undefined} wrap="truncate">
            {option.label}
          </Text>
        </Box>
        <Box flexGrow={1}>
          <Text dimColor={!selected} wrap="truncate">{option.detail}</Text>
        </Box>
        <Text color={active ? theme.success : theme.muted}>{active ? '●' : ' '}</Text>
      </Box>
    )
  }

  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={theme.border}
      paddingX={1}
      width={boxWidth}
    >
      <Box justifyContent="space-between">
        <Text bold color={theme.accent}>Appearance</Text>
        <Text dimColor>layout + theme</Text>
      </Box>

      <Box flexDirection="column">
        <Text bold dimColor>Layout</Text>
        {APPEARANCE_OPTIONS.slice(0, layoutCount).map((option, index) => renderOption(option, index))}
      </Box>

      <Box flexDirection="column">
        <Text bold dimColor>Theme</Text>
        {APPEARANCE_OPTIONS.slice(layoutCount).map((option, offset) => renderOption(option, layoutCount + offset))}
      </Box>

      {status != null && (
        <Box>
          <Text color={theme.success}>{status}</Text>
        </Box>
      )}
      {error != null && (
        <Box>
          <Text color={theme.error}>{error}</Text>
        </Box>
      )}

      <Box justifyContent="space-between">
        <Text dimColor>↑↓ select · Enter apply · Esc close</Text>
        <Text dimColor>current: {activeLayout} / {activeTheme}</Text>
      </Box>
    </Box>
  )
}
