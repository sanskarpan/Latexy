// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getAdminAtsCoverage: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminAtsCoverage from '@/components/admin/AdminAtsCoverage'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

function metrics(overrides: Record<string, unknown> = {}) {
  return {
    analyses: 5,
    distinct_users: 5,
    mean_score: 70,
    median_score: 70,
    score_distribution: [
      {
        bucket: '70-79',
        lower_bound: 70,
        upper_bound: 79.99,
        upper_inclusive: false,
        count: 5,
        pct: 100,
      },
    ],
    keyword_hits: 20,
    keyword_misses: 80,
    keyword_total: 100,
    keyword_hit_rate_pct: 20,
    keyword_sample_runs: 5,
    keyword_sample_users: 5,
    keyword_jd_runs: 5,
    suppressed: false,
    suppression_reasons: [],
    ...overrides,
  }
}

function industryRow(overrides: Record<string, unknown> = {}) {
  return {
    ...metrics(),
    industry: 'tech_saas',
    label: 'Technology / SaaS',
    supported: true,
    keyword_instrumented: true,
    coverage_status: 'measured',
    ...overrides,
  }
}

function profileRow(overrides: Record<string, unknown> = {}) {
  return {
    ...metrics(),
    profile: 'startup',
    label: 'Startup / Scale-up',
    supported: true,
    keyword_instrumented: true,
    coverage_status: 'measured',
    ...overrides,
  }
}

