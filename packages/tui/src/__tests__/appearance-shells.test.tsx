import React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render } from 'ink-testing-library'
import { Text } from 'ink'
import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

vi.mock('../lib/workbench-data.js', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../lib/workbench-data.js')>()
  return {
    ...actual,
    fetchResumes: vi.fn(async () => []),
    fetchCollectionCounts: vi.fn(async () => ({})),
    fetchDockJobs: vi.fn(async () => []),
  }
})

import { AppShell } from '../components/AppShell.js'
import { ConsoleShell } from '../components/shells/ConsoleShell.js'
import { CockpitShell } from '../components/shells/CockpitShell.js'
import { TranscriptView } from '../components/TranscriptView.js'
import {
  AppearanceOverlay,
  APPEARANCE_OPTIONS,
  applyAppearanceChoice,
} from '../components/overlays/AppearanceOverlay.js'
import { $messages, $activeJobId, addMessage, clearMessages } from '../stores/messages.js'
import { $overlay, $commandPalette, openOverlay, openCommandPalette, closeOverlay, closeCommandPalette } from '../stores/overlay.js'
import {
  $layout,
  $themeName,
  applyAppearanceSettings,
  resetAppearance,
  setLayout,
  setThemeName,
} from '../stores/appearance.js'
import { $workbench, closeWorkbench, invalidateWorkbenchData } from '../stores/workbench.js'
import { $session } from '../stores/session.js'
import { theme, applyTheme, activeThemeName } from '../lib/theme.js'
import { fetchResumes, fetchCollectionCounts, fetchDockJobs, type WbResume, type DockJob } from '../lib/workbench-data.js'

const RESUMES: WbResume[] = [
  { id: 'r1', title: 'senior-swe-2026', ats_score: 84, grade: 'B+', updated_at: new Date(Date.now() - 7200_000).toISOString(), is_pinned: true },
  { id: 'r2', title: 'ml-research', ats_score: 71, grade: 'C+', updated_at: new Date(Date.now() - 259200_000).toISOString() },
]

const JOBS: DockJob[] = [
  { id: 'j1', kind: 'ats.deep', status: 'processing', percent: 62, label: 'senior-swe-2026' },
  { id: 'j2', kind: 'compile', status: 'completed', percent: 100, label: 'senior-swe-2026' },
]

let tempDir = ''
const savedXdg = process.env['XDG_CONFIG_HOME']
const savedEnv = {
  token: process.env['LATEXY_SESSION_TOKEN'],
  api: process.env['LATEXY_API_URL'],
  app: process.env['LATEXY_APP_URL'],
}

function resetWorkbench(seed = false): void {
  $workbench.set({
    active: false,
    focused: 0,
    cursor: [0, 0, 0],
    collectionKey: 'resumes',
    resumes: seed ? RESUMES : [],
    counts: seed ? { resumes: 2, tracker: 1 } : {},
    jobs: seed ? JOBS : [],
    filter: '',
    loading: false,
  })
}

beforeEach(() => {
  tempDir = mkdtempSync(join(tmpdir(), 'latexy-shells-'))
  process.env['XDG_CONFIG_HOME'] = tempDir
  delete process.env['LATEXY_SESSION_TOKEN']
  delete process.env['LATEXY_API_URL']
  delete process.env['LATEXY_APP_URL']
  clearMessages()
  $activeJobId.set(null)
  closeOverlay()
  closeCommandPalette()
  resetAppearance()
  resetWorkbench()
  $session.set({ ...$session.get(), token: null, email: null })
  vi.clearAllMocks()
  vi.mocked(fetchResumes).mockResolvedValue([])
  vi.mocked(fetchCollectionCounts).mockResolvedValue({})
  vi.mocked(fetchDockJobs).mockResolvedValue([])
})

