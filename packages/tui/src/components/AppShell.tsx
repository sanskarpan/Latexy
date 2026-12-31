import React, { useCallback } from 'react'
import { Box, useInput, useApp } from 'ink'
import { useStore } from '@nanostores/react'
import { $session } from '../stores/session.js'
import {
  $overlay,
  $commandPalette,
  $isBlocked,
  closeOverlay,
  openCommandPalette,
  closeCommandPalette,
} from '../stores/overlay.js'
import { $ui } from '../stores/ui.js'
import { $layout, $themeName } from '../stores/appearance.js'
import { $workbench } from '../stores/workbench.js'
import { clearMessages } from '../stores/messages.js'
import { StatusBar } from './StatusBar.js'
import { TranscriptView } from './TranscriptView.js'
import { Workbench } from './workbench/Workbench.js'
import { ConsoleHeader } from './shells/ConsoleShell.js'
import { CockpitShell } from './shells/CockpitShell.js'
import { CommandPalette } from './CommandPalette.js'
import { PromptInput } from './PromptInput.js'
import { KeyboardHints } from './KeyboardHints.js'
import { useWSEventRouter } from '../hooks/useJobStream.js'
import { wsClient } from '../lib/ws-client.js'

async function lazyDispatch(input: string): Promise<void> {
  const { dispatch } = await import('../commands/dispatch.js')
  return dispatch(input)
}

export function AppShell(): React.ReactElement {
  const session = useStore($session)
  const overlay = useStore($overlay)
  const ui = useStore($ui)
  const wb = useStore($workbench)
  const layout = useStore($layout)
  // Subscribe so live theme changes re-render the whole shell tree.
  useStore($themeName)
  const paletteOpen = useStore($commandPalette)
  const isBlocked = useStore($isBlocked)
  const { exit } = useApp()

  useWSEventRouter()

  const handleDispatch = useCallback((input: string): void => {
    void lazyDispatch(input)
  }, [])

  useInput((input, key) => {
    if (key.ctrl && input === 'c' && !isBlocked) {
      // Drop the socket and its heartbeat before unmounting; otherwise they are
      // live handles holding the event loop open after the UI is gone.
      wsClient.destroy()
      exit()
      return
    }
    if (key.ctrl && input === 'l') {
      clearMessages()
      return
    }
    if (key.ctrl && input.toLowerCase() === 'k') {
      if (overlay != null) return
      if (paletteOpen) closeCommandPalette()
      else openCommandPalette()
      return
    }
    if (key.escape) {
      if (paletteOpen) {
        closeCommandPalette()
        return
      }
      if (overlay) {
        closeOverlay()
        return
      }
    }
  })

  // Conversation layouts share one mounted TranscriptView so switching between
  // Workbench and Console does not reprint Ink <Static> scrollback. Every slot
  // stays at a stable tree position: the overlay can outlive a layout switch,
  // and the prompt/cockpit state survives palette opens.
  const isConversation = !wb.active && layout !== 'cockpit'
  const fullscreenOverlay = overlay != null && layout !== 'workbench'
  const hideChrome = paletteOpen || fullscreenOverlay
  const overlayVisible = overlay != null

  return (
    <Box flexDirection="column" height="100%">
      <Box flexDirection="column" display={hideChrome ? 'none' : 'flex'}>
        <StatusBar
          email={session.email}
          plan={session.plan}
          health={ui.healthStatus}
          wsConnected={ui.wsConnected}
        />
      </Box>
      <Box flexGrow={1} flexDirection="column" overflow="hidden" display={hideChrome ? 'none' : 'flex'}>
        {wb.active ? (
          <Workbench />
        ) : layout === 'cockpit' ? (
          <CockpitShell dispatch={handleDispatch} />
        ) : (
          <Box flexDirection="column" flexGrow={1} overflow="hidden">
            {layout === 'console' && <ConsoleHeader />}
            <Box flexGrow={1} flexDirection="column" overflow="hidden">
              <TranscriptView
                variant={layout === 'console' ? 'console' : 'default'}
                hidden={hideChrome}
              />
            </Box>
          </Box>
        )}
      </Box>
      {/* Stable overlay slot: workbench places it between transcript and prompt;
          console/cockpit hide the shell and show it alone. */}
      <Box
        flexDirection="column"
        marginX={4}
        marginY={1}
        display={overlayVisible ? 'flex' : 'none'}
      >
        {overlay as React.ReactElement}
      </Box>
      {isConversation && (
        <Box flexDirection="column" display={hideChrome ? 'none' : 'flex'}>
          <PromptInput onSubmit={handleDispatch} />
          <KeyboardHints layout={layout} />
        </Box>
      )}
      {paletteOpen && (
        <CommandPalette onRun={handleDispatch} onClose={closeCommandPalette} />
      )}
    </Box>
  )
}
