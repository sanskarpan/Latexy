import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  ACTION_TIMEOUTS,
  ActionTimeoutError,
  elapsedSeconds,
  isActionTimeoutError,
  startActionTimeout,
  startElapsedTicker,
  stepState,
} from '@/lib/action-timeout'

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(1_000)
})
afterEach(() => vi.useRealTimers())

describe('action deadlines', () => {
  it('fires one typed deadline and can be cleaned up before it fires', () => {
    const onTimeout = vi.fn()
    const cancel = startActionTimeout(onTimeout, ACTION_TIMEOUTS.builderCreationMs)
    vi.advanceTimersByTime(ACTION_TIMEOUTS.builderCreationMs - 1)
    expect(onTimeout).not.toHaveBeenCalled()
    vi.advanceTimersByTime(1)
    expect(onTimeout).toHaveBeenCalledOnce()
    cancel()
    vi.advanceTimersByTime(ACTION_TIMEOUTS.builderCreationMs)
    expect(onTimeout).toHaveBeenCalledOnce()
  })

  it('uses the acceptance budgets for each audited action', () => {
    expect(ACTION_TIMEOUTS.coverLetterGenerationMs).toBe(30_000)
    expect(ACTION_TIMEOUTS.builderCreationMs).toBe(10_000)
    expect(ACTION_TIMEOUTS.templateUseMs).toBe(15_000)
    expect(ACTION_TIMEOUTS.pdfImportMs).toBe(15_000)
  })

  it('ticks elapsed seconds and stops on cleanup', () => {
    const ticks: number[] = []
    const cancel = startElapsedTicker(ticks.push.bind(ticks), 1_000, 500)
    vi.advanceTimersByTime(1_000)
    expect(ticks[ticks.length - 1]).toBe(1)
    cancel()
    vi.advanceTimersByTime(2_000)
    expect(ticks[ticks.length - 1]).toBe(1)
    expect(elapsedSeconds(1_000, 4_400)).toBe(3)
    expect(elapsedSeconds(4_400, 1_000)).toBe(0)
  })

  it('classifies timeout errors without swallowing ordinary failures', () => {
    expect(isActionTimeoutError(new ActionTimeoutError('late'))).toBe(true)
    expect(isActionTimeoutError(new Error('HTTP 500'))).toBe(false)
  })

  it('marks completed, current and pending steps', () => {
    expect(stepState(0, 1)).toBe('done')
    expect(stepState(1, 1)).toBe('current')
    expect(stepState(2, 1)).toBe('pending')
  })
})