afterEach(() => {
  closeOverlay()
  closeCommandPalette()
  closeWorkbench()
  resetAppearance()
  resetWorkbench()
  $session.set({ ...$session.get(), token: null, email: null })
  clearMessages()
  delete process.env['XDG_CONFIG_HOME']
  if (savedXdg !== undefined) process.env['XDG_CONFIG_HOME'] = savedXdg
  if (savedEnv.token !== undefined) process.env['LATEXY_SESSION_TOKEN'] = savedEnv.token
  if (savedEnv.api !== undefined) process.env['LATEXY_API_URL'] = savedEnv.api
  if (savedEnv.app !== undefined) process.env['LATEXY_APP_URL'] = savedEnv.app
  rmSync(tempDir, { recursive: true, force: true })
})

describe('appearance theme tokens', () => {
  it('keeps semantic tokens and switches palette variants live', () => {
    expect(theme.brand).toBe('blueBright')
    setThemeName('ocean')
    expect(activeThemeName()).toBe('ocean')
    expect($themeName.get()).toBe('ocean')
    expect(theme.brand).not.toBe('blueBright')
    expect(theme.health.healthy).toBe('green')
    expect(theme.plan.free).toBe('gray')
    expect(applyTheme('not-a-theme')).toBe('default')
    expect(theme.brand).toBe('blueBright')
  })
})

describe('Appearance settings overlay and /appearance command', () => {
  it('renders layout and theme options with the current selection marked', () => {
    applyAppearanceSettings('console', 'amber')
    const { lastFrame, unmount } = render(<AppearanceOverlay />)
    const frame = lastFrame() ?? ''
    expect(frame).toContain('Appearance')
    expect(frame).toContain('Workbench')
    expect(frame).toContain('Console')
    expect(frame).toContain('Cockpit')
    expect(frame).toContain('Default')
    expect(frame).toContain('Amber')
    expect(frame).toContain('Ocean')
    expect(frame).toContain('current: console / amber')
    unmount()
  })

  it('applies a choice live and persists it through writeConfig', async () => {
    const layoutOption = APPEARANCE_OPTIONS.find((o) => o.kind === 'layout' && o.layout === 'cockpit')
    const themeOption = APPEARANCE_OPTIONS.find((o) => o.kind === 'theme' && o.theme === 'amber')
    expect(layoutOption).toBeDefined()
    expect(themeOption).toBeDefined()

    await applyAppearanceChoice(layoutOption!)
    await applyAppearanceChoice(themeOption!)
    expect($layout.get()).toBe('cockpit')
    expect($themeName.get()).toBe('amber')
    expect(theme.brand).toBe('yellowBright')

    const { readConfig } = await import('../lib/config.js')
    const cfg = await readConfig()
    expect(cfg.layout).toBe('cockpit')
    expect(cfg.theme).toBe('amber')
  })

  it('/appearance opens the appearance overlay and leaves /settings untouched', async () => {
    const { dispatch } = await import('../commands/dispatch.js')
    await dispatch('/appearance')
    expect($overlay.get()).not.toBeNull()
    expect(React.isValidElement($overlay.get())).toBe(true)
    closeOverlay()

    const { COMMAND_MAP } = await import('../commands/registry.js')
    expect(COMMAND_MAP.get('settings')?.name).toBe('settings')
    expect(COMMAND_MAP.get('settings')?.description).toMatch(/notification/i)
    expect(COMMAND_MAP.get('appearance')?.implemented).toBe(true)
  })

  it('/appearance <layout> [--theme <theme>] applies live and persists', async () => {
    const { dispatch } = await import('../commands/dispatch.js')
    await dispatch('/appearance console --theme amber')
    expect($layout.get()).toBe('console')
    expect($themeName.get()).toBe('amber')
    const { readConfig } = await import('../lib/config.js')
    const cfg = await readConfig()
    expect(cfg.layout).toBe('console')
    expect(cfg.theme).toBe('amber')
    expect($messages.get().some((m) => m.role === 'system' && m.content.includes('Appearance updated'))).toBe(true)
  })

  it('/appearance rejects an unknown layout without mutating or writing', async () => {
    const { dispatch } = await import('../commands/dispatch.js')
    await dispatch('/appearance holodeck')
    expect($layout.get()).toBe('workbench')
    const err = $messages.get().find((m) => m.role === 'error')
    expect(err?.content).toContain('Unknown layout')
    const { readConfig } = await import('../lib/config.js')
    expect((await readConfig()).layout).toBe('workbench')
  })

  it('/appearance <theme> alone changes only the theme and persists', async () => {
    const { dispatch } = await import('../commands/dispatch.js')
    await dispatch('/appearance amber')
    expect($layout.get()).toBe('workbench')
    expect($themeName.get()).toBe('amber')
    const { readConfig } = await import('../lib/config.js')
    const cfg = await readConfig()
    expect(cfg.layout).toBe('workbench')
    expect(cfg.theme).toBe('amber')
  })
})

