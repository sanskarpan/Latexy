/**
 * Shared command palette (#1096) — opened with Ctrl+K from every shell.
 *
 * Geometry follows lazygit's popup proportions (see lib/palette-size.ts).
 * Selection routes through the same slash dispatcher as typing the command.
 */
import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Box, Text, useInput } from 'ink'
import { IMPLEMENTED_COMMANDS, type SlashCommand } from '../commands/registry.js'
import { measurePaletteGeometry } from '../lib/palette-size.js'
import { useTerminalSize } from '../hooks/useTerminalSize.js'
import { theme } from '../lib/theme.js'
import { CtrlSafeTextInput } from './CtrlSafeTextInput.js'

export interface CommandPaletteProps {
  /** Receives the slash command to dispatch (e.g. "/help"). */
  onRun: (input: string) => void
  onClose?: () => void
  columns?: number
  rows?: number
  initialQuery?: string
}

/** Ranked matches: command-name prefix first, then description / other name matches. */
export function filterPaletteCommands(query: string, commands: SlashCommand[] = IMPLEMENTED_COMMANDS): SlashCommand[] {
  const q = query.trim().toLowerCase()
  if (!q) return commands
  const byName = commands.filter((c) => c.name.toLowerCase().startsWith(q))
  const byOther = commands.filter((c) => {
    if (c.name.toLowerCase().startsWith(q)) return false
    return c.name.toLowerCase().includes(q) || c.description.toLowerCase().includes(q)
  })
  return [...byName, ...byOther]
}

/** Convert a palette selection into the exact slash input dispatched elsewhere. */
export function paletteSelectionInput(command: Pick<SlashCommand, 'name'>): string {
  return `/${command.name}`
}

/** Shared selection helper used by the component and unit tests. */
export function runPaletteSelection(command: Pick<SlashCommand, 'name'>, onRun: (input: string) => void): string {
  const input = paletteSelectionInput(command)
  onRun(input)
  return input
}

export function CommandPalette({
  onRun,
  onClose,
  columns,
  rows,
  initialQuery = '',
}: CommandPaletteProps): React.ReactElement {
  const [query, setQuery] = useState(initialQuery)
  const [selectedIndex, setSelectedIndex] = useState(0)
  const size = useTerminalSize({ columns, rows })
  const matches = useMemo(() => filterPaletteCommands(query), [query])

  // A changed query is a new result set: select the top match again rather than
  // silently keeping an old index and running a different command on Enter.
  useEffect(() => {
    setSelectedIndex(0)
  }, [query])

  // Header + filter + overflow line + footer + top/bottom borders = 6 rows.
  const chromeRows = 6
  const geometry = measurePaletteGeometry(size.columns, size.rows, {
    contentRows: matches.length + chromeRows,
  })
  const listHeight = Math.max(1, geometry.height - chromeRows)
  const windowStart = Math.max(0, Math.min(selectedIndex - Math.floor(listHeight / 2), matches.length - listHeight))
  const visible = matches.slice(Math.max(0, windowStart), Math.max(0, windowStart) + listHeight)
  const selected = matches[selectedIndex]
  const selectedRef = useRef(selected)
  selectedRef.current = selected

  const choose = (): void => {
    const command = selectedRef.current
    if (!command) return
    runPaletteSelection(command, onRun)
    onClose?.()
  }

  // Enter/arrow navigation. Text entry/backspace is handled by CtrlSafeTextInput.
  useInput((_input, key) => {
    if (key.escape) {
      onClose?.()
      return
    }
    if (key.upArrow) {
      setSelectedIndex((i) => (matches.length === 0 ? 0 : (i - 1 + matches.length) % matches.length))
      return
    }
    if (key.downArrow) {
      setSelectedIndex((i) => (matches.length === 0 ? 0 : (i + 1) % matches.length))
      return
    }
    if (key.return) {
      choose()
    }
  })

  return (
    <Box flexDirection="column" flexGrow={1} overflow="hidden">
      <Box flexDirection="column" width={geometry.width} marginLeft={geometry.left} marginTop={geometry.top}>
        <Box
          flexDirection="column"
          borderStyle="round"
          borderColor={theme.brand}
          paddingX={1}
          width={geometry.width}
        >
          <Box justifyContent="space-between">
            <Text bold color={theme.brand}>Commands</Text>
            <Text dimColor>{matches.length} / {IMPLEMENTED_COMMANDS.length}  ·  ^k close</Text>
          </Box>
          <Box gap={1}>
            <Text color={theme.accent}>❯</Text>
            <CtrlSafeTextInput
              value={query}
              onChange={setQuery}
              placeholder="type to filter commands…"
              focus
            />
          </Box>
          <Box flexDirection="column">
            {matches.length === 0 ? (
              <Text dimColor>no matching commands</Text>
            ) : (
              visible.map((cmd, i) => {
                const index = Math.max(0, windowStart) + i
                const active = index === selectedIndex
                return (
                  <Box key={cmd.name} gap={1}>
                    <Text color={active ? theme.accent : undefined} bold={active} underline={active}>
                      {active ? '▸' : ' '} /{cmd.name}
                    </Text>
                    <Box flexGrow={1}>
                      <Text dimColor={!active} wrap="truncate">{cmd.description}</Text>
                    </Box>
                    <Text dimColor>{cmd.isLocal ? 'local' : 'api'}</Text>
                  </Box>
                )
              })
            )}
            {matches.length > listHeight && (
              <Text dimColor>… {matches.length - listHeight} more (type to narrow)</Text>
            )}
          </Box>
          <Box justifyContent="space-between">
            <Text dimColor>↑↓ navigate · Enter run · Esc close</Text>
            <Text dimColor>{selected ? paletteSelectionInput(selected) : ''}</Text>
          </Box>
        </Box>
      </Box>
    </Box>
  )
}
