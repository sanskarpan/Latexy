// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  queryAdminHogQL: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminHogQLQuery, {
  HOGQL_TEMPLATE_OPTIONS,
  HogQLNotConfiguredNotice,
  HogQLResultsTable,
  hogQLCellLabel,
  isHogQLNotConfiguredError,
  normalizeHogQLDays,
} from '@/components/admin/AdminHogQLQuery'
import type { AdminHogQLQueryResponse } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const readyResult: AdminHogQLQueryResponse = {
  status: 'ok',
  template: 'event_trends',
  label: 'Event trends',
  description: 'Daily aggregate counts for one allowlisted product event.',
  category: 'trends',
  params: { days: 30, event: 'compilation_tracked' },
  params_hash: 'a'.repeat(64),
  columns: ['day', 'events', 'users'],
  rows: [
    { day: '2026-12-02', events: 42, users: 18 },
    { day: '2026-12-01', events: null, users: null },
  ],
  row_count: 2,
  suppressed_count: 1,
  suppressed_rows: 1,
  suppressed_cells: 0,
  suppression: {
    min_cohort_size: 5,
    suppressed_rows: 1,
    suppressed_cells: 0,
    primary_suppressed_cells: 0,
    complementary_suppressed_cells: 0,
    rule: 'Counts 1-4 are suppressed.',
  },
  truncated: false,
  limit: 90,
  min_cohort_size: 5,
  read_only: true,
  aggregate_only: true,
  generated_at: '2026-12-30T00:00:00+00:00',
}

const retentionResult: AdminHogQLQueryResponse = {
  ...readyResult,
  template: 'weekly_retention',
  label: 'Weekly retention',
  category: 'retention',
  params: { weeks: 8, event: 'compilation_tracked' },
  columns: ['cohort_week', 'cohort_users', 'retained_week_1', 'retained_week_4'],
  rows: [
    {
      cohort_week: '2026-12-28',
      cohort_users: 12,
      retained_week_1: null,
      retained_week_1_status: 'not_yet_eligible',
      retained_week_4: null,
      retained_week_4_status: 'not_yet_eligible',
    },
    {
      cohort_week: '2026-12-21',
      cohort_users: 100,
      retained_week_1: null,
      retained_week_1_status: 'suppressed_complementary',
      retained_week_4: 3,
      retained_week_4_status: 'suppressed',
    },
    {
      cohort_week: '2026-12-14',
      cohort_users: 10,
      retained_week_1: null,
      retained_week_1_status: 'unavailable',
      retained_week_4: 6,
      retained_week_4_status: 'ok',
    },
  ],
  row_count: 3,
  suppressed_count: 2,
  suppressed_rows: 0,
  suppressed_cells: 2,
  suppression: {
    min_cohort_size: 5,
    suppressed_rows: 0,
    suppressed_cells: 2,
    primary_suppressed_cells: 1,
    complementary_suppressed_cells: 1,
    rule: 'Counts 1-4 are suppressed. Retention cells whose remainder against cohort_users is 1-4 are complementary-suppressed.',
  },
}

const SECRET_ENV_NAME = ['POSTHOG', 'PERSONAL', 'API', 'KEY'].join('_')

