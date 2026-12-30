// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getAdminSeoPerformance: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminSeoPerformance, {
  SEARCH_CONSOLE_DWELL_TIME_NOTE,
  formatSeoCount,
  formatSeoCtr,
  formatSeoPosition,
  isSeoNotConfiguredError,
  normalizeSeoDays,
  safePageHref,
} from '@/components/admin/AdminSeoPerformance'
import type {
  AdminSeoPerformanceNotConfigured,
  AdminSeoPerformanceReport,
} from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const readyReport: AdminSeoPerformanceReport = {
  status: 'ready',
  configured: true,
  property: 'https://latexy.xyz/',
  period: {
    days: 30,
    start_date: '2026-11-30',
    end_date: '2026-12-29',
    timezone: 'America/Los_Angeles',
    data_state: 'final',
    search_type: 'web',
  },
  data_through: '2026-12-29',
  cached: false,
  generated_at: '2026-12-30T00:00:00+00:00',
  summary: {
    clicks: 1234,
    impressions: 56789,
    ctr: 0.0217,
    average_position: 4.26,
  },
  trend: [
    {
      date: '2026-12-28',
      clicks: 234,
      impressions: 6789,
      ctr: 0.0345,
      average_position: 4.6,
    },
    {
      date: '2026-12-29',
      clicks: 1000,
      impressions: 50000,
      ctr: 0.02,
      average_position: 4.2,
    },
  ],
  top_queries: [
    {
      query: 'latex resume builder',
      clicks: 1200,
      impressions: 40000,
      ctr: 0.03,
      average_position: 2.5,
    },
  ],
  top_pages: [
    {
      page: 'https://latexy.xyz/pricing',
      clicks: 900,
      impressions: 30000,
      ctr: 0.03,
      average_position: 3,
    },
  ],
  truncated: {
    top_queries: true,
    top_pages: false,
  },
  limits: {
    top_queries: 20,
    top_pages: 20,
    trend_days: 90,
  },
  limitations: [
    SEARCH_CONSOLE_DWELL_TIME_NOTE,
    'Search Console data is finalized web search data ending yesterday in Pacific Time.',
  ],
}

const notConfiguredReport: AdminSeoPerformanceNotConfigured = {
  status: 'not_configured',
  configured: false,
  reason: 'disabled',
  property: null,
  days: 30,
  message: 'Google Search Console analytics are not configured on this server.',
  limitations: [SEARCH_CONSOLE_DWELL_TIME_NOTE],
}

const SECRET_STRINGS = [
  'GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64',
  'private_key',
  'access_token',
  'refresh_token',
  'ya29.',
  'BEGIN PRIVATE KEY',
]

