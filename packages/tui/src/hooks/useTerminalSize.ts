import { useEffect, useState } from 'react'
import { useStdout } from 'ink'

export interface TerminalSize {
  columns: number
  rows: number
}

/**
 * Live terminal dimensions with explicit test overrides. Falls back to 80x24
 * when Ink is rendered to a stream without TTY dimensions (ink-testing-library).
 */
export function useTerminalSize(override?: Partial<TerminalSize>): TerminalSize {
  const { stdout } = useStdout()
  const [size, setSize] = useState<TerminalSize>(() => ({
    columns: override?.columns ?? stdout?.columns ?? 80,
    rows: override?.rows ?? stdout?.rows ?? 24,
  }))

  useEffect(() => {
    if (override?.columns != null || override?.rows != null) {
      setSize((prev) => ({
        columns: override?.columns ?? stdout?.columns ?? prev.columns,
        rows: override?.rows ?? stdout?.rows ?? prev.rows,
      }))
    }
    if (stdout == null) return
    const measure = (): void => {
      setSize((prev) => ({
        columns: override?.columns ?? stdout.columns ?? 80,
        rows: override?.rows ?? stdout.rows ?? 24,
      }))
    }
    stdout.on('resize', measure)
    measure()
    return () => { stdout.off('resize', measure) }
  }, [stdout, override?.columns, override?.rows])

  return {
    columns: override?.columns ?? size.columns,
    rows: override?.rows ?? size.rows,
  }
}
