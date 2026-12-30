// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mocks = vi.hoisted(() => ({
  getAdminRevenueGeoBreakdown: vi.fn(),
  downloadAdminRevenueGeoBreakdownCsv: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({
  apiClient: {
    getAdminRevenueGeoBreakdown: mocks.getAdminRevenueGeoBreakdown,
    downloadAdminRevenueGeoBreakdownCsv: mocks.downloadAdminRevenueGeoBreakdownCsv,
  },
}))

vi.mock('@/components/admin/AdminCohortControl', () => ({
  AdminCohortControl: () => null,
  AdminCohortToggle: () => null,
  useAdminCohortFilter: () => ({ includeInternal: false, setIncludeInternal: vi.fn() }),
}))

import AdminRevenueGeoBreakdown from '@/components/admin/AdminRevenueGeoBreakdown'
import { formatMoney } from '@/components/admin/admin-format'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.clearAllMocks()
  vi.unstubAllGlobals()
})

function payload(overrides: Record<string, unknown> = {}) {
  return {
    generated_at: '2026-12-30T00:00:00+00:00',
    period_start: '2026-12-01T00:00:00+00:00',
    period_end: '2026-12-31T00:00:00+00:00',
    filters: {
      days: 30,
      start: '2026-12-01T00:00:00+00:00',
      end: '2026-12-31T00:00:00+00:00',
      currency: null,
      country: null,
      payment_method: null,
      include_internal: false,
    },
    minimum_cohort: 5,
    suppressed: false,
    suppression: {
      minimum_cohort: 5,
      applied: false,
      suppressed_rows: 0,
      suppressed_currencies: [],
      rule: 'rule',
      residuals: [],
    },
    by_currency: [
      {
        currency: 'JPY',
        gross_minor: 1000,
        refunds_minor: 0,
        net_minor: 1000,
        payments_count: 6,
        refunds_count: 0,
        distinct_payers: 6,
        visible_gross_minor: 1000,
        visible_refunds_minor: 0,
        visible_net_minor: 1000,
        suppressed_rows: 0,
        suppressed_gross_minor: 0,
        suppressed_refunds_minor: 0,
        suppressed_net_minor: 0,
        suppressed_payments_count: 0,
        suppressed_refunds_count: 0,
        totals_suppressed: false,
        residual_suppressed: false,
        suppressed: false,
      },
    ],
    by_country: [
      {
        country: 'US',
        country_label: 'US',
        currency: 'JPY',
        gross_minor: 1000,
        refunds_minor: 0,
        net_minor: 1000,
        payments_count: 6,
        refunds_count: 0,
        distinct_payers: 6,
        suppressed: false,
      },
    ],
    by_payment_method: [
      {
        payment_method: 'card',
        payment_method_label: 'Card',
        currency: 'JPY',
        gross_minor: 1000,
        refunds_minor: 0,
        net_minor: 1000,
        payments_count: 6,
        refunds_count: 0,
        distinct_payers: 6,
        suppressed: false,
      },
    ],
    rows: [],
    reconciliation: {
      balanced: true,
      dimension_filtered: false,
      basis: 'basis',
      supported_currencies: ['JPY'],
      unsupported_currencies: [],
      suppressed_currencies: [],
      currencies: [
        {
          currency: 'JPY',
          summary_supported: true,
          matched: true,
          summary_gross_minor: 1000,
          summary_refunds_minor: 0,
          summary_net_minor: 1000,
          breakdown_gross_minor: 1000,
          breakdown_refunds_minor: 0,
          breakdown_net_minor: 1000,
          gross_difference_minor: 0,
          refunds_difference_minor: 0,
          net_difference_minor: 0,
          suppressed: false,
          note: null,
        },
      ],
    },
    caveats: ['Currencies are never converted.'],
    ...overrides,
  }
}

