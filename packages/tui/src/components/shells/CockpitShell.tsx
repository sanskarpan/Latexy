/**
 * Cockpit shell (#1096) — numbered, keyboard-driven multi-pane overview.
 *
 * Five panes: 1 resumes, 2 preview, 3 jobs, 4 workspace, 5 ats. Uses the shared
 * workbench data store and job poll, degrades to a single focused pane below 84
 * columns, and never assumes the API returned anything.
 */
import React, { useEffect, useMemo, useState } from 'react'
import { Box, Text, useInput } from 'ink'
import { useStore } from '@nanostores/react'
import { shellAccent, theme } from '../../lib/theme.js'
import { COLLECTIONS, type DockJob, type WbResume } from '../../lib/workbench-data.js'
import { $workbench } from '../../stores/workbench.js'
import { $messages, $activeJobId } from '../../stores/messages.js'
import { $isBlocked } from '../../stores/overlay.js'
import { useWorkbenchData } from '../../hooks/useWorkbenchData.js'
import { useTerminalSize } from '../../hooks/useTerminalSize.js'
import { PromptInput } from '../PromptInput.js'
import { KeyboardHints } from '../KeyboardHints.js'
import { ScoreBar, gradeColor, truncate, relTime } from '../workbench/bits.js'
import type { ShellProps } from './contract.js'

export type CockpitPane = 1 | 2 | 3 | 4 | 5

const NARROW_BREAKPOINT = 84
const PANE_LABELS: Record<CockpitPane, string> = {
  1: 'resumes',
  2: 'preview',
  3: 'jobs',
  4: 'workspace · transcript',
  5: 'ats',
}

export interface CockpitShellProps extends ShellProps {
  /** Terminal dimensions override for tests/embeds. */
  columns?: number
  rows?: number
  /** Test hook: skip the shared workbench fetch/poll when data is pre-seeded. */
  loadData?: boolean
  /** Test hooks for deterministic rendering of focus/filter/help states. */
  initialPane?: CockpitPane
  initialHelp?: boolean
  initialFilter?: string
  initialCommandMode?: boolean
}

function jobGlyph(status: string): { glyph: string; color: string } {
  switch (status) {
    case 'processing':
    case 'queued':
      return { glyph: '◐', color: theme.brand }
    case 'completed':
      return { glyph: '✔', color: theme.success }
    case 'failed':
      return { glyph: '✖', color: theme.error }
    case 'cancelled':
      return { glyph: '⊘', color: theme.muted }
    default:
      return { glyph: '•', color: theme.muted }
  }
}

/** Wrap plain transcript text into lines bounded to the workspace pane width. */
function wrapTranscriptText(text: string, width: number): string[] {
  const safeWidth = Math.max(8, Math.floor(width))
  const result: string[] = []
  for (const paragraph of String(text).split(/\r?\n/)) {
    let rest = paragraph.replace(/\s+/g, ' ').trim()
    if (!rest) {
      result.push('')
      continue
    }
    while (rest.length > safeWidth) {
      let cut = rest.lastIndexOf(' ', safeWidth)
      if (cut <= 0) cut = safeWidth
      result.push(rest.slice(0, cut))
      rest = rest.slice(cut).trimStart()
    }
    result.push(rest)
  }
  return result
}

function MiniBar({ percent, color }: { percent: number; color: string }): React.ReactElement {
  const safe = Math.max(0, Math.min(100, Number.isFinite(percent) ? percent : 0))
  const filled = Math.round((safe / 100) * 8)
  return (
    <Text>
      <Text color={color}>{'█'.repeat(filled)}</Text>
      <Text dimColor>{'░'.repeat(Math.max(0, 8 - filled))}</Text>
    </Text>
  )
}

function JobRow({ job }: { job: DockJob }): React.ReactElement {
  const status = job?.status ?? 'unknown'
  const percent = Math.max(0, Math.min(100, Number(job?.percent ?? 0) || 0))
  const { glyph, color } = jobGlyph(status)
  return (
    <Box gap={1}>
      <Text color={color}>{glyph}</Text>
      <Text>{truncate(job?.kind ?? 'job', 12).padEnd(12, ' ')}</Text>
      <MiniBar percent={percent} color={color} />
      <Text dimColor>{status === 'processing' || status === 'queued' ? `${percent}%` : status}</Text>
    </Box>
  )
}

