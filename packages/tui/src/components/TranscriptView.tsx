import React, { useRef } from 'react'
import { Box, Static, Text } from 'ink'
import { useStore } from '@nanostores/react'
import { $messages } from '../stores/messages.js'
import { MessageRow } from './MessageRow.js'
import type { Message } from '../stores/messages.js'
import { brandMark, theme, shellAccent } from '../lib/theme.js'

declare const __LATEXY_VERSION__: string
const VERSION: string = __LATEXY_VERSION__

export interface TranscriptViewProps {
  /** 'console' adds the dense speaker rail + compact console styling. */
  variant?: 'default' | 'console'
  /** True while an ancestor is hidden with display="none". */
  hidden?: boolean
}

function WelcomeBanner({ variant = 'default' }: { variant?: 'default' | 'console' }): React.ReactElement {
  const accent = variant === 'console' ? shellAccent('console') : theme.border
  return (
    <Box
      flexDirection="column"
      borderStyle="round"
      borderColor={accent}
      padding={variant === 'console' ? 1 : 2}
      alignSelf="center"
      marginY={variant === 'console' ? 0 : 1}
    >
      <Box gap={1} marginBottom={1}>
        <Text bold color={theme.brand}>{brandMark}</Text>
        <Text bold color={theme.brand}>Latexy</Text>
        <Text dimColor>v{VERSION}</Text>
        {variant === 'console' && <Text color={accent}>console</Text>}
      </Box>
      <Text>LaTeX resume compilation in your terminal</Text>
      <Box marginTop={1} flexDirection="column">
        <Text dimColor>Type <Text color={theme.accent}>/</Text> to see available commands</Text>
        <Text dimColor>Type <Text color={theme.accent}>/help</Text> for documentation</Text>
      </Box>
    </Box>
  )
}

function speakerGlyph(message: Message): { glyph: string; color: string } {
  if (message.role === 'user') return { glyph: '❯', color: shellAccent('console') }
  if (message.role === 'error') return { glyph: '┊', color: theme.error }
  if (message.role === 'system') return { glyph: '┊', color: theme.muted }
  return { glyph: '┊', color: shellAccent('console') }
}

function RailRow({ message }: { message: Message }): React.ReactElement {
  const { glyph, color } = speakerGlyph(message)
  return (
    <Box flexDirection="row">
      <Box flexShrink={0} marginLeft={1}>
        <Text color={color}>{glyph} </Text>
      </Box>
      <Box flexDirection="column" flexGrow={1} flexShrink={1}>
        <MessageRow message={message} />
      </Box>
    </Box>
  )
}

export function TranscriptView({ variant = 'default', hidden = false }: TranscriptViewProps = {}): React.ReactElement {
  const messages = useStore($messages)
  // Ink <Static> advances its index even while display="none" hides it, so
  // messages arriving while hidden would be permanently skipped. Freeze its
  // item list until the view is visible again.
  const frozenCompleted = useRef<Message[]>([])

  if (messages.length === 0) {
    frozenCompleted.current = []
    return (
      <Box flexDirection="column" flexGrow={1} alignItems="center" justifyContent="center">
        <WelcomeBanner variant={variant} />
      </Box>
    )
  }

  const completed: Message[] = []
  const active: Message[] = []

  for (const msg of messages) {
    if (msg.streaming === true || msg.toolState === 'running') {
      active.push(msg)
    } else {
      completed.push(msg)
    }
  }

  if (!hidden) {
    frozenCompleted.current = completed
  } else if (completed.length < frozenCompleted.current.length) {
    // Shrunk (e.g. /clear) while hidden: release everything on unhide so the
    // newly mounted Static renders from index 0 rather than consuming rows hidden.
    frozenCompleted.current = []
  }
  const staticItems = hidden ? frozenCompleted.current : completed

  const renderRow = (msg: Message): React.ReactElement =>
    variant === 'console' ? <RailRow key={msg.id} message={msg} /> : <MessageRow key={msg.id} message={msg} />

  return (
    <Box flexDirection="column" flexGrow={1} overflow="hidden">
      <Static items={staticItems}>
        {(msg) => renderRow(msg)}
      </Static>
      {active.map(msg => renderRow(msg))}
    </Box>
  )
}