describe('admin HogQL template panel', () => {
  const page = read('../app/admin/page.tsx')
  const component = read('../components/admin/AdminHogQLQuery.tsx')
  const apiClient = read('../lib/api-client.ts')
  const docs = read('../../../docs/POSTHOG.md')
  const service = read('../../../backend/app/services/admin_hogql_service.py')
  const route = read('../../../backend/app/api/admin_hogql_routes.py')
  const compose = read('../../../docker-compose.prod.yml')

  it('defines the API client method and strict request/response types', () => {
    expect(apiClient).toContain('queryAdminHogQL')
    expect(apiClient).toContain('/admin/analytics/hogql')
    expect(apiClient).toContain('AdminHogQLQueryRequest')
    expect(apiClient).toContain('AdminHogQLQueryResponse')
    const requestType = apiClient.slice(
      apiClient.indexOf('export interface AdminHogQLQueryRequest'),
      apiClient.indexOf('export interface AdminHogQLQueryResponse'),
    )
    expect(requestType).toContain('template:')
    expect(requestType).toContain('params?:')
    expect(requestType).not.toMatch(/\b(sql|query)\s*[:?]/)
    expect(apiClient).toContain("method: 'POST'")
  })

  it('mounts the dedicated component in the admin Analytics tab without a wrapper re-export', () => {
    expect(page).toContain("import AdminHogQLQuery from '@/components/admin/AdminHogQLQuery'")
    expect(page).toContain('<AdminHogQLQuery days={analyticsDays} />')
    const analyticsTab = page.slice(
      page.indexOf("{tab === 'analytics' && ("),
      page.indexOf("{tab === 'operations' && <AdminIncidentTimeline />}"),
    )
    expect(analyticsTab).toContain('<AdminHogQLQuery days={analyticsDays} />')
    expect(component).not.toContain('AdminPostHogQueryPanel')
    expect(service).not.toContain('min_first_timestamp')
  })

  it('renders an explicit not_configured state without exposing a key', () => {
    const html = renderToStaticMarkup(
      createElement(AdminHogQLQuery, {
        days: 30,
        initialState: { status: 'not_configured' },
      }),
    )
    expect(html).toContain('PostHog HogQL templates')
    expect(html).toContain('PostHog HogQL queries are not configured')
    expect(html).toContain('Not configured')
    expect(html).toContain('No query was sent')
    expect(html).toContain('backend personal API key secret')
    expect(html).toContain('HTTPS PostHog API host')
    expect(html).not.toContain(SECRET_ENV_NAME)
    expect(html).not.toContain('phx_')
    expect(html).not.toContain('NEXT_PUBLIC_POSTHOG_PERSONAL')

    const notice = renderToStaticMarkup(createElement(HogQLNotConfiguredNotice))
    expect(notice).toContain('not configured')
    expect(
      isHogQLNotConfiguredError(
        Object.assign(new Error('HTTP 503: PostHog admin queries are not configured on this server.'), {
          code: 'not_configured',
          status: 'not_configured',
        }),
      ),
    ).toBe(true)
    expect(isHogQLNotConfiguredError({ status: 'not_configured' })).toBe(true)
    expect(
      isHogQLNotConfiguredError({ detail: { code: 'not_configured' } }),
    ).toBe(true)
    expect(isHogQLNotConfiguredError(new Error('not_configured'))).toBe(true)
    expect(isHogQLNotConfiguredError(new Error('HTTP 503: Service temporarily unavailable'))).toBe(false)
    expect(
      isHogQLNotConfiguredError(
        Object.assign(new Error('HTTP 503: Upstream temporarily unavailable'), {
          code: 'upstream_error',
          statusCode: 503,
        }),
      ),
    ).toBe(false)
    expect(isHogQLNotConfiguredError(new Error('HTTP 502: PostHog query failed.'))).toBe(false)
    expect(normalizeHogQLDays(30)).toBe(30)
    expect(normalizeHogQLDays(14)).toBe(30)

    const temporary503 = renderToStaticMarkup(
      createElement(AdminHogQLQuery, {
        days: 30,
        initialState: {
          status: 'error',
          error: 'HTTP 503: Service temporarily unavailable',
        },
      }),
    )
    expect(temporary503).toContain('Query unavailable')
    expect(temporary503).toContain('HTTP 503: Service temporarily unavailable')
    expect(temporary503).not.toContain('PostHog HogQL queries are not configured')
    expect(temporary503).toContain('Run template')
  })

  it('distinguishes suppressed, not-yet-eligible, and unavailable/missing cells', () => {
    expect(hogQLCellLabel('users', null)).toBe('Unavailable')
    expect(hogQLCellLabel('day', null)).toBe('—')
    expect(hogQLCellLabel('users', null, 'suppressed')).toBe('Suppressed (<5)')
    expect(hogQLCellLabel('retained_week_1', null, 'suppressed_complementary')).toBe(
      'Suppressed (complementary)',
    )
    expect(hogQLCellLabel('retained_week_4', null, 'not_yet_eligible')).toBe('Not yet eligible')
    expect(hogQLCellLabel('users', null, 'unavailable')).toBe('Unavailable')
    expect(hogQLCellLabel('users', 7)).toBe('7')

    const missing = renderToStaticMarkup(createElement(HogQLResultsTable, { result: readyResult }))
    expect(missing).toContain('Unavailable')
    expect(missing).not.toContain('Suppressed (&lt;5)')

    const retentionTable = renderToStaticMarkup(
      createElement(HogQLResultsTable, { result: retentionResult }),
    )
    expect(retentionTable).toContain('Not yet eligible')
    expect(retentionTable).toContain('Suppressed (complementary)')
    expect(retentionTable).toContain('Suppressed (&lt;5)')
    expect(retentionTable).toContain('Unavailable')

    const html = renderToStaticMarkup(
      createElement(AdminHogQLQuery, {
        days: 30,
        initialState: { status: 'ready', result: retentionResult },
      }),
    )
    expect(html).toContain('Run template')
    expect(html).toContain('weekly_retention')
    expect(html).toContain('3 aggregate rows')
    expect(html).toContain('2 suppressed')
    expect(html).toContain('1 complementary suppressed')
    expect(html).toContain('not an ordered funnel')
    expect(html).toContain('first seen in the selected window')
    expect(html).toContain('Not yet eligible')
    expect(html).toContain('Aggregate-only output')
    expect(html).toContain('no arbitrary SQL editor')
    expect(component).not.toContain('<textarea')
    expect(component).not.toContain('dangerouslySetInnerHTML')
    expect(component).not.toContain('console.')
    expect(component).not.toContain('distinct_id')
    expect(component).not.toContain('user_id')
    expect(component).not.toContain('phx_')
    expect(component).not.toContain(SECRET_ENV_NAME)
    expect(component).not.toContain('NEXT_PUBLIC_POSTHOG_PERSONAL')
    expect(HOGQL_TEMPLATE_OPTIONS.map((item) => item.id)).toEqual([
      'activation_funnel',
      'event_trends',
      'weekly_retention',
      'replay_health',
      'replay_errors',
    ])
    const suppressionOption = HOGQL_TEMPLATE_OPTIONS.find((item) => item.id === 'weekly_retention')
    expect(suppressionOption?.description).toContain('week-4')
    expect(HOGQL_TEMPLATE_OPTIONS.find((item) => item.id === 'activation_funnel')?.description).toContain(
      'not an ordered funnel',
    )
  })

  it('keeps the backend allowlist, admin auth, audit, compose env, and docs contract documented', () => {
    expect(service).toContain('TEMPLATES')
    expect(service).toContain('assert_safe_hogql')
    expect(service).toContain('MIN_COHORT_SIZE = 5')
    expect(service).toContain('MIN_WEEKS = 8')
    expect(service).toContain('POSTHOG_PERSONAL_API_KEY')
    expect(service).toContain('session_replay_events')
    expect(service).toContain('start_time')
    expect(service).toContain('not an ordered funnel')
    expect(service).toContain('not_yet_eligible')
    expect(service).toContain('suppressed_complementary')
    expect(route).toContain('require_hogql_admin')
    expect(route).toContain('record_admin_audit')
    expect(route).toContain('"params_hash"')
    expect(route).toContain('HogQLQueryRequest.model_validate')
    expect(route).toContain('admin_hogql_denial_limiter')
    expect(docs).toContain('POSTHOG_PERSONAL_API_KEY')
    expect(docs).toContain('/admin/analytics/hogql')
    expect(docs).toContain('no arbitrary SQL editor')
    expect(docs).toContain('admin_audit_log')
    expect(docs).toContain('fewer than')
    expect(docs).toContain('activation_funnel')
    expect(docs).toContain('replay_health')
    expect(docs).toContain('start_time')
    expect(docs).toContain('not an ordered funnel')
    expect(docs).toContain('first seen in the selected window')
    expect(docs).toContain('HTTPS')
    expect(docs).toContain('complementary')
    for (const envVar of [
      'POSTHOG_API_KEY',
      'POSTHOG_HOST',
      'POSTHOG_ENABLED',
      'POSTHOG_PERSONAL_API_KEY',
      'POSTHOG_PROJECT_ID',
      'POSTHOG_API_HOST',
      'POSTHOG_QUERY_TIMEOUT_SECONDS',
      'POSTHOG_QUERY_MAX_RESPONSE_BYTES',
      'ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE',
    ]) {
      expect(compose).toContain(envVar)
    }
  })
})

