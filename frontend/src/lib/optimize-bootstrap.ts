/** The optimize bootstrap must resolve or report a bounded failure in this window. */
export const OPTIMIZE_LOAD_TIMEOUT_MS = 8_000

type TimerHandle = ReturnType<typeof setTimeout>

export type BootstrapDeadline = {
  /** (Re)start the bounded wait. A second start replaces the previous timer. */
  start: () => void
  /** Stop the wait without firing the timeout callback. */
  cancel: () => void
  fired: () => boolean
}

/**
 * One-shot deadline used by the optimize shell. Kept independent of React so a
 * stuck session/entitlement/resume request can be tested without a DOM.
 */
export function createBootstrapDeadline(
  onTimeout: () => void,
  timeoutMs: number = OPTIMIZE_LOAD_TIMEOUT_MS,
  schedule: (callback: () => void, ms: number) => TimerHandle = setTimeout,
  clear: (handle: TimerHandle) => void = clearTimeout,
): BootstrapDeadline {
  let handle: TimerHandle | null = null
  let fired = false
  const stop = () => {
    if (handle !== null) {
      clear(handle)
      handle = null
    }
  }
  return {
    start() {
      stop()
      fired = false
      handle = schedule(() => {
        handle = null
        fired = true
        onTimeout()
      }, timeoutMs)
    },
    cancel() {
      stop()
      fired = false
    },
    fired: () => fired,
  }
}
