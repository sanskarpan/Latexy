import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminTenantBenchmark from '@/components/admin/AdminTenantBenchmark'
import TenantBenchmarkOptInSection from '@/components/admin/TenantBenchmarkOptInSection'
import type {
  AdminTenantBenchmarkGroup,
  AdminTenantBenchmarkMetrics,
  AdminTenantBenchmarkResponse,
  AdminTenantOverviewResponse,
} from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

function metrics(tenantCount = 5, distinctUsers = 5): AdminTenantBenchmarkMetrics {
  return {
    tenant_count: tenantCount,
    distinct_user_count: distinctUsers,
    totals: {
      seats_used: 25,
      seat_limit: 50,
      seats_available: 25,
      accepted_members: 25,
      active_members: 12,
      cohort_count: 5,
      cohort_member_count: 19,
      cohorts_with_submissions: 4,
      submission_count: 9,
      resume_count: 9,
      submitted: 9,
      opened: 5,
      downloaded: 2,
      submitting_members: 6,
    },
    averages: {
      seats_used: 5,
      seat_limit: 10,
      seats_available: 5,
      seat_utilization: 0.5,
      accepted_members: 5,
      active_members: 2.4,
      cohort_count: 1,
      submission_count: 1.8,
      activation_rate: 0.24,
    },
    rates: { seat_utilization: 0.5, activation_rate: 0.24 },
    percentiles: {
      seat_utilization: { p50: 0.5, p90: 0.8 },
      submission_count: { p50: 2, p90: 3 },
      accepted_members: { p50: 5, p90: 8 },
    },
  }
}

function group(planId: string, tenantCount = 5, distinctUsers = 5): AdminTenantBenchmarkGroup {
  return { plan_id: planId, ...metrics(tenantCount, distinctUsers) }
}

function benchmark(overrides: Partial<AdminTenantBenchmarkResponse> = {}): AdminTenantBenchmarkResponse {
  return {
    generated_at: '2026-12-30T08:00:00Z',
    read_only: true,
    group_by: 'plan_id',
    minimum_cohort: { tenants: 5, distinct_users: 5 },
    suppressed: false,
    suppression: {
      suppressed: false,
      reason: null,
      minimum_tenants: 5,
      minimum_distinct_users: 5,
      suppressed_groups: 0,
      groups_suppressed: 0,
      complementary_suppressed_groups: 0,
      note: 'All published groups meet the five-tenant and five-user floor.',
    },
    summary: metrics(),
    groups: [group('agency')],
    ...overrides,
  }
}

function overview(overrides: Partial<AdminTenantOverviewResponse> = {}): AdminTenantOverviewResponse {
  return {
    generated_at: '2026-12-30T08:00:00Z',
    items: [
      {
        tenant_id: '11111111-1111-4111-8111-111111111111',
        slug: 'test-bench-visible',
        name: 'Visible Tenant',
        plan_id: 'agency',
        active: true,
        accepted_members: 8,
        active_members: 4,
        active_members_window_days: 30,
        cohort_count: 2,
        workspace_count: 2,
        cohort_member_count: 12,
        cohorts_with_submissions: 1,
        submission_count: 5,
        resume_count: 5,
        seats_used: 8,
        seat_limit: 10,
        seats_available: 2,
        seat_utilization: 0.8,
        activation: {
          submitted: 5,
          opened: 3,
          downloaded: 1,
          submitting_members: 4,
          activation_rate: 0.5,
        },
        domain_health: {
          status: 'healthy',
          verified: true,
          last_checked_at: '2026-12-29T10:00:00Z',
          verified_at: '2026-12-20T10:00:00Z',
          last_success_at: '2026-12-29T10:00:00Z',
        },
      },
    ],
    total: 1,
    limit: 25,
    offset: 0,
    has_more: false,
    ...overrides,
  }
}

