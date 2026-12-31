import React from 'react'
import { describe, expect, it, vi } from 'vitest'
import { render } from 'ink-testing-library'
import {
  measurePaletteGeometry,
  NESTED_POPUP_OFFSET_X,
  NESTED_POPUP_OFFSET_Y,
} from '../lib/palette-size.js'
import {
  CommandPalette,
  filterPaletteCommands,
  paletteSelectionInput,
  runPaletteSelection,
} from '../components/CommandPalette.js'

describe('command palette geometry (lazygit proportions)', () => {
  it('floors width at 80 on a standard 80-col terminal and centres it', () => {
    const g = measurePaletteGeometry(80, 24)
    expect(g.width).toBe(80)
    expect(g.left).toBe(0)
    expect(g.maxHeight).toBe(18)
    expect(g.height).toBeLessThanOrEqual(18)
  })

  it('uses 4/7 of columns between the floor and 90-column cap', () => {
    const wide = measurePaletteGeometry(120, 30)
    // floor(120 * 4 / 7) = 68 -> floor 80
    expect(wide.width).toBe(80)
    expect(wide.left).toBe(20)
    // floor(160 * 4 / 7) = 91 -> capped at 90
    const capped = measurePaletteGeometry(160, 30)
    expect(capped.width).toBe(90)
    expect(capped.left).toBe(35)
    const huge = measurePaletteGeometry(300, 30)
    expect(huge.width).toBe(90)
    expect(huge.left).toBe(105)
  })

  it('never draws wider than a narrow terminal', () => {
    const g = measurePaletteGeometry(60, 20)
    expect(g.width).toBe(60)
    expect(g.left).toBe(0)
    expect(g.height).toBeLessThanOrEqual(Math.floor(20 * 3 / 4))
  })

  it('caps height at three quarters of terminal rows and centres vertically', () => {
    const short = measurePaletteGeometry(120, 10, { contentRows: 20 })
    expect(short.height).toBe(7) // floor(10 * 3 / 4)
    expect(short.top).toBe(1) // floor((10 - 7) / 2)
    const compact = measurePaletteGeometry(120, 30, { contentRows: 8 })
    expect(compact.height).toBe(8)
    expect(compact.maxHeight).toBe(22)
    expect(compact.top).toBe(11)
  })

  it('offsets nested popups by +2 columns / +1 row', () => {
    const base = measurePaletteGeometry(140, 30, { contentRows: 10 })
    const nested = measurePaletteGeometry(140, 30, { contentRows: 10, nested: true })
    expect(nested.width).toBe(base.width)
    expect(nested.left).toBe(base.left + NESTED_POPUP_OFFSET_X)
    expect(nested.top).toBe(base.top + NESTED_POPUP_OFFSET_Y)
  })
})

describe('command palette selection', () => {
  it('ranks name-prefix matches before description matches', () => {
    const matches = filterPaletteCommands('app')
    expect(matches[0]?.name).toBe('appearance')
  })

  it('converts selection to the slash dispatch input', () => {
    expect(paletteSelectionInput({ name: 'appearance' })).toBe('/appearance')
  })

  it('wires selection through the shared dispatcher callback', () => {
    const onRun = vi.fn()
    const input = runPaletteSelection({ name: 'help' }, onRun)
    expect(input).toBe('/help')
    expect(onRun).toHaveBeenCalledWith('/help')
  })
})

describe('CommandPalette rendering', () => {
  it('renders filtered commands with the appearance command available', () => {
    const { lastFrame, unmount } = render(
      <CommandPalette onRun={() => {}} columns={120} rows={30} initialQuery="app" />,
    )
    const frame = lastFrame() ?? ''
    expect(frame).toContain('Commands')
    expect(frame).toContain('/appearance')
    expect(frame).toContain('local')
    unmount()
  })

  it('renders an empty state for an unmatched query', () => {
    const { lastFrame, unmount } = render(
      <CommandPalette onRun={() => {}} columns={120} rows={30} initialQuery="zzzznomatch" />,
    )
    expect(lastFrame() ?? '').toContain('no matching commands')
    unmount()
  })
})