describe('admin Search Console SEO performance', () => {
  const growth = read('../components/admin/AdminGrowth.tsx')
  const component = read('../components/admin/AdminSeoPerformance.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('wires the API client method and mounts the component in the Growth tab with days', () => {
    expect(apiClient).toContain('getAdminSeoPerformance')
    expect(apiClient).toContain('/admin/analytics/search-console')
    expect(apiClient).toContain('AdminSeoPerformanceResponse')
    expect(apiClient).toContain('AdminSeoPerformanceReport')
    expect(apiClient).toContain('AdminSeoPerformanceNotConfigured')
    expect(growth).toContain(
      "import AdminSeoPerformance from '@/components/admin/AdminSeoPerformance'",
    )
    expect(growth).toContain('<AdminSeoPerformance days={days} />')
  })

  it('renders explicit not-configured, loading, error and ready states', () => {
    const notConfigured = renderToStaticMarkup(
      createElement(AdminSeoPerformance, {
        days: 30,
        initialState: { status: 'not_configured' },
      }),
    )
    expect(notConfigured).toContain('SEO &amp; content performance')
    expect(notConfigured).toContain('Search Console analytics are not configured')
    expect(notConfigured).toContain('No request was sent to Google Search Console')
    expect(notConfigured).toContain('Not configured')
    expect(notConfigured).toContain(SEARCH_CONSOLE_DWELL_TIME_NOTE)
    for (const forbidden of SECRET_STRINGS) {
      expect(notConfigured).not.toContain(forbidden)
    }

    const loading = renderToStaticMarkup(
      createElement(AdminSeoPerformance, {
        days: 30,
        initialState: { status: 'loading' },
      }),
    )
    expect(loading).toContain('role="status"')
    expect(loading).toContain('Loading Search Console performance')

    const error = renderToStaticMarkup(
      createElement(AdminSeoPerformance, {
        days: 30,
        initialState: {
          status: 'error',
          error: 'HTTP 502: Search Console is temporarily unavailable.',
        },
      }),
    )
    expect(error).toContain('role="alert"')
    expect(error).toContain('Search Console analytics unavailable')
    expect(error).toContain('HTTP 502: Search Console is temporarily unavailable.')
    expect(error).toContain('Retry')
    expect(error).not.toContain('Search Console analytics are not configured')

    const ready = renderToStaticMarkup(
      createElement(AdminSeoPerformance, {
        days: 30,
        initialState: { status: 'ready', data: readyReport },
      }),
    )
    expect(ready).toContain('Property: https://latexy.xyz/')
    expect(ready).toContain(
      'Finalized period: 2026-11-30 – 2026-12-29 (America/Los_Angeles, 30 days)',
    )
    expect(ready).toContain('Data through: 2026-12-29 · final')
    expect(ready).toContain('Top queries truncated')
    expect(ready).not.toContain('Top pages truncated')
    expect(ready).toContain('Clicks')
    expect(ready).toContain('Impressions')
    expect(ready).toContain('CTR')
    expect(ready).toContain('Avg position')
    expect(ready).toContain('Daily trend')
    expect(ready).toContain('Top queries')
    expect(ready).toContain('Top pages')
    expect(ready).toContain('data-seo-breakdown="queries"')
    expect(ready).toContain('data-seo-breakdown="pages"')
    expect(ready).toContain('aria-label="Sort by Query"')
    expect(ready).toContain('aria-label="Sort by Clicks"')
    expect(ready).toContain('aria-label="Sort by Impressions"')
    expect(ready).toContain('aria-label="Sort by CTR"')
    expect(ready).toContain('aria-label="Sort by Avg position"')
    expect(ready).toContain('aria-sort="descending"')
    expect(ready).toContain(SEARCH_CONSOLE_DWELL_TIME_NOTE)
    expect(ready).toContain('href="https://latexy.xyz/pricing"')
    expect(ready).toContain('rel="noopener noreferrer"')
    expect(ready).toContain('latex resume builder')
    for (const forbidden of SECRET_STRINGS) {
      expect(ready).not.toContain(forbidden)
    }
  })

  it('formats counts, CTR and average position safely', () => {
    expect(formatSeoCount(1234)).toBe('1,234')
    expect(formatSeoCount(56789)).toBe('56,789')
    expect(formatSeoCount(Number.NaN)).toBe('—')
    expect(formatSeoCtr(0.0217)).toBe('2.17%')
    expect(formatSeoCtr(Number.POSITIVE_INFINITY)).toBe('—')
    expect(formatSeoPosition(4.26)).toBe('4.3')
    expect(formatSeoPosition(null)).toBe('—')

    const html = renderToStaticMarkup(
      createElement(AdminSeoPerformance, {
        days: 30,
        initialState: { status: 'ready', data: readyReport },
      }),
    )
    expect(html).toContain('1,234')
    expect(html).toContain('56,789')
    expect(html).toContain('2.17%')
    expect(html).toContain('4.3')
    expect(html).toContain('30')
    expect(normalizeSeoDays(90)).toBe(90)
    expect(normalizeSeoDays(14)).toBe(30)
  })

  it('escapes query/page text and only links to safe same-site pages', () => {
    expect(safePageHref('https://latexy.xyz/pricing', 'https://latexy.xyz/')).toBe(
      'https://latexy.xyz/pricing',
    )
    expect(safePageHref('https://sub.latexy.xyz/a', 'sc-domain:latexy.xyz')).toBe(
      'https://sub.latexy.xyz/a',
    )
    expect(safePageHref('/pricing', 'sc-domain:latexy.xyz')).toBe('/pricing')
    expect(safePageHref('javascript:alert(1)', 'https://latexy.xyz/')).toBeNull()
    expect(safePageHref('data:text/html,<script>', 'https://latexy.xyz/')).toBeNull()
    expect(safePageHref('//evil.example/phish', 'https://latexy.xyz/')).toBeNull()
    expect(safePageHref('https://evil.example/phish', 'https://latexy.xyz/')).toBeNull()
    expect(safePageHref('https://user:pass@latexy.xyz/', 'https://latexy.xyz/')).toBeNull()
    expect(safePageHref('https://latexy.xyz.evil.example/', 'https://latexy.xyz/')).toBeNull()

    const hostile = {
      ...readyReport,
      top_queries: [
        {
          query: '<img src=x onerror="alert(1)">',
          clicks: 10,
          impressions: 100,
          ctr: 0.1,
          average_position: 1,
        },
      ],
      top_pages: [
        {
          page: 'javascript:alert(1)',
          clicks: 5,
          impressions: 50,
          ctr: 0.1,
          average_position: 2,
        },
        {
          page: 'https://evil.example/phish',
          clicks: 4,
          impressions: 40,
          ctr: 0.1,
          average_position: 3,
        },
      ],
    }
    const html = renderToStaticMarkup(
      createElement(AdminSeoPerformance, {
        days: 30,
        initialState: { status: 'ready', data: hostile },
      }),
    )
    expect(html).toContain('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;')
    expect(html).not.toContain('<img src=x')
    expect(html).not.toContain('href="javascript:')
    expect(html).not.toContain('href="https://evil.example')
    expect(html).toContain('javascript:alert(1)')
  })

  it('keeps the component and API surface free of secret handling patterns', () => {
    expect(component).not.toContain('dangerouslySetInnerHTML')
    expect(component).not.toContain('console.')
    expect(component).not.toContain('GOOGLE_SEARCH_CONSOLE')
    expect(component).not.toContain('private_key')
    expect(component).not.toContain('access_token')
    expect(component).not.toContain('Bearer ')
    expect(apiClient).not.toContain('GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64')
    expect(isSeoNotConfiguredError({ status: 'not_configured' })).toBe(true)
    expect(isSeoNotConfiguredError({ detail: { code: 'not_configured' } })).toBe(true)
    expect(isSeoNotConfiguredError(new Error('HTTP 503: not_configured'))).toBe(true)
    expect(isSeoNotConfiguredError(new Error('HTTP 502: upstream_unavailable'))).toBe(false)
  })
})