describe('Console shell', () => {
  it('renders the console header and speaker-rail transcript rows', () => {
    addMessage({ role: 'user', content: 'optimize this for the Stripe role' })
    addMessage({ role: 'assistant', content: 'Tailoring against the JD' })
    const { lastFrame, unmount } = render(<ConsoleShell dispatch={() => {}} />)
    const frame = lastFrame() ?? ''
    expect(frame).toContain('console')
    expect(frame).toContain('optimize this for the Stripe role')
    expect(frame).toContain('Tailoring against the JD')
    expect(frame).toContain('❯')
    expect(frame).toContain('┊')
    // Shared PromptInput/KeyboardHints are part of the console shell too.
    expect(frame).toContain('Ask anything or type /command')
    expect(frame).toContain('Ctrl+C')
    unmount()
  })

  it('TranscriptView console variant reuses MessageRow and shows the rail', () => {
    addMessage({ role: 'system', content: 'job queued' })
    const { lastFrame, unmount } = render(<TranscriptView variant="console" />)
    expect(lastFrame() ?? '').toContain('┊')
    unmount()
  })
})

describe('Cockpit shell', () => {
  it('renders numbered panes with seeded workbench data and jobs', () => {
    resetWorkbench(true)
    addMessage({ role: 'system', content: 'ready' })
    const { lastFrame, unmount } = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={32} />,
    )
    const frame = lastFrame() ?? ''
    expect(frame).toContain('cockpit')
    expect(frame).toContain('1 resumes')
    expect(frame).toContain('2 preview')
    expect(frame).toContain('3 jobs')
    expect(frame).toContain('4 workspace')
    expect(frame).toContain('5 ats')
    expect(frame).toContain('senior-swe-2026')
    expect(frame).toContain('ats.deep')
    // Real transcript output is visible in the workspace pane; ATS pane never
    // invents keyword/structure/impact sub-scores that the API did not return.
    expect(frame).toContain('transcript')
    expect(frame).toContain('ready')
    expect(frame).not.toContain('keywords')
    expect(frame).not.toContain('impact')
    expect(frame).toContain('component breakdown not persisted')
    unmount()
  })

  it('shows full command output and errors in the full-width transcript pane', () => {
    resetWorkbench(true)
    addMessage({ role: 'system', content: 'Available commands: appearance compile optimize ats' })
    addMessage({ role: 'error', content: 'Unknown layout holodeck: choose workbench console cockpit' })
    const { lastFrame, unmount } = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={32} />,
    )
    const frame = lastFrame() ?? ''
    expect(frame).toContain('Unknown layout holodeck: choose workbench console cockpit')
    expect(frame).toContain('Available commands: appearance compile optimize ats')
    unmount()
  })

  it('caps long transcript output to terminal height and marks clipped lines', () => {
    resetWorkbench(true)
    const longOutput = Array.from({ length: 30 }, (_, i) => `line-${i + 1} long transcript output`).join('\n')
    addMessage({ role: 'system', content: longOutput })
    const rows = 30
    const { lastFrame, unmount } = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={rows} />,
    )
    const frame = lastFrame() ?? ''
    expect(frame.split('\n').length).toBeLessThanOrEqual(rows)
    expect(frame).toContain('cockpit')
    expect(frame).toContain('earlier lines')
    expect(frame).toContain('line-30')
    unmount()
  })

  it('keeps all panes within terminal height with many resumes', () => {
    const manyResumes: WbResume[] = Array.from({ length: 12 }, (_, i) => ({
      id: `r${i + 1}`,
      title: `resume-${i + 1}`,
      ats_score: 70 + i,
      grade: 'B',
      updated_at: new Date().toISOString(),
    }))
    for (const rows of [24, 30]) {
      resetWorkbench()
      $workbench.set({
        active: false,
        focused: 0,
        cursor: [0, 0, 0],
        collectionKey: 'resumes',
        resumes: manyResumes,
        counts: { resumes: manyResumes.length },
        jobs: JOBS,
        filter: '',
        loading: false,
      })
      const { lastFrame, unmount } = render(
        <CockpitShell dispatch={() => {}} loadData={false} columns={100} rows={rows} />,
      )
      const frame = lastFrame() ?? ''
      expect(frame.split('\n').length).toBeLessThanOrEqual(rows)
      expect(frame).toContain('cockpit')
      expect(frame).toContain('resume-1')
      unmount()
    }
  })

  it('clears old-account data on token change and reloads after invalidation', async () => {
    $session.set({ ...$session.get(), token: 'token-a' })
    vi.mocked(fetchResumes).mockResolvedValue(RESUMES)
    vi.mocked(fetchCollectionCounts).mockResolvedValue({ resumes: 2 })
    const { lastFrame, unmount } = render(
      <CockpitShell dispatch={() => {}} columns={120} rows={32} />,
    )
    await new Promise((r) => setTimeout(r, 30))
    expect(lastFrame() ?? '').toContain('senior-swe-2026')

    const secondAccount: WbResume = {
      id: 'r3',
      title: 'second-account-resume',
      ats_score: 60,
      grade: 'C',
      updated_at: new Date().toISOString(),
    }
    vi.mocked(fetchResumes).mockResolvedValue([secondAccount])
    $session.set({ ...$session.get(), token: 'token-b' })
    await new Promise((r) => setTimeout(r, 30))
    expect(lastFrame() ?? '').toContain('second-account-resume')
    expect(lastFrame() ?? '').not.toContain('senior-swe-2026')

    vi.mocked(fetchResumes).mockResolvedValue([
      ...RESUMES,
      { ...secondAccount, id: 'r4', title: 'after-new-command' },
    ])
    invalidateWorkbenchData()
    await new Promise((r) => setTimeout(r, 30))
    expect(lastFrame() ?? '').toContain('after-new-command')
    unmount()
  })

  it('renders safely without API data', () => {
    resetWorkbench(false)
    const { lastFrame, unmount } = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={32} />,
    )
    const frame = lastFrame() ?? ''
    expect(frame).toContain('cockpit')
    expect(frame).toContain('no resumes')
    expect(frame).toContain('no active jobs')
    unmount()
  })

  it('falls back to a single focused pane below 84 columns', () => {
    resetWorkbench(true)
    const { lastFrame, unmount } = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={70} rows={28} />,
    )
    const frame = lastFrame() ?? ''
    expect(frame).toContain('narrow')
    expect(frame).toContain('1 resumes')
    expect(frame).toContain('2 preview')
    expect(frame).toContain('senior-swe-2026')
    unmount()
  })

  it('renders help, filter and command mode states', () => {
    resetWorkbench(true)
    const help = render(<CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={32} initialHelp />)
    expect(help.lastFrame() ?? '').toContain('Cockpit help')
    expect(help.lastFrame() ?? '').toContain('1-5 focus pane')
    help.unmount()

    const filtered = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={32} initialFilter="senior" />,
    )
    const filteredFrame = filtered.lastFrame() ?? ''
    expect(filteredFrame).toContain('filter ▎senior')
    expect(filteredFrame).not.toContain('ml-research')
    filtered.unmount()

    const command = render(
      <CockpitShell dispatch={() => {}} loadData={false} columns={120} rows={32} initialCommandMode />,
    )
    expect(command.lastFrame() ?? '').toContain('Ask anything or type /command')
    command.unmount()
  })
})

