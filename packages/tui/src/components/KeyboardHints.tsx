import React from 'react'
import { Box, Text } from 'ink'
import { useStore } from '@nanostores/react'
import { $activeJobId } from '../stores/messages.js'
import { $isBlocked } from '../stores/overlay.js'
import type { LayoutName } from '../lib/appearance.js'

export interface KeyboardHintsProps {
  layout?: LayoutName
}

export function KeyboardHints({ layout = 'workbench' }: KeyboardHintsProps = {}): React.ReactElement {
  const activeJobId = useStore($activeJobId)
  const isBlocked = useStore($isBlocked)

  const hints: string[] = []
  hints.push('Ctrl+C exit')
  hints.push('Ctrl+L clear')
  if (isBlocked) {
    hints.push('Esc dismiss')
  } else if (layout === 'cockpit') {
    if (activeJobId != null) hints.push('/cancel')
    hints.push('1-5 pane', '↑↓ move', '/ filter', ': command', '? help', '^k palette')
  } else if (activeJobId != null) {
    hints.push('/cancel')
    hints.push('^k palette')
  } else {
    hints.push('/compile')
    hints.push('/ats')
    hints.push('/list')
    hints.push('/help')
    hints.push('^k palette')
  }

  return (
    <Box paddingX={1}>
      <Text dimColor>{hints.join('  ·  ')}</Text>
    </Box>
  )
}