describe('admin tenant benchmark surface', () => {
  const adminPage = read('../app/admin/page.tsx')
  const apiClient = read('../lib/api-client.ts')
  const component = read('../components/admin/AdminTenantBenchmark.tsx')

  it('is wired as an admin-only tab (never SUPPORT_TABS) using the admin-only endpoints', () => {
    expect(adminPage).toContain("import AdminTenantBenchmark from '@/components/admin/AdminTenantBenchmark'")
    expect(adminPage).toContain("{ id: 'tenants', label: 'Tenant Benchmark' }")
    expect(adminPage).toContain("{tab === 'tenants' && <AdminTenantBenchmark />}")
    expect(adminPage).toContain('const tabs = canAdmin ? ADMIN_TABS : SUPPORT_TABS')
    const supportTabs = adminPage.slice(adminPage.indexOf('const SUPPORT_TABS'), adminPage.indexOf('//', adminPage.indexOf('const SUPPORT_TABS')))
    expect(supportTabs).not.toContain("id: 'tenants'")
    expect(apiClient).toContain("`/admin/tenants/overview${suffix}`")
    expect(apiClient).toContain("'/admin/tenants/benchmark'")
    expect(apiClient).toContain('getAdminTenantsOverview')
    expect(apiClient).toContain('getAdminTenantsBenchmark')
    expect(apiClient).toContain('AdminTenantBenchmarkResponse')
    expect(apiClient).toContain('AdminTenantOverviewResponse')
    expect(component).toContain('getAdminTenantsOverview')
    expect(component).toContain('getAdminTenantsBenchmark')
  })

  it('renders the aggregate tenant overview table with pagination and safe fields', () => {
    const html = renderToStaticMarkup(
      createElement(AdminTenantBenchmark, {
        overviewOverride: overview(),
        benchmarkOverride: benchmark(),
      }),
    )
    expect(html).toContain('Tenant overview')
    expect(html).toContain('Visible Tenant')
    expect(html).toContain('test-bench-visible')
    expect(html).toContain('8 / 10')
    expect(html).toContain('2 available · 80.0%')
    expect(html).toContain('8 / 4')
    expect(html).toContain('Healthy')
    expect(html).toContain('Previous')
    expect(html).toContain('Next')
    expect(html).toContain('Showing 1–1 of 1')
    // Overview only selects the allowlisted fields; emails/domain strings do not appear.
    expect(html).not.toContain('owner_email')
    expect(html).not.toContain('custom_domain')
    expect(html).not.toContain('@example.com')
  })

  it('renders valid benchmark cards, percentiles and group table without tenant identifiers', () => {
    const html = renderToStaticMarkup(
      createElement(AdminTenantBenchmark, {
        overviewOverride: null,
        benchmarkOverride: benchmark({
          groups: [group('agency'), group('university', 6, 7)],
        }),
      }),
    )
    expect(html).toContain('Tenant benchmark')
    expect(html).toContain('Minimum cohort:')
    expect(html).toContain('5 tenants and 5 distinct accepted member users')
    expect(html).toContain('Opted-in tenants')
    expect(html).toContain('Distinct accepted users')
    expect(html).toContain('Avg seat utilization')
    expect(html).toContain('P50 50.0% · P90 80.0%')
    expect(html).toContain('Activation rate')
    expect(html).toContain('24.0%')
    expect(html).toContain('Aggregate groups')
    expect(html).toContain('agency')
    expect(html).toContain('university')
    expect(html).not.toContain('11111111-1111-4111-8111-111111111111')
    expect(html).not.toContain('test-bench-visible')
    expect(html).not.toContain('Visible Tenant')
    expect(html).not.toContain('owner@example.com')
  })

  it('suppresses the whole cohort and omits every metric/average/percentile/rate', () => {
    const suppressed = benchmark({
      suppressed: true,
      summary: null,
      groups: [],
      suppression: {
        suppressed: true,
        reason: 'tenants_below_minimum',
        minimum_tenants: 5,
        minimum_distinct_users: 5,
        suppressed_groups: 2,
        groups_suppressed: 2,
        complementary_suppressed_groups: 0,
        note: 'Aggregate benchmark metrics are withheld below five active opted-in tenants or five distinct accepted member users.',
      },
    })
    const html = renderToStaticMarkup(
      createElement(AdminTenantBenchmark, {
        overviewOverride: null,
        benchmarkOverride: suppressed,
      }),
    )
    expect(html).toContain('Aggregate benchmark suppressed')
    expect(html).toContain('Fewer than 5 active opted-in tenants')
    expect(html).toContain('Suppressed groups: 2')
    expect(html).toContain('5 tenants and 5 distinct accepted users')
    expect(html).not.toContain('Opted-in tenants')
    expect(html).not.toContain('Avg seat utilization')
    expect(html).not.toContain('P50')
    expect(html).not.toContain('Activation rate')
    expect(html).not.toContain('Aggregate groups')
  })

  it('shows group suppression/complementary notice and explicit empty-group state', () => {
    const html = renderToStaticMarkup(
      createElement(AdminTenantBenchmark, {
        overviewOverride: null,
        benchmarkOverride: benchmark({
          groups: [],
          suppression: {
            ...benchmark().suppression,
            reason: 'groups_below_minimum',
            suppressed_groups: 2,
            groups_suppressed: 2,
            complementary_suppressed_groups: 1,
            note: 'One hidden group triggers complementary suppression of another group.',
          },
        }),
      }),
    )
    expect(html).toContain('2 groups suppressed below the publication threshold')
    expect(html).toContain('including 1 complementary suppression')
    expect(html).toContain('No plan groups meet the 5-tenant and 5-distinct-user publication threshold.')
  })

  it('renders explicit unavailable and error states with retry actions', () => {
    const unavailable = renderToStaticMarkup(
      createElement(AdminTenantBenchmark, {
        overviewOverride: null,
        benchmarkOverride: null,
      }),
    )
    expect(unavailable).toContain('Aggregate benchmark unavailable.')
    expect(unavailable).toContain('Tenant overview unavailable.')

    const errored = renderToStaticMarkup(
      createElement(AdminTenantBenchmark, {
        overviewErrorOverride: 'overview failed 503',
        benchmarkErrorOverride: 'benchmark failed 503',
      }),
    )
    expect(errored).toContain('Aggregate benchmark unavailable')
    expect(errored).toContain('benchmark failed 503')
    expect(errored).toContain('Retry benchmark')
    expect(errored).toContain('Tenant overview unavailable')
    expect(errored).toContain('overview failed 503')
    expect(errored).toContain('Retry overview')
  })
})