function Pane({
  num,
  label,
  meta,
  focused,
  width,
  grow,
  children,
}: {
  num: CockpitPane
  label: string
  meta?: string
  focused: boolean
  width?: number
  grow?: number
  children: React.ReactNode
}): React.ReactElement {
  return (
    <Box
      flexDirection="column"
      borderStyle={focused ? 'double' : 'round'}
      borderColor={focused ? shellAccent('cockpit') : theme.muted}
      paddingX={1}
      width={width}
      flexGrow={grow}
      flexShrink={1}
      minWidth={0}
      minHeight={0}
      overflow="hidden"
    >
      <Box justifyContent="space-between">
        <Text bold color={focused ? shellAccent('cockpit') : theme.muted} wrap="truncate">
          {num} {label}
        </Text>
        {meta != null && <Text dimColor wrap="truncate">{meta}</Text>}
      </Box>
      {children}
    </Box>
  )
}

export function CockpitShell({
  dispatch,
  columns,
  rows,
  loadData = true,
  initialPane = 1,
  initialHelp = false,
  initialFilter = '',
  initialCommandMode = false,
}: CockpitShellProps): React.ReactElement {
  const s = useStore($workbench)
  const messages = useStore($messages)
  const activeJobId = useStore($activeJobId)
  const isBlocked = useStore($isBlocked)
  const size = useTerminalSize({ columns, rows })
  const [pane, setPane] = useState<CockpitPane>(initialPane)
  const [cursor, setCursor] = useState(0)
  const [filter, setFilter] = useState(initialFilter)
  const [filtering, setFiltering] = useState(false)
  const [helpOpen, setHelpOpen] = useState(initialHelp)
  const [commandMode, setCommandMode] = useState(initialCommandMode)

  useWorkbenchData(loadData)

  const resumes: WbResume[] = Array.isArray(s.resumes) ? s.resumes : []
  const jobs: DockJob[] = Array.isArray(s.jobs) ? s.jobs : []
  const counts = s.counts != null && typeof s.counts === 'object' ? s.counts : {}
  const loading = s.loading === true
  const narrow = size.columns < NARROW_BREAKPOINT

  const filtered = useMemo(() => {
    const needle = filter.trim().toLowerCase()
    if (!needle) return resumes
    return resumes.filter((r) => String(r?.title ?? '').toLowerCase().includes(needle))
  }, [resumes, filter])

  useEffect(() => { setCursor(0) }, [filter])

  const maxIndex = Math.max(0, filtered.length - 1)
  const activeIndex = Math.min(Math.max(0, cursor), maxIndex)
  const selected = filtered[activeIndex]

  const cyclePane = (direction: 1 | -1): void => {
    setPane((current) => {
      const next = ((current - 1 + direction + 5) % 5) + 1
      return next as CockpitPane
    })
  }

  useInput((input, key) => {
    // AppShell owns Ctrl-modified shortcuts (Ctrl+K palette, Ctrl+L clear, Ctrl+C).
    if (key.ctrl || (key.meta && !key.escape)) return
    if (helpOpen) {
      if (key.escape || input === '?') setHelpOpen(false)
      else if (key.tab) cyclePane(key.shift ? -1 : 1)
      return
    }
    if (key.tab) {
      cyclePane(key.shift ? -1 : 1)
      return
    }
    if (/^[1-5]$/.test(input)) {
      setPane(Number(input) as CockpitPane)
      return
    }
    if (input === '?') {
      setHelpOpen(true)
      return
    }
    if (input === '/') {
      setFiltering(true)
      return
    }
    if (input === ':') {
      setCommandMode(true)
      return
    }
    if (input === 'j' || key.downArrow) {
      if (pane === 1) setCursor((c) => Math.min(maxIndex, c + 1))
      return
    }
    if (input === 'k' || key.upArrow) {
      if (pane === 1) setCursor((c) => Math.max(0, c - 1))
      return
    }
    if (key.return) {
      if (pane === 1) setPane(2)
      return
    }
    if (input === 'c' && pane === 1 && selected?.id) {
      dispatch(`/compile ${selected.id}`)
    }
  }, { isActive: !isBlocked && !commandMode && !filtering })

  useInput((input, key) => {
    if (key.ctrl || (key.meta && !key.escape)) return
    if (key.escape) {
      setFiltering(false)
      setFilter('')
      return
    }
    if (key.return) {
      setFiltering(false)
      return
    }
    if (key.backspace || key.delete) {
      setFilter((f) => f.slice(0, -1))
      return
    }
    if (input && !key.ctrl && !key.meta) {
      setFilter((f) => f + input)
    }
  }, { isActive: !isBlocked && filtering })

  useInput((_input, key) => {
    if (key.escape) setCommandMode(false)
  }, { isActive: !isBlocked && commandMode })

  const recentMessages = messages.slice(-8)
  const workspaceSummary = COLLECTIONS.map((coll) => `${coll.label} ${counts[coll.key] ?? '—'}`).join(' · ')
  const transcriptPaneWidth = Math.max(20, size.columns - 4)
  const gridRows = Math.max(9, size.rows - 4)
  const paneInnerHeight = narrow
    ? Math.max(2, size.rows - 7)
    : Math.max(2, Math.floor(gridRows / 3) - 2)
  const transcriptBudget = Math.max(1, paneInnerHeight - 1)
  const paneContentRows = Math.max(1, paneInnerHeight - 1)
  const transcriptLines: Array<{ text: string; color?: string }> = []
  for (const message of recentMessages) {
    const color = message.role === 'error'
      ? theme.error
      : message.role === 'user' ? shellAccent('cockpit') : undefined
    const raw = `${message.role}: ${String(message.content || message.toolName || '')}`
    for (const line of wrapTranscriptText(raw, transcriptPaneWidth)) {
      transcriptLines.push({ text: line, color })
    }
  }
  const showCutMarker = transcriptLines.length > transcriptBudget && transcriptBudget > 1
  const visibleLineBudget = showCutMarker ? transcriptBudget - 1 : transcriptBudget
  const visibleTranscriptLines = transcriptLines.slice(-visibleLineBudget)
  const cutLineCount = transcriptLines.length - visibleTranscriptLines.length

  const filterRows = filtering || filter.length > 0 ? 1 : 0
  const resumeWindow = Math.max(1, paneContentRows - filterRows)
  const resumeStart = Math.max(
    0,
    Math.min(activeIndex - Math.floor(resumeWindow / 2), Math.max(0, filtered.length - resumeWindow)),
  )
  const resumesContent = (
    <>
      {loading && resumes.length === 0 ? (
        <Text dimColor>loading…</Text>
      ) : filtered.length === 0 ? (
        <Text dimColor>{resumes.length === 0 ? '— no resumes —' : '— no matches —'}</Text>
      ) : (
        filtered.slice(resumeStart, resumeStart + resumeWindow).map((r, i) => {
          const index = resumeStart + i
          const active = index === activeIndex
          return (
            <Box key={r?.id ?? index} gap={1}>
              <Text color={active ? shellAccent('cockpit') : theme.muted}>{active && pane === 1 ? '▸' : ' '}</Text>
              <Box flexGrow={1}>
                <Text bold={active} inverse={active && pane === 1} wrap="truncate">
                  {r?.is_pinned ? '● ' : ''}{truncate(String(r?.title ?? 'untitled'), 20)}
                </Text>
              </Box>
              <Text dimColor>{r?.ats_score ?? '—'}</Text>
              <Text color={gradeColor(r?.grade)}>{r?.grade ?? '—'}</Text>
            </Box>
          )
        })
      )}
      {(filtering || filter.length > 0) && (
        <Text dimColor>filter ▎{filter}{filtering ? '▌' : ''}{filtering ? '  esc clear' : ''}</Text>
      )}
    </>
  )

  const previewContent = !selected ? (
    <Text dimColor>{resumes.length === 0 ? '— no resumes —' : 'select a resume in pane 1'}</Text>
  ) : (
    <>
      <Text bold wrap="truncate">{selected.title ?? 'untitled'}</Text>
      <Text dimColor>{selected.type ?? 'resume'}{selected.updated_at ? ` · ${relTime(selected.updated_at)}` : ''}</Text>
      <Box gap={1}>
        <Text bold>{selected.ats_score ?? '—'}</Text>
        <ScoreBar score={typeof selected.ats_score === 'number' ? selected.ats_score : 0} width={10} />
        <Text color={gradeColor(selected.grade)}>{selected.grade ?? '—'}</Text>
      </Box>
      {paneContentRows >= 4 && selected.id ? <Text dimColor wrap="truncate">id {selected.id}</Text> : null}
      {paneContentRows >= 5 && <Text dimColor>1-5 focus · c compile · : command</Text>}
    </>
  )

  const jobsContent = jobs.length === 0 ? (
    <Text dimColor>— no active jobs —{activeJobId ? ` (${truncate(activeJobId, 8)} running)` : ''}</Text>
  ) : (
    jobs.slice(0, paneContentRows).map((job, i) => <JobRow key={job?.id || i} job={job} />)
  )

  const workspaceContent = (
    <>
      {showCutMarker && (
        <Text dimColor wrap="truncate">… {cutLineCount} earlier lines</Text>
      )}
      {transcriptLines.length === 0 ? (
        <Text dimColor>— quiet —</Text>
      ) : (
        visibleTranscriptLines.map((line, index) => (
          <Text key={index} color={line.color} wrap="truncate">{line.text}</Text>
        ))
      )}
      <Text dimColor wrap="truncate">{workspaceSummary}</Text>
    </>
  )

  let atsContent: React.ReactNode
  if (!selected) {
    atsContent = <Text dimColor>— no resumes —</Text>
  } else if (typeof selected.ats_score !== 'number') {
    atsContent = <Text dimColor>no ATS score yet</Text>
  } else {
    const score = Math.max(0, Math.min(100, selected.ats_score))
    atsContent = (
      <>
        <Box gap={1}>
          <Text bold>{score}</Text>
          <ScoreBar score={score} width={10} />
          <Text color={gradeColor(selected.grade)}>{selected.grade ?? '—'}</Text>
        </Box>
        <Text dimColor wrap="truncate">component breakdown not persisted; run /ats to refresh</Text>
      </>
    )
  }

  const paneContent: Record<CockpitPane, React.ReactNode> = {
    1: resumesContent,
    2: previewContent,
    3: jobsContent,
    4: workspaceContent,
    5: atsContent,
  }

  const paneMeta: Record<CockpitPane, string> = {
    1: `${filtered.length}${filter ? `/${resumes.length}` : ''}`,
    2: selected ? truncate(String(selected.title ?? ''), 16) : '',
    3: `${jobs.length} · ${jobs.filter((j) => j?.status === 'processing' || j?.status === 'queued').length} active`,
    4: `${resumes.length} resumes`,
    5: selected?.ats_score != null ? String(selected.ats_score) : '',
  }

  const renderPane = (id: CockpitPane, opts: { width?: number; grow?: number } = {}): React.ReactElement => (
    <Pane
      key={id}
      num={id}
      label={PANE_LABELS[id]}
      meta={paneMeta[id] || undefined}
      focused={pane === id}
      width={opts.width}
      grow={opts.grow}
    >
      {paneContent[id]}
    </Pane>
  )

  return (
    <Box flexDirection="column" flexGrow={1} overflow="hidden">
      <Box paddingX={1} justifyContent="space-between">
        <Text>
          <Text bold color={theme.brand}>⬡ latexy</Text>
          <Text color={shellAccent('cockpit')}>  cockpit</Text>
          {selected && <Text dimColor>  {truncate(String(selected.title ?? ''), 20)}</Text>}
        </Text>
        <Text dimColor>{narrow ? 'narrow' : `${resumes.length} resumes · ${jobs.length} jobs`}</Text>
      </Box>

      {helpOpen ? (
        <Box
          flexDirection="column"
          flexGrow={1}
          borderStyle="round"
          borderColor={shellAccent('cockpit')}
          paddingX={1}
          overflow="hidden"
        >
          <Text bold color={theme.brand}>Cockpit help</Text>
          <Text>1-5 focus pane · Tab / Shift+Tab cycle panes</Text>
          <Text>↑↓ or j/k move resume cursor (pane 1) · Enter open preview</Text>
          <Text>/ filter resumes · Esc clear filter · c compile selected</Text>
          <Text>: command line (slash commands + suggestions) · ^k palette</Text>
          <Text>? toggle this help · Ctrl+C exit · Ctrl+L clear transcript</Text>
          <Text dimColor>Press ? or Esc to close help</Text>
        </Box>
      ) : narrow ? (
        <Box flexDirection="column" flexGrow={1} overflow="hidden">
          <Box paddingX={1} gap={1} flexWrap="wrap">
            {([1, 2, 3, 4, 5] as CockpitPane[]).map((id) => (
              <Text key={id} bold={pane === id} inverse={pane === id} color={pane === id ? shellAccent('cockpit') : undefined}>
                {id} {PANE_LABELS[id]}
              </Text>
            ))}
          </Box>
          <Box flexGrow={1} flexDirection="column" overflow="hidden">
            {renderPane(pane, { grow: 1 })}
          </Box>
        </Box>
      ) : (
        <Box flexDirection="column" flexGrow={1} minHeight={0} overflow="hidden">
          <Box flexDirection="row" flexGrow={1} minHeight={0} overflow="hidden">
            {renderPane(1, { width: Math.max(28, Math.min(38, Math.floor(size.columns * 0.32))) })}
            {renderPane(2, { grow: 1 })}
          </Box>
          <Box flexDirection="row" flexGrow={1} minHeight={0} overflow="hidden">
            {renderPane(4, { grow: 1 })}
          </Box>
          <Box flexDirection="row" flexGrow={1} minHeight={0} overflow="hidden">
            {renderPane(3, { grow: 1 })}
            {renderPane(5, { grow: 1 })}
          </Box>
        </Box>
      )}

      {commandMode ? (
        <PromptInput
          onSubmit={(input) => {
            setCommandMode(false)
            dispatch(input)
          }}
        />
      ) : (
        <KeyboardHints layout="cockpit" />
      )}
    </Box>
  )
}
