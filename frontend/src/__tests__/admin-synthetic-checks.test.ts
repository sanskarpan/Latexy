import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminSyntheticChecks from '@/components/admin/AdminSyntheticChecks'
import type {
  AdminSyntheticCheck,
  AdminSyntheticChecksResponse,
  AdminSyntheticCheckHistoryItem,
} from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const runbook =
  'https://github.com/sanskarpan/Latexy/blob/main/docs/observability/runbooks.md#synthetic-production-checks'

function check(overrides: Partial<AdminSyntheticCheck>): AdminSyntheticCheck {
  return {
    check_key: 'backend.health',
    label: 'Backend health',
    required: true,
    status: 'passed',
    missing: false,
    stale: false,
    last_run_at: '2026-12-30T08:00:00Z',
    age_seconds: 30,
    latency_ms: 120,
    failure_code: null,
    failure_summary: null,
    run_key: 'smoke-run-1',
    runbook_url: runbook,
    ...overrides,
  }
}

const history: AdminSyntheticCheckHistoryItem[] = [
  {
    run_key: 'smoke-run-1',
    check_key: 'backend.readyz',
    required: true,
    status: 'failed',
    latency_ms: 250,
    observed_at: '2026-12-30T08:00:00Z',
    created_at: '2026-12-30T08:00:01Z',
    failure_code: 'http_error',
    failure_summary: 'HTTP 503 (expected 200)',
  },
]

function response(
  overrides: Partial<AdminSyntheticChecksResponse> = {},
): AdminSyntheticChecksResponse {
  return {
    generated_at: '2026-12-30T08:00:30Z',
    environment: 'production',
    stale_after_seconds: 86400,
    policy: {
      stale_after_seconds: 86400,
      minimum_expected_checks: 2,
      minimum_required_checks: 1,
      history_limit: 20,
      timezone: 'UTC',
    },
    catalog: {
      total: 2,
      required: 1,
      optional: 1,
      check_keys: ['backend.health', 'optional.deep-ats'],
    },
    summary: {
      expected: 2,
      required: 1,
      optional: 1,
      passed: 1,
      failed: 1,
      skipped: 0,
      missing: 0,
      stale: 1,
      required_passed: 1,
      required_failed: 0,
      required_skipped: 0,
      required_missing: 0,
      required_stale: 1,
      healthy: false,
      ok: false,
      status: 'failed',
      last_run_at: '2026-12-30T08:00:00Z',
    },
    checks: [
      check({ check_key: 'backend.health', label: 'Backend health' }),
      check({
        check_key: 'backend.readyz',
        label: 'Backend readiness',
        status: 'failed',
        stale: true,
        failure_code: 'http_error',
        failure_summary: 'HTTP 503 (expected 200)',
      }),
      check({
        check_key: 'optional.deep-ats',
        label: 'Synthetic deep ATS analysis to terminal state',
        required: false,
        status: 'skipped',
        latency_ms: null,
      }),
    ],
    recent_history: history,
    read_only: true,
    ...overrides,
  }
}

describe('admin synthetic checks surface', () => {
  const component = read('../components/admin/AdminSyntheticChecks.tsx')
  const adminPage = read('../app/admin/page.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('is wired as an admin-only tab and uses the read-only admin API', () => {
    expect(adminPage).toContain(
      "import AdminSyntheticChecks from '@/components/admin/AdminSyntheticChecks'",
    )
    expect(adminPage).toContain("{ id: 'synthetic', label: 'Synthetic Checks' }")
    expect(adminPage).toContain("{tab === 'synthetic' && <AdminSyntheticChecks />}")
    expect(adminPage).toContain('const tabs = canAdmin ? ADMIN_TABS : SUPPORT_TABS')
    expect(apiClient).toContain('AdminSyntheticChecksResponse')
    expect(apiClient).toContain("'/admin/synthetic-checks'")
    expect(component).toContain('getAdminSyntheticChecks')
  })

  it('renders required/optional groups, statuses, latency, failures, badges and history', () => {
    const html = renderToStaticMarkup(
      createElement(AdminSyntheticChecks, { dataOverride: response() }),
    )
    expect(html).toContain('Synthetic production checks')
    expect(html).toContain('Required checks')
    expect(html).toContain('Optional checks')
    expect(html).toContain('Backend health')
    expect(html).toContain('Backend readiness')
    expect(html).toContain('Synthetic deep ATS analysis to terminal state')
    expect(html).toContain('Failed')
    expect(html).toContain('Skipped')
    expect(html).toContain('Stale')
    expect(html).toContain('250ms')
    expect(html).toContain('http_error')
    expect(html).toContain('HTTP 503 (expected 200)')
    expect(html).toContain('Recent history')
    expect(html).toContain('smoke-run-1')
    expect(html).toContain('Open runbook')
    expect(html).toContain(runbook)
    expect(html).toContain('stale after 86,400s')
  })

  it('shows explicit never-run/missing state instead of omitting expected checks', () => {
    const neverRun = response({
      summary: {
        ...response().summary,
        passed: 0,
        failed: 0,
        skipped: 0,
        missing: 2,
        stale: 0,
        required_passed: 0,
        required_missing: 1,
        required_stale: 0,
        healthy: false,
        ok: false,
        status: 'missing',
        last_run_at: null,
      },
      checks: [
        check({
          status: 'never_run',
          missing: true,
          stale: false,
          last_run_at: null,
          age_seconds: null,
          latency_ms: null,
          run_key: null,
        }),
        check({
          check_key: 'optional.deep-ats',
          label: 'Synthetic deep ATS analysis to terminal state',
          required: false,
          status: 'never_run',
          missing: true,
          stale: false,
          last_run_at: null,
          age_seconds: null,
          latency_ms: null,
          run_key: null,
        }),
      ],
      recent_history: [],
    })
    const html = renderToStaticMarkup(
      createElement(AdminSyntheticChecks, { dataOverride: neverRun }),
    )
    expect(html).toContain('No synthetic check runs have been recorded yet')
    expect(html).toContain('never run / missing')
    expect(html).toContain('Never run')
    expect(html).toContain('Missing')
    expect(html).toContain('No recent check history is recorded yet')
  })

  it('shows an explicit unavailable error for 404 without hiding the panel', () => {
    const html = renderToStaticMarkup(
      createElement(AdminSyntheticChecks, {
        errorOverride: 'HTTP 404: Not Found',
      }),
    )
    expect(html).toContain('role="alert"')
    expect(html).toContain('Synthetic check status is unavailable.')
    expect(html).toContain('HTTP 404: Not Found')
    const fetchBlockStart = component.indexOf('const load = useCallback')
    const fetchBlockEnd = component.indexOf('useEffect(', fetchBlockStart)
    const fetchBlock = component.slice(fetchBlockStart, fetchBlockEnd)
    expect(fetchBlock).not.toMatch(/if\s*\([^)]*(?:404|status)/)
    expect(fetchBlock).not.toContain('return null')
  })

  it('never renders endpoint URLs, secrets, request bodies or credentials', () => {
    for (const forbidden of [
      'SYNTHETIC_CHECK_INGEST_SECRET',
      'INGEST_SECRET',
      'request_body',
      'response_body',
      'dangerouslySetInnerHTML',
      'fetch(',
      '/internal/synthetic-runs',
    ]) {
      expect(component).not.toContain(forbidden)
    }
    const html = renderToStaticMarkup(
      createElement(AdminSyntheticChecks, { dataOverride: response() }),
    )
    expect(html).not.toContain('/internal/synthetic-runs')
    expect(html).not.toContain('INGEST_SECRET')
  })
})