describe('AppShell layout switching, palette and /workbench', () => {
  it('renders the console layout live and switches back to workbench layout', async () => {
    clearMessages()
    setLayout('console')
    const { lastFrame, unmount } = render(<AppShell />)
    expect(lastFrame() ?? '').toContain('console')

    setLayout('workbench')
    await new Promise((r) => setTimeout(r, 20))
    expect(lastFrame() ?? '').not.toContain('  console')
    unmount()
  })

  it('renders the cockpit layout through AppShell', () => {
    setLayout('cockpit')
    const { lastFrame, unmount } = render(<AppShell />)
    expect(lastFrame() ?? '').toContain('cockpit')
    unmount()
  })

  it('opens the shared command palette with Ctrl+K state across layouts', () => {
    setLayout('console')
    openCommandPalette()
    const { lastFrame, unmount } = render(<AppShell />)
    const frame = lastFrame() ?? ''
    expect($commandPalette.get()).toBe(true)
    expect(frame).toContain('Commands')
    expect(frame).toContain('/appearance')
    expect(frame).not.toContain('console')
    unmount()
    closeCommandPalette()
  })

  it('hides the shell behind a cockpit/console overlay and restores it after close', async () => {
    setLayout('cockpit')
    openOverlay(<Text>Modal overlay content</Text>)
    const { lastFrame, unmount } = render(<AppShell />)
    const frame = lastFrame() ?? ''
    expect(frame).toContain('Modal overlay content')
    expect(frame).not.toContain('cockpit')
    closeOverlay()
    await new Promise((r) => setTimeout(r, 20))
    expect(lastFrame() ?? '').toContain('cockpit')
    unmount()
  })

  it('does not lose messages that arrive while the palette hides the transcript', async () => {
    setLayout('console')
    const { lastFrame, unmount } = render(<AppShell />)
    openCommandPalette()
    addMessage({ role: 'system', content: 'ARRIVED_WHILE_PALETTE_OPEN' })
    await new Promise((r) => setTimeout(r, 20))
    expect(lastFrame() ?? '').not.toContain('ARRIVED_WHILE_PALETTE_OPEN')
    closeCommandPalette()
    await new Promise((r) => setTimeout(r, 20))
    expect(lastFrame() ?? '').toContain('ARRIVED_WHILE_PALETTE_OPEN')
    unmount()
  })

  it('shows a message added after clear while the transcript is hidden', async () => {
    setLayout('console')
    const { lastFrame, unmount } = render(<AppShell />)
    addMessage({ role: 'system', content: 'BEFORE_CLEAR_ONE' })
    addMessage({ role: 'system', content: 'BEFORE_CLEAR_TWO' })
    await new Promise((r) => setTimeout(r, 20))
    clearMessages()
    openCommandPalette()
    addMessage({ role: 'system', content: 'ARRIVED_AFTER_CLEAR_WHILE_HIDDEN' })
    await new Promise((r) => setTimeout(r, 20))
    closeCommandPalette()
    await new Promise((r) => setTimeout(r, 20))
    expect(lastFrame() ?? '').toContain('ARRIVED_AFTER_CLEAR_WHILE_HIDDEN')
    unmount()
  })

  it('/workbench still opens the Miller-columns workbench from another layout', async () => {
    setLayout('console')
    const { dispatch } = await import('../commands/dispatch.js')
    await dispatch('/workbench')
    expect($workbench.get().active).toBe(true)
    const { lastFrame, unmount } = render(<AppShell />)
    const frame = lastFrame() ?? ''
    expect(frame).toContain('workspace')
    expect(frame).toContain('dock')
    unmount()
    closeWorkbench()
  })
})
