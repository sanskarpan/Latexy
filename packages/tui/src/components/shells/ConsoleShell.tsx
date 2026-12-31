/**
 * Console shell (#1096) — conversation-first. Reuses the existing TranscriptView
 * (with the dense speaker-rail variant), PromptInput/SlashSuggestions and
 * KeyboardHints so commands behave identically to the other shells.
 */
import React from 'react'
import { Box, Text } from 'ink'
import { brandMark, theme, shellAccent } from '../../lib/theme.js'
import { TranscriptView } from '../TranscriptView.js'
import { PromptInput } from '../PromptInput.js'
import { KeyboardHints } from '../KeyboardHints.js'
import type { ShellProps } from './contract.js'

export function ConsoleHeader(): React.ReactElement {
  const accent = shellAccent('console')
  return (
    <Box paddingX={1} justifyContent="space-between">
      <Text>
        <Text bold color={theme.brand}>{brandMark} latexy</Text>
        <Text color={accent}>  console</Text>
      </Text>
      <Text dimColor>type / for commands · ^k palette</Text>
    </Box>
  )
}

export function ConsoleShell({ dispatch }: ShellProps): React.ReactElement {
  return (
    <Box flexDirection="column" flexGrow={1} overflow="hidden">
      <ConsoleHeader />
      <Box flexGrow={1} flexDirection="column" overflow="hidden">
        <TranscriptView variant="console" />
      </Box>
      <PromptInput onSubmit={dispatch} />
      <KeyboardHints layout="console" />
    </Box>
  )
}