describe('admin Search Console SEO performance interactions', () => {
  let container: HTMLDivElement
  let root: Root

  beforeEach(() => {
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
    ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
  })

  afterEach(async () => {
    await act(async () => {
      root.unmount()
    })
    container.remove()
    vi.clearAllMocks()
  })

  it('loads on mount for the selected days and renders ready data without secrets', async () => {
    api.getAdminSeoPerformance.mockResolvedValue(readyReport)
    await act(async () => {
      root.render(createElement(AdminSeoPerformance, { days: 30 }))
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(api.getAdminSeoPerformance).toHaveBeenCalledWith(30)
    expect(api.getAdminSeoPerformance).toHaveBeenCalledTimes(1)
    expect(container.textContent).toContain('Property: https://latexy.xyz/')
    expect(container.textContent).toContain('Finalized period: 2026-11-30 – 2026-12-29')
    expect(container.textContent).toContain('Clicks')
    expect(container.textContent).toContain('1,234')
    expect(container.textContent).toContain(SEARCH_CONSOLE_DWELL_TIME_NOTE)
    for (const forbidden of SECRET_STRINGS) {
      expect(container.textContent).not.toContain(forbidden)
    }
  })

  it('renders the not-configured response returned over HTTP 200', async () => {
    api.getAdminSeoPerformance.mockResolvedValue(notConfiguredReport)
    await act(async () => {
      root.render(createElement(AdminSeoPerformance, { days: 90 }))
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(api.getAdminSeoPerformance).toHaveBeenCalledWith(90)
    expect(container.textContent).toContain('Search Console analytics are not configured')
    expect(container.textContent).not.toContain('Search Console analytics unavailable')
  })

  it('shows a retryable error state when the request fails', async () => {
    api.getAdminSeoPerformance.mockRejectedValue(new Error('HTTP 504: timeout'))
    await act(async () => {
      root.render(createElement(AdminSeoPerformance, { days: 7 }))
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(container.textContent).toContain('Search Console analytics unavailable')
    expect(container.textContent).toContain('HTTP 504: timeout')
    expect(container.textContent).toContain('Retry')
  })

  it('sorts top queries and pages by label and every metric', async () => {
    const sortableReport: AdminSeoPerformanceReport = {
      ...readyReport,
      top_queries: [
        {
          query: 'beta query',
          clicks: 30,
          impressions: 100,
          ctr: 0.1,
          average_position: 5,
        },
        {
          query: 'alpha query',
          clicks: 10,
          impressions: 300,
          ctr: 0.5,
          average_position: 1,
        },
      ],
      top_pages: [
        {
          page: 'https://latexy.xyz/beta',
          clicks: 2,
          impressions: 20,
          ctr: 0.1,
          average_position: 6,
        },
        {
          page: 'https://latexy.xyz/alpha',
          clicks: 9,
          impressions: 10,
          ctr: 0.9,
          average_position: 2,
        },
      ],
    }
    await act(async () => {
      root.render(
        createElement(AdminSeoPerformance, {
          days: 30,
          initialState: { status: 'ready', data: sortableReport },
        }),
      )
    })
    const queryTable = container.querySelector(
      'table[data-seo-breakdown="queries"]',
    ) as HTMLTableElement
    const labels = (table: HTMLTableElement) =>
      Array.from(table.querySelectorAll('tbody th')).map((node) => node.textContent?.trim())
    const sortButton = (table: HTMLTableElement, label: string) =>
      table.querySelector(`button[aria-label="Sort by ${label}"]`) as HTMLButtonElement
    const headerSort = (table: HTMLTableElement, label: string) =>
      sortButton(table, label).closest('th')?.getAttribute('aria-sort')

    expect(queryTable).not.toBeNull()
    expect(labels(queryTable)).toEqual(['beta query', 'alpha query'])
    expect(headerSort(queryTable, 'Clicks')).toBe('descending')

    await act(async () => {
      sortButton(queryTable, 'Clicks').click()
    })
    expect(labels(queryTable)).toEqual(['alpha query', 'beta query'])
    expect(headerSort(queryTable, 'Clicks')).toBe('ascending')

    await act(async () => {
      sortButton(queryTable, 'Impressions').click()
    })
    expect(labels(queryTable)).toEqual(['alpha query', 'beta query'])
    expect(headerSort(queryTable, 'Impressions')).toBe('descending')

    await act(async () => {
      sortButton(queryTable, 'CTR').click()
    })
    expect(labels(queryTable)).toEqual(['alpha query', 'beta query'])

    await act(async () => {
      sortButton(queryTable, 'Avg position').click()
    })
    expect(labels(queryTable)).toEqual(['alpha query', 'beta query'])
    expect(headerSort(queryTable, 'Avg position')).toBe('ascending')

    await act(async () => {
      sortButton(queryTable, 'Query').click()
    })
    expect(labels(queryTable)).toEqual(['alpha query', 'beta query'])
    expect(headerSort(queryTable, 'Query')).toBe('ascending')
    await act(async () => {
      sortButton(queryTable, 'Query').click()
    })
    expect(labels(queryTable)).toEqual(['beta query', 'alpha query'])
    expect(headerSort(queryTable, 'Query')).toBe('descending')

    const pageTable = container.querySelector(
      'table[data-seo-breakdown="pages"]',
    ) as HTMLTableElement
    expect(labels(pageTable)).toEqual([
      'https://latexy.xyz/alpha',
      'https://latexy.xyz/beta',
    ])
    await act(async () => {
      sortButton(pageTable, 'Clicks').click()
    })
    expect(labels(pageTable)).toEqual([
      'https://latexy.xyz/beta',
      'https://latexy.xyz/alpha',
    ])
  })
})
