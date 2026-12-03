// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getAdminReferralSummary: vi.fn(),
  downloadAdminReferralSummaryCsv: vi.fn(),
  getAdminAtsScoreDistribution: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminReferralAnalytics from '@/components/admin/AdminReferralAnalytics'
import AdminAtsScoreDistribution from '@/components/admin/AdminAtsScoreDistribution'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

function referralPayload(includeInternal: boolean) {
  return {
    start_date: '2026-11-01',
    end_date: '2026-11-30',
    generated_at: '2026-11-30T12:00:00Z',
    minimum_users: 5,
    suppressed: true,
    reconciliation: {},
    cohort: {
      include_test_accounts: includeInternal,
      excluded_test_accounts: 12,
      filter: includeInternal
        ? 'all accounts'
        : 'internal/test accounts excluded (users.is_test_account = false)',
    },
  }
}

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.clearAllMocks()
})

describe('representative admin analytics cohort toggles', () => {
  it('referral analytics reloads with include_internal and renders the cohort it receives', async () => {
    api.getAdminReferralSummary.mockImplementation(
      async (params: { include_internal?: boolean }) =>
        referralPayload(Boolean(params.include_internal)),
    )

    await act(async () => {
      root.render(createElement(AdminReferralAnalytics, { days: 30 }))
    })

    expect(api.getAdminReferralSummary).toHaveBeenCalledTimes(1)
    expect(api.getAdminReferralSummary).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: 30, include_internal: false }),
    )
    expect(container.textContent).toContain('internal/test accounts excluded')
    expect(container.textContent).toContain('12 flagged account(s)')

    const checkbox = container.querySelector(
      'input[type="checkbox"]',
    ) as HTMLInputElement | null
    expect(checkbox).not.toBeNull()
    await act(async () => {
      checkbox!.click()
    })

    expect(api.getAdminReferralSummary).toHaveBeenCalledTimes(2)
    expect(api.getAdminReferralSummary).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: 30, include_internal: true }),
    )
    expect(container.textContent).toContain('internal/test accounts included')
  })

  it('ATS score distribution reloads with include_internal when the shared toggle changes', async () => {
    api.getAdminAtsScoreDistribution.mockResolvedValue(null)

    await act(async () => {
      root.render(createElement(AdminAtsScoreDistribution))
    })

    expect(api.getAdminAtsScoreDistribution).toHaveBeenCalledTimes(1)
    expect(api.getAdminAtsScoreDistribution).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: 30, include_internal: false }),
    )

    const checkbox = container.querySelector(
      'input[type="checkbox"]',
    ) as HTMLInputElement | null
    expect(checkbox).not.toBeNull()
    await act(async () => {
      checkbox!.click()
    })

    expect(api.getAdminAtsScoreDistribution).toHaveBeenCalledTimes(2)
    expect(api.getAdminAtsScoreDistribution).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: 30, include_internal: true }),
    )
  })
})