describe('tenant benchmark opt-in section presentational states', () => {
  it('renders unknown, opted-out, opted-in, saving, capability and error states', () => {
    const base = {
      loading: false,
      error: null,
      saving: false,
      canOptIn: true,
      onToggle: () => undefined,
    }
    const unknown = renderToStaticMarkup(
      createElement(TenantBenchmarkOptInSection, {
        ...base,
        optIn: {
          tenant_id: 'tenant-1',
          opted_in: null,
          state: 'unknown',
          updated_at: null,
        },
      }),
    )
    expect(unknown).toContain('Benchmark participation')
    expect(unknown).toContain('Unknown — excluded by default')
    expect(unknown).toContain('role="switch"')
    expect(unknown).toContain('aria-checked="false"')
    expect(unknown).not.toContain('disabled=""')

    const optedIn = renderToStaticMarkup(
      createElement(TenantBenchmarkOptInSection, {
        ...base,
        optIn: {
          tenant_id: 'tenant-1',
          opted_in: true,
          state: 'opted_in',
          updated_at: '2026-12-30T08:00:00Z',
        },
      }),
    )
    expect(optedIn).toContain('aria-checked="true"')
    expect(optedIn).toContain('Opted in')

    const denied = renderToStaticMarkup(
      createElement(TenantBenchmarkOptInSection, {
        ...base,
        canOptIn: false,
        saving: true,
        error: 'Could not save benchmark participation',
        optIn: {
          tenant_id: 'tenant-1',
          opted_in: false,
          state: 'opted_out',
          updated_at: null,
        },
      }),
    )
    expect(denied).toContain('Could not save benchmark participation')
    expect(denied).toContain('Saving…')
    expect(denied).toContain('disabled=""')
    expect(denied).toContain('Opting in requires tenant administration access.')
  })
})