async function renderWith(data: unknown) {
  mocks.getAdminRevenueGeoBreakdown.mockResolvedValue(data)
  await act(async () => {
    root.render(createElement(AdminRevenueGeoBreakdown, { days: 30 }))
    await Promise.resolve()
    await Promise.resolve()
  })
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

describe('AdminRevenueGeoBreakdown behavior', () => {
  it('uses currency-specific minor units for zero-decimal currencies', async () => {
    await renderWith(payload())
    const text = container.textContent || ''
    expect(text).toContain(formatMoney(1000, 'JPY'))
    expect(text).not.toContain(formatMoney(10, 'JPY'))
    expect(text).toContain('Revenue by country, currency & payment method')
  })

  it('renders withheld filtered totals and suppressed rows without NaN values', async () => {
    await renderWith(
      payload({
        suppressed: true,
        filters: {
          days: 30,
          start: '2026-12-01T00:00:00+00:00',
          end: '2026-12-31T00:00:00+00:00',
          currency: 'JPY',
          country: 'FR',
          payment_method: 'card',
          include_internal: false,
        },
        suppression: {
          minimum_cohort: 5,
          applied: true,
          suppressed_rows: 1,
          suppressed_currencies: ['JPY'],
          rule: 'rule',
          residuals: [
            {
              currency: 'JPY',
              suppressed_rows: 1,
              suppressed_gross_minor: null,
              suppressed_refunds_minor: null,
              suppressed_net_minor: null,
              suppressed_payments_count: null,
              suppressed_refunds_count: null,
              residual_suppressed: true,
            },
          ],
        },
        by_currency: [
          {
            currency: 'JPY',
            gross_minor: null,
            refunds_minor: null,
            net_minor: null,
            payments_count: null,
            refunds_count: null,
            distinct_payers: null,
            visible_gross_minor: null,
            visible_refunds_minor: null,
            visible_net_minor: null,
            suppressed_rows: 1,
            suppressed_gross_minor: null,
            suppressed_refunds_minor: null,
            suppressed_net_minor: null,
            suppressed_payments_count: null,
            suppressed_refunds_count: null,
            totals_suppressed: true,
            residual_suppressed: true,
            suppressed: true,
          },
        ],
        by_country: [
          {
            country: 'FR',
            country_label: 'FR',
            currency: 'JPY',
            gross_minor: null,
            refunds_minor: null,
            net_minor: null,
            payments_count: null,
            refunds_count: null,
            distinct_payers: null,
            suppressed: true,
          },
        ],
        by_payment_method: [],
        rows: [
          {
            country: 'FR',
            country_label: 'FR',
            currency: 'JPY',
            payment_method: 'card',
            payment_method_label: 'Card',
            gross_minor: null,
            refunds_minor: null,
            net_minor: null,
            payments_count: null,
            refunds_count: null,
            distinct_payers: null,
            suppressed: true,
          },
        ],
        reconciliation: {
          balanced: true,
          dimension_filtered: true,
          basis: 'basis',
          supported_currencies: [],
          unsupported_currencies: [],
          suppressed_currencies: ['JPY'],
          currencies: [
            {
              currency: 'JPY',
              summary_supported: false,
              matched: null,
              summary_gross_minor: null,
              summary_refunds_minor: null,
              summary_net_minor: null,
              breakdown_gross_minor: null,
              breakdown_refunds_minor: null,
              breakdown_net_minor: null,
              gross_difference_minor: null,
              refunds_difference_minor: null,
              net_difference_minor: null,
              suppressed: true,
              note: 'withheld',
            },
          ],
        },
      })
    )
    const text = container.textContent || ''
    expect(text).toContain('currency totals and reconciliation values are withheld')
    expect(text).toContain('Suppressed')
    expect(text).toContain('Suppressed (<5 distinct payers)')
    expect(text).not.toContain('NaN')
    expect(text).toContain('totals withheld for filtered cohort')
  })

  it('exports CSV with the applied filters', async () => {
    mocks.downloadAdminRevenueGeoBreakdownCsv.mockResolvedValue(new Blob(['csv']))
    vi.stubGlobal('URL', {
      createObjectURL: vi.fn(() => 'blob:csv'),
      revokeObjectURL: vi.fn(),
    })
    await renderWith(payload())
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, 'click')
      .mockImplementation(() => {})
    const button = Array.from(container.querySelectorAll('button')).find((item) =>
      item.textContent?.includes('Export CSV')
    ) as HTMLButtonElement
    await act(async () => {
      button.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(clickSpy).toHaveBeenCalled()
    clickSpy.mockRestore()
    expect(mocks.downloadAdminRevenueGeoBreakdownCsv).toHaveBeenCalledWith(
      expect.objectContaining({ days: 30, include_internal: false })
    )
  })
})