function coveragePayload(overrides: Record<string, unknown> = {}) {
  return {
    cohort: {
      include_test_accounts: false,
      excluded_test_accounts: 2,
      filter: 'internal/test accounts excluded (users.is_test_account = false)',
    },
    days: 30,
    start_date: '2026-12-01',
    end_date: '2026-12-30',
    timezone: 'UTC' as const,
    date_range: { start: '2026-12-01T00:00:00+00:00', end: '2026-12-31T00:00:00+00:00', days: 30, timezone: 'UTC' as const },
    filters: {
      days: 30,
      start_date: '2026-12-01',
      end_date: '2026-12-30',
      industry: null,
      profile: null,
      plan: null,
      timezone: 'UTC' as const,
    },
    minimum_users: 5,
    minimum_keyword_runs: 5,
    suppressed: false,
    suppression: {
      minimum_users: 5,
      minimum_keyword_runs: 5,
      rule: 'small cohorts withheld',
      filtered_suppressed: false,
      complementary_suppression: false,
      filter_complement_suppression: false,
      profile_complement_suppression: false,
      plan_complement_suppression: false,
      joint_complement_suppression: false,
      industry_complement_suppression: false,
      suppressed_industry_rows: 0,
      suppressed_profile_rows: 0,
    },
    catalog: [
      { key: 'tech_saas', label: 'Technology / SaaS', keyword_count: 20, total_weight: 25.2, supported: true, keyword_instrumented: true },
      { key: 'finance_banking', label: 'Finance / Banking', keyword_count: 19, total_weight: 24.6, supported: true, keyword_instrumented: true },
      { key: 'healthcare', label: 'Healthcare / Clinical', keyword_count: 18, total_weight: 22.9, supported: true, keyword_instrumented: true },
      { key: 'consulting', label: 'Consulting / Strategy', keyword_count: 18, total_weight: 21.9, supported: true, keyword_instrumented: true },
      { key: 'generic', label: 'General', keyword_count: 0, total_weight: 0, supported: true, keyword_instrumented: false },
    ],
    totals: metrics(),
    by_industry: [
      industryRow(),
      industryRow({
        ...metrics({
          analyses: 0,
          distinct_users: 0,
          mean_score: null,
          median_score: null,
          score_distribution: [],
          keyword_hits: null,
          keyword_misses: null,
          keyword_total: null,
          keyword_hit_rate_pct: null,
          keyword_sample_runs: 0,
          keyword_sample_users: 0,
          keyword_jd_runs: 0,
        }),
        industry: 'generic',
        label: 'General',
        keyword_instrumented: false,
        coverage_status: 'no_analyses',
      }),
    ],
    by_profile: [profileRow()],
    excluded: {
      invalid_scores: 0,
      auto_save_rows_excluded: true,
      unlinked_keyword_events: 0,
      suppressed: false,
    },
    reconciliation: {
      source: 'optimizations+usage_analytics',
      rows_scanned: 5,
      included: 5,
      excluded_invalid: 0,
      excluded_filtered: 0,
      unknown_industry: 0,
      unknown_industry_keyword_events: 0,
      keyword_events: 5,
      keyword_events_scanned: 5,
      keyword_events_unlinked: 0,
      keyword_events_invalid: 0,
      keyword_events_filtered: 0,
      keyword_events_truncated: false,
      reconciled: true,
      suppressed: false,
    },
    privacy: {
      aggregate_only: true,
      per_user_rows: false,
      content_fields_read: [],
      content_fields_excluded: [],
      stored_keyword_event_fields: [],
      accepted_residual_risks: [],
    },
    notes: ['Keyword coverage counts are computed from count-only events.'],
    generated_at: '2026-12-30T12:00:00+00:00',
    ...overrides,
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

describe('admin ATS keyword coverage surface wiring', () => {
  const page = read('../app/admin/page.tsx')
  const component = read('../components/admin/AdminAtsCoverage.tsx')
  const apiClient = read('../lib/api-client.ts')
  const editPage = read('../app/workspace/[resumeId]/edit/page.tsx')

  it('is mounted in the admin analytics tab next to score distribution', () => {
    expect(page).toContain(
      "import AdminAtsCoverage from '@/components/admin/AdminAtsCoverage'",
    )
    expect(page).toContain('<AdminAtsCoverage />')
    const analyticsTab = page.slice(
      page.indexOf("tab === 'analytics'"),
      page.indexOf("tab === 'operations'"),
    )
    expect(analyticsTab).toContain('<AdminAtsScoreDistribution />')
    expect(analyticsTab).toContain('<AdminAtsCoverage />')
    expect(component).toContain('ATS industry keyword coverage')
    expect(component).toContain('getAdminAtsCoverage')
    expect(apiClient).toContain('/admin/analytics/ats-coverage')
    expect(apiClient).toContain('AdminAtsCoverageResponse')
    expect(apiClient).toContain('minimum_keyword_runs')
    expect(apiClient).toContain('coverage_status')
  })

  it('documents count-only privacy and never renders raw content fields', () => {
    expect(component).toContain('no job descriptions, keyword names, resume content or')
    expect(component).toContain('identities are stored or')
    expect(component).toContain('Aggregate-only response')
    expect(component).toContain('minimum_users')
    expect(component).toContain('minimum_keyword_runs')
    for (const forbidden of [
      'job_description',
      'latex_content',
      'user_id',
      'resume_id',
      'matched_keywords',
      'missing_keywords',
    ]) {
      expect(component).not.toContain(forbidden)
    }
  })

  it('sends only bounded ATS industry keys from the editor payload', () => {
    expect(editPage).toContain('const ATS_INDUSTRY_KEYS = new Set')
    expect(editPage).not.toContain('ATS_PROFILE_KEYS')
    expect(editPage).toContain('function boundedAtsKey')
    expect(editPage).toContain('aiStream.atsDetails?.industry_key')
    expect(editPage).toContain('industry: atsIndustry')
    expect(editPage).not.toContain('atsProfile')
    expect(editPage).not.toContain('industry: jobDescription')
  })
})

describe('AdminAtsCoverage component', () => {
  it('loads coverage, renders catalog/status metrics and reloads on cohort toggle', async () => {
    api.getAdminAtsCoverage.mockResolvedValue(coveragePayload())

    await act(async () => {
      root.render(createElement(AdminAtsCoverage))
    })

    expect(api.getAdminAtsCoverage).toHaveBeenCalledTimes(1)
    expect(api.getAdminAtsCoverage).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: 30, include_internal: false }),
    )
    expect(container.textContent).toContain('ATS industry keyword coverage')
    expect(container.textContent).toContain('Keyword hit rate')
    expect(container.textContent).toContain('20.00%')
    expect(container.textContent).toContain('Technology / SaaS')
    expect(container.textContent).toContain('General')
    expect(container.textContent).toContain('Not keyword-instrumented')
    expect(container.textContent).toContain('Measured')
    expect(container.textContent).toContain('No analyses')
    expect(container.textContent).toContain('Aggregate-only response')
    expect(container.textContent).toContain('internal/test accounts excluded')

    const checkbox = container.querySelector(
      'input[type="checkbox"]',
    ) as HTMLInputElement | null
    expect(checkbox).not.toBeNull()
    await act(async () => {
      checkbox!.click()
    })

    expect(api.getAdminAtsCoverage).toHaveBeenCalledTimes(2)
    expect(api.getAdminAtsCoverage).toHaveBeenLastCalledWith(
      expect.objectContaining({ days: 30, include_internal: true }),
    )
  })

  it('shows thin, not-instrumented and suppressed-cohort states', async () => {
    const suppressedTotals = metrics({
      analyses: null,
      distinct_users: null,
      mean_score: null,
      median_score: null,
      score_distribution: [],
      keyword_hits: null,
      keyword_misses: null,
      keyword_total: null,
      keyword_hit_rate_pct: null,
      keyword_sample_runs: null,
      keyword_sample_users: null,
      keyword_jd_runs: null,
      suppressed: true,
      suppression_reasons: ['complementary_suppression'],
    })
    const suppressedMetrics = metrics({
      analyses: null,
      distinct_users: null,
      mean_score: null,
      median_score: null,
      score_distribution: [],
      keyword_hits: null,
      keyword_misses: null,
      keyword_total: null,
      keyword_hit_rate_pct: null,
      keyword_sample_runs: null,
      keyword_sample_users: null,
      keyword_jd_runs: null,
      suppressed: true,
    })
    api.getAdminAtsCoverage.mockResolvedValue(
      coveragePayload({
        suppressed: true,
        suppression: {
          minimum_users: 5,
          minimum_keyword_runs: 5,
          rule: 'small cohorts withheld',
          filtered_suppressed: false,
          complementary_suppression: true,
          filter_complement_suppression: false,
          profile_complement_suppression: false,
          plan_complement_suppression: false,
          joint_complement_suppression: false,
          industry_complement_suppression: false,
          suppressed_industry_rows: 1,
          suppressed_profile_rows: 1,
        },
        totals: suppressedTotals,
        excluded: {
          invalid_scores: null,
          auto_save_rows_excluded: true,
          unlinked_keyword_events: null,
          suppressed: true,
        },
        reconciliation: {
          source: 'optimizations+usage_analytics',
          rows_scanned: null,
          included: null,
          excluded_invalid: null,
          excluded_filtered: null,
          unknown_industry: null,
          unknown_industry_keyword_events: null,
          keyword_events: null,
          keyword_events_scanned: null,
          keyword_events_unlinked: null,
          keyword_events_invalid: null,
          keyword_events_filtered: null,
          keyword_events_truncated: false,
          reconciled: true,
          suppressed: true,
        },
        by_industry: [
          industryRow({
            industry: 'consulting',
            label: 'Consulting / Strategy',
            coverage_status: 'not_instrumented',
            keyword_hits: null,
            keyword_misses: null,
            keyword_total: null,
            keyword_hit_rate_pct: null,
            keyword_sample_runs: 0,
            keyword_sample_users: 0,
            keyword_jd_runs: 0,
          }),
          industryRow({
            ...suppressedMetrics,
            industry: 'healthcare',
            label: 'Healthcare / Clinical',
            coverage_status: 'insufficient_sample',
            suppression_reasons: ['analyses_cohort_below_minimum'],
          }),
        ],
        by_profile: [
          profileRow({
            ...suppressedMetrics,
            suppression_reasons: ['complementary_suppression'],
          }),
        ],
      }),
    )

    await act(async () => {
      root.render(createElement(AdminAtsCoverage))
    })

    expect(container.textContent).toContain('Not instrumented')
    expect(container.textContent).toContain('Insufficient sample')
    expect(container.textContent).toContain('Metrics hidden for small cohort')
    expect(container.textContent).toContain('Suppressed to prevent differencing')
    expect(container.textContent).toContain('report totals are withheld')
    expect(container.textContent).toContain('Score distribution is withheld')
    expect(container.textContent).toContain(
      'Reconciliation counts are withheld while report metrics are suppressed',
    )
    expect(container.textContent).not.toContain('NaN')
    expect(container.textContent).not.toContain('0 optimization rows scanned')
  })

  it('renders the filtered small-cohort suppression banner and error fallback', async () => {
    const suppressedTotals = metrics({
      analyses: null,
      distinct_users: null,
      mean_score: null,
      median_score: null,
      score_distribution: [],
      keyword_hits: null,
      keyword_misses: null,
      keyword_total: null,
      keyword_hit_rate_pct: null,
      keyword_sample_runs: null,
      keyword_sample_users: null,
      keyword_jd_runs: null,
      suppressed: true,
      suppression_reasons: ['filtered_cohort_below_minimum'],
    })
    api.getAdminAtsCoverage.mockResolvedValueOnce(
      coveragePayload({
        suppressed: true,
        suppression: {
          minimum_users: 5,
          minimum_keyword_runs: 5,
          rule: 'small cohorts withheld',
          filtered_suppressed: true,
          complementary_suppression: false,
          filter_complement_suppression: false,
          profile_complement_suppression: false,
          plan_complement_suppression: false,
          joint_complement_suppression: false,
          industry_complement_suppression: false,
          suppressed_industry_rows: 1,
          suppressed_profile_rows: 0,
        },
        totals: suppressedTotals,
        excluded: {
          invalid_scores: null,
          auto_save_rows_excluded: true,
          unlinked_keyword_events: null,
          suppressed: true,
        },
        reconciliation: {
          source: 'optimizations+usage_analytics',
          rows_scanned: null,
          included: null,
          excluded_invalid: null,
          excluded_filtered: null,
          unknown_industry: null,
          unknown_industry_keyword_events: null,
          keyword_events: null,
          keyword_events_scanned: null,
          keyword_events_unlinked: null,
          keyword_events_invalid: null,
          keyword_events_filtered: null,
          keyword_events_truncated: false,
          reconciled: true,
          suppressed: true,
        },
        by_industry: [
          industryRow({
            ...metrics({
              analyses: null,
              distinct_users: null,
              mean_score: null,
              median_score: null,
              score_distribution: [],
              keyword_hits: null,
              keyword_misses: null,
              keyword_total: null,
              keyword_hit_rate_pct: null,
              keyword_sample_runs: null,
              keyword_sample_users: null,
              keyword_jd_runs: null,
              suppressed: true,
            }),
            industry: 'healthcare',
            label: 'Healthcare / Clinical',
            coverage_status: 'insufficient_sample',
            suppression_reasons: ['analyses_cohort_below_minimum'],
          }),
        ],
        by_profile: [],
      }),
    )
    api.getAdminAtsCoverage.mockRejectedValueOnce(new Error('coverage failed'))

    await act(async () => {
      root.render(createElement(AdminAtsCoverage))
    })
    expect(container.textContent).toContain('Metrics and totals are withheld')

    const refresh = Array.from(container.querySelectorAll('button')).find(button =>
      button.textContent?.includes('Refresh'),
    )
    expect(refresh).toBeDefined()
    await act(async () => {
      refresh!.click()
    })
    expect(container.textContent).toContain('Showing the last successful data.')
    expect(container.textContent).toContain('coverage failed')
  })
})
