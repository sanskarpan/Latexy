import { describe, expect, it } from 'vitest'
import {
  MAX_ACTIVITY_ROWS,
  formatActivityTime,
  mergeActivityRows,
} from '@/lib/admin-activity'
import type { AdminActivityEvent } from '@/lib/api-client'

function event(id: string, created_at = '2026-11-26T08:00:00+00:00'): AdminActivityEvent {
  return {
    id,
    category: 'compile',
    event: 'compile_completed',
    created_at,
    href: '/admin?tab=analytics',
  }
}

describe('admin live activity feed helpers', () => {
  it('dedupes replayed rows and keeps the newest-first order', () => {
    const previous = [event('compile:b'), event('compile:a')]
    const incoming = [event('compile:c'), event('compile:b')]
    const merged = mergeActivityRows(previous, incoming)
    expect(merged.map((row) => row.id)).toEqual(['compile:c', 'compile:b', 'compile:a'])
  })

  it('bounds the retained buffer', () => {
    const rows = Array.from({ length: MAX_ACTIVITY_ROWS + 40 }, (_, index) =>
      event(`compile:${index}`),
    )
    const merged = mergeActivityRows([], rows)
    expect(merged).toHaveLength(MAX_ACTIVITY_ROWS)
    expect(merged[0].id).toBe('compile:0')
    expect(merged[MAX_ACTIVITY_ROWS - 1].id).toBe(`compile:${MAX_ACTIVITY_ROWS - 1}`)
  })

  it('formats recent and older timestamps with a safe fallback', () => {
    const now = Date.parse('2026-11-26T08:00:30+00:00')
    expect(formatActivityTime('2026-11-26T08:00:00+00:00', now)).toBe('30s ago')
    expect(formatActivityTime('2026-11-26T07:30:00+00:00', now)).toBe('30m ago')
    expect(formatActivityTime('not-a-date', now)).toBe('—')
  })
})