describe('admin HogQL template panel interactions', () => {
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

  it('runs a query only on the explicit Run template click, not on mount or dropdown changes', async () => {
    api.queryAdminHogQL.mockResolvedValue(readyResult)
    await act(async () => {
      root.render(createElement(AdminHogQLQuery, { days: 30 }))
    })
    expect(api.queryAdminHogQL).not.toHaveBeenCalled()

    const templateSelect = container.querySelector(
      'select[aria-label="HogQL template"]',
    ) as HTMLSelectElement
    expect(templateSelect).not.toBeNull()
    await act(async () => {
      templateSelect.value = 'event_trends'
      templateSelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(api.queryAdminHogQL).not.toHaveBeenCalled()

    const daysSelect = container.querySelector(
      'select[aria-label="Query window in days"]',
    ) as HTMLSelectElement
    expect(daysSelect).not.toBeNull()
    await act(async () => {
      daysSelect.value = '90'
      daysSelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(api.queryAdminHogQL).not.toHaveBeenCalled()

    const runButton = Array.from(container.querySelectorAll('button')).find((button) =>
      button.textContent?.includes('Run template'),
    ) as HTMLButtonElement | undefined
    expect(runButton).toBeDefined()
    await act(async () => {
      runButton!.click()
      await Promise.resolve()
    })
    expect(api.queryAdminHogQL).toHaveBeenCalledTimes(1)
    expect(api.queryAdminHogQL).toHaveBeenCalledWith({
      template: 'event_trends',
      params: { days: 90, event: 'compilation_tracked' },
    })
  })

  it('does not auto-run in the selected retained panel either', async () => {
    await act(async () => {
      root.render(createElement(AdminHogQLQuery, { days: 90 }))
    })
    expect(api.queryAdminHogQL).not.toHaveBeenCalled()
    expect(container.textContent).toContain('Run template')
  })
})
