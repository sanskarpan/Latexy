/**
 * Shared deadlines for user-triggered actions that cross the API/worker boundary.
 *
 * A timeout is a UI contract, not a cancellation of server-side work. Callers
 * keep their request reference/generation guard so a late response cannot
 * navigate or mutate a different document after the deadline is shown.
 */

export const ACTION_TIMEOUTS = {
  /** Cover-letter generation is an LLM run; fail visibly after 30 seconds. */
  coverLetterGenerationMs: 30_000,
  /** Guided builder creation must show a timeout by 10 seconds. */
  builderCreationMs: 10_000,
  /** Template use must reach an editor or a typed error within 15 seconds. */
  templateUseMs: 15_000,
  /** PDF preservation/extraction and adaptation use the same 15s budget. */
  pdfImportMs: 15_000,
} as const

export type ActionStepState = 'done' | 'current' | 'pending'

/** Wrap an operation so callers can surface a typed deadline failure. */
export class ActionTimeoutError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'ActionTimeoutError'
  }
}

export function isActionTimeoutError(error: unknown): error is ActionTimeoutError {
  return error instanceof ActionTimeoutError
    || (error instanceof Error && error.name === 'ActionTimeoutError')
}

/** Start a deadline and return an idempotent cleanup for unmount/navigation. */
export function startActionTimeout(onTimeout: () => void, timeoutMs: number): () => void {
  const timer = setTimeout(onTimeout, timeoutMs)
  let active = true
  return () => {
    if (!active) return
    active = false
    clearTimeout(timer)
  }
}

/** Tick a view-layer elapsed counter without owning the request itself. */
export function startElapsedTicker(
  onTick: (elapsed: number) => void,
  startedAt: number,
  intervalMs = 500,
): () => void {
  const timer = setInterval(() => onTick(elapsedSeconds(startedAt)), intervalMs)
  let active = true
  return () => {
    if (!active) return
    active = false
    clearInterval(timer)
  }
}

export function elapsedSeconds(startedAt: number, now = Date.now()): number {
  return Math.max(0, Math.floor((now - startedAt) / 1_000))
}

export function stepState(index: number, currentIndex: number): ActionStepState {
  if (index < currentIndex) return 'done'
  if (index === currentIndex) return 'current'
  return 'pending'
}
