import { describe, expect, it } from 'vitest'
import {
  checkoutFailureReplayUrl,
  REPLAY_TRIAGE_ROUTES,
} from '@/lib/analytics/replay-links'

describe('checkout failure replay filter', () => {
  it('filters only the checkout_failed event and excludes document surfaces', () => {
    const url = checkoutFailureReplayUrl({ projectId: '756020', days: 30 })
    const parsed = JSON.parse(
      decodeURIComponent(new URL(url).searchParams.get('filters') ?? '{}'),
    )
    expect(parsed.date_from).toBe('-30d')
    expect(parsed.filter_group.values[0].values).toEqual([
      { id: 'checkout_failed', type: 'events', order: 0, name: 'checkout_failed' },
    ])
    for (const route of REPLAY_TRIAGE_ROUTES) {
      expect(route.path).not.toMatch(/^\/(?:workspace|workspaces|try|r|u|share|portfolio)(?:\/|$)/)
    }
  })
})
