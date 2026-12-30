'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminTenantBenchmarkGroup,
  type AdminTenantBenchmarkMetrics,
  type AdminTenantBenchmarkResponse,
  type AdminTenantOverviewResponse,
  type TenantDomainHealthStatus,
} from '@/lib/api-client'
import { formatDateTime, formatNumber } from './admin-format'

export interface AdminTenantBenchmarkProps {
  /** Testable override; production loads GET /admin/tenants/overview. */
  overviewOverride?: AdminTenantOverviewResponse | null
  /** Testable override; production loads GET /admin/tenants/benchmark. */
  benchmarkOverride?: AdminTenantBenchmarkResponse | null
  /** Testable override for explicit unavailable/error states. */
  errorOverride?: string | null
  overviewErrorOverride?: string | null
  benchmarkErrorOverride?: string | null
}

const PAGE_SIZE = 25

const DOMAIN_HEALTH_COPY: Record<TenantDomainHealthStatus, string> = {
  not_configured: 'No domain',
  unverified: 'Unverified',
  healthy: 'Healthy',
  stale: 'Stale verification',
  unhealthy: 'Needs attention',
}

function percent(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${(Number(value) * 100).toFixed(1)}%`
}

function decimal(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return Number(value).toFixed(2)
}

function MetricCard({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
      <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">{label}</p>
      <p className="mt-1 text-xl font-semibold text-fg">{value}</p>
      {hint && <p className="mt-0.5 text-[10px] text-fg-3">{hint}</p>}
    </div>
  )
}

function suppressionReason(reason: string | null): string {
  if (!reason) return 'Cohort below publication threshold'
  if (reason === 'tenants_and_users_below_minimum') return 'Fewer than 5 tenants and fewer than 5 distinct users'
  if (reason === 'tenants_below_minimum') return 'Fewer than 5 active opted-in tenants'
  if (reason === 'users_below_minimum') return 'Fewer than 5 distinct accepted member users'
  if (reason === 'groups_below_minimum') return 'One or more plan groups are below the minimum cohort'
  return reason.replace(/_/g, ' ')
}

function BenchmarkMetricsCards({ metrics }: { metrics: AdminTenantBenchmarkMetrics }) {
  return (
    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
      <MetricCard
        label="Opted-in tenants"
        value={formatNumber(metrics.tenant_count)}
        hint={`Minimum ${formatNumber(5)} tenants`}
      />
      <MetricCard
        label="Distinct accepted users"
        value={formatNumber(metrics.distinct_user_count)}
        hint={`Minimum ${formatNumber(5)} users`}
      />
      <MetricCard
        label="Avg seat utilization"
        value={percent(metrics.averages.seat_utilization)}
        hint={`P50 ${percent(metrics.percentiles.seat_utilization.p50)} · P90 ${percent(metrics.percentiles.seat_utilization.p90)}`}
      />
      <MetricCard
        label="Avg submissions"
        value={decimal(metrics.averages.submission_count)}
        hint={`P50 ${decimal(metrics.percentiles.submission_count.p50)} · P90 ${decimal(metrics.percentiles.submission_count.p90)}`}
      />
      <MetricCard
        label="Activation rate"
        value={percent(metrics.rates.activation_rate)}
        hint={`${formatNumber(metrics.totals.submitting_members)} submitting members`}
      />
    </div>
  )
}

function GroupTable({ groups }: { groups: AdminTenantBenchmarkGroup[] }) {
  if (groups.length === 0) {
    return (
      <p className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-4 py-4 text-xs text-fg-3">
        No plan groups meet the 5-tenant and 5-distinct-user publication threshold.
      </p>
    )
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[820px] border-collapse text-sm">
        <caption className="sr-only">Aggregate benchmark metrics by plan group</caption>
        <thead>
          <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
            <th scope="col" className="px-3 py-2 text-left font-semibold">Plan group</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Tenants</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Distinct users</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Avg seats used</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Seat utilization</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Avg accepted</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Avg active</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Avg cohorts</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Avg submissions</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Activation</th>
          </tr>
        </thead>
        <tbody>
          {groups.map(group => (
            <tr key={group.plan_id} className="border-t border-line text-xs text-fg-2">
              <th scope="row" className="px-3 py-2 text-left font-medium text-fg">{group.plan_id}</th>
              <td className="px-3 py-2 text-right tabular-nums">{formatNumber(group.tenant_count)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{formatNumber(group.distinct_user_count)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{decimal(group.averages.seats_used)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{percent(group.rates.seat_utilization)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{decimal(group.averages.accepted_members)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{decimal(group.averages.active_members)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{decimal(group.averages.cohort_count)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{decimal(group.averages.submission_count)}</td>
              <td className="px-3 py-2 text-right tabular-nums">{percent(group.rates.activation_rate)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export default function AdminTenantBenchmark({
  overviewOverride,
  benchmarkOverride,
  errorOverride = null,
  overviewErrorOverride = null,
  benchmarkErrorOverride = null,
}: AdminTenantBenchmarkProps) {
  const overviewIsStatic = overviewOverride !== undefined
  const benchmarkIsStatic = benchmarkOverride !== undefined
  const sharedError = errorOverride ?? null
  const [overview, setOverview] = useState<AdminTenantOverviewResponse | null>(overviewOverride ?? null)
  const [overviewLoading, setOverviewLoading] = useState(
    !overviewIsStatic && !sharedError && !overviewErrorOverride,
  )
  const [overviewError, setOverviewError] = useState<string | null>(overviewErrorOverride ?? sharedError)
  const [benchmark, setBenchmark] = useState<AdminTenantBenchmarkResponse | null>(benchmarkOverride ?? null)
  const [benchmarkLoading, setBenchmarkLoading] = useState(
    !benchmarkIsStatic && !sharedError && !benchmarkErrorOverride,
  )
  const [benchmarkError, setBenchmarkError] = useState<string | null>(benchmarkErrorOverride ?? sharedError)
  const overviewRequest = useRef(0)
  const benchmarkRequest = useRef(0)

  const loadOverview = useCallback(async (nextOffset: number) => {
    const requestId = ++overviewRequest.current
    setOverviewLoading(true)
    setOverviewError(null)
    try {
      const data = await apiClient.getAdminTenantsOverview({ limit: PAGE_SIZE, offset: nextOffset })
      if (overviewRequest.current !== requestId) return
      setOverview(data)
    } catch (error) {
      if (overviewRequest.current !== requestId) return
      setOverviewError(error instanceof Error ? error.message : 'Failed to load tenant overview')
    } finally {
      if (overviewRequest.current === requestId) setOverviewLoading(false)
    }
  }, [])

  const loadBenchmark = useCallback(async () => {
    const requestId = ++benchmarkRequest.current
    setBenchmarkLoading(true)
    setBenchmarkError(null)
    try {
      const data = await apiClient.getAdminTenantsBenchmark()
      if (benchmarkRequest.current !== requestId) return
      setBenchmark(data)
    } catch (error) {
      if (benchmarkRequest.current !== requestId) return
      setBenchmarkError(error instanceof Error ? error.message : 'Failed to load aggregate benchmark')
    } finally {
      if (benchmarkRequest.current === requestId) setBenchmarkLoading(false)
    }
  }, [])

  useEffect(() => {
    if (!overviewIsStatic && !sharedError && !overviewErrorOverride) void loadOverview(0)
    return () => {
      overviewRequest.current += 1
    }
  }, [overviewIsStatic, sharedError, overviewErrorOverride, loadOverview])

  useEffect(() => {
    if (!benchmarkIsStatic && !sharedError && !benchmarkErrorOverride) void loadBenchmark()
    return () => {
      benchmarkRequest.current += 1
    }
  }, [benchmarkIsStatic, sharedError, benchmarkErrorOverride, loadBenchmark])

  const minimumTenants = benchmark?.minimum_cohort?.tenants ?? benchmark?.suppression.minimum_tenants ?? 5
  const minimumUsers = benchmark?.minimum_cohort?.distinct_users ?? benchmark?.suppression.minimum_distinct_users ?? 5
  const suppressed = Boolean(benchmark?.suppressed) || !benchmark?.summary
  const overviewOffset = overview?.offset ?? 0
  const overviewLimit = overview?.limit ?? PAGE_SIZE

  return (
    <div className="space-y-8">
      <section aria-labelledby="admin-tenant-benchmark-heading" className="space-y-4">
        <div>
          <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Tenancy</p>
          <h2 id="admin-tenant-benchmark-heading" className="mt-1 text-xl font-semibold text-fg">
            Tenant benchmark
          </h2>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Cross-tenant aggregates include only active tenants with an explicit opt-in row. Minimum cohort: {' '}
            {formatNumber(minimumTenants)} tenants and {formatNumber(minimumUsers)} distinct accepted member users.
            Internal/test accounts are excluded; no tenant identifiers, domains, member identities or documents are
            returned in benchmark aggregates.
          </p>
        </div>

        {benchmarkLoading && (
          <div role="status" className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 text-sm text-fg-3">
            Loading aggregate benchmark…
          </div>
        )}

        {!benchmarkLoading && benchmarkError && (
          <div role="alert" className="rounded-[var(--radius-lg)] border border-err/30 bg-err/5 p-5">
            <p className="text-sm font-semibold text-err">Aggregate benchmark unavailable</p>
            <p className="mt-1 text-xs text-fg-2">{benchmarkError}</p>
            <button
              type="button"
              onClick={() => void loadBenchmark()}
              className="mt-3 rounded border border-line px-3 py-1.5 text-xs text-fg-2 hover:bg-surface-2"
            >
              Retry benchmark
            </button>
          </div>
        )}

        {!benchmarkLoading && !benchmarkError && !benchmark && (
          <p className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 text-sm text-fg-3">
            Aggregate benchmark unavailable.
          </p>
        )}

        {!benchmarkLoading && !benchmarkError && benchmark && (
          <div className="space-y-4">
            {suppressed ? (
              <div
                role="status"
                className="rounded-[var(--radius-lg)] border border-amber-500/30 bg-amber-500/5 p-5"
              >
                <p className="text-sm font-semibold text-fg">Aggregate benchmark suppressed</p>
                <p className="mt-1 text-xs text-fg-2">
                  {suppressionReason(benchmark.suppression.reason)}. Metrics are withheld until at least{' '}
                  {formatNumber(minimumTenants)} tenants and {formatNumber(minimumUsers)} distinct accepted users
                  qualify.
                </p>
                <p className="mt-2 text-xs text-fg-3">
                  {`Suppressed groups: ${formatNumber(benchmark.suppression.suppressed_groups)}`}
                </p>
                <p className="mt-1 text-[11px] text-fg-3">{benchmark.suppression.note}</p>
              </div>
            ) : (
              <>
                {benchmark.summary && <BenchmarkMetricsCards metrics={benchmark.summary} />}
                {benchmark.suppression.suppressed_groups > 0 && (
                  <div role="status" className="rounded-[var(--radius-md)] border border-amber-500/30 bg-amber-500/5 px-4 py-3 text-xs text-fg-2">
                    {`${formatNumber(benchmark.suppression.suppressed_groups)} group${benchmark.suppression.suppressed_groups === 1 ? '' : 's'} suppressed below the publication threshold`}
                    {benchmark.suppression.complementary_suppressed_groups > 0
                      ? ` (including ${formatNumber(benchmark.suppression.complementary_suppressed_groups)} complementary suppression)`
                      : ''}
                    . Suppressed groups expose no metrics.
                  </div>
                )}
                <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                  <div className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
                    <h3 className="text-sm font-semibold text-fg">Aggregate groups</h3>
                    <span className="text-[10px] text-fg-3">
                      Grouped by {benchmark.group_by.replace(/_/g, ' ')} · suppression threshold enforced per group
                    </span>
                  </div>
                  <GroupTable groups={benchmark.groups} />
                </div>
                <p className="text-[11px] text-fg-3">
                  Totals and rates are published only for valid cohorts. Suppressed cohorts and groups omit all
                  averages, percentiles and rates.
                </p>
              </>
            )}
          </div>
        )}
      </section>

      <section aria-labelledby="admin-tenant-overview-heading" className="space-y-3">
        <div className="flex flex-wrap items-end justify-between gap-2">
          <div>
            <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Tenancy</p>
            <h2 id="admin-tenant-overview-heading" className="mt-1 text-xl font-semibold text-fg">
              Tenant overview
            </h2>
            <p className="mt-1 text-xs text-fg-3">
              Bounded, aggregate-only tenant telemetry. No owner/member emails, domain strings, DNS/certificate payloads
              or document content are shown.
            </p>
          </div>
          {overview && (
            <p className="text-[11px] text-fg-3">
              {`Showing ${formatNumber(overview.items.length ? overview.offset + 1 : 0)}–${formatNumber(overview.offset + overview.items.length)} of ${formatNumber(overview.total)}`}
            </p>
          )}
        </div>

        {overviewLoading && (
          <div role="status" className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 text-sm text-fg-3">
            Loading tenant overview…
          </div>
        )}

        {!overviewLoading && overviewError && (
          <div role="alert" className="rounded-[var(--radius-lg)] border border-err/30 bg-err/5 p-5">
            <p className="text-sm font-semibold text-err">Tenant overview unavailable</p>
            <p className="mt-1 text-xs text-fg-2">{overviewError}</p>
            <button
              type="button"
              onClick={() => void loadOverview(overviewOffset)}
              className="mt-3 rounded border border-line px-3 py-1.5 text-xs text-fg-2 hover:bg-surface-2"
            >
              Retry overview
            </button>
          </div>
        )}

        {!overviewLoading && !overviewError && !overview && (
          <p className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 text-sm text-fg-3">
            Tenant overview unavailable.
          </p>
        )}

        {!overviewLoading && !overviewError && overview && (
          <div className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
            {overview.items.length === 0 ? (
              <p className="px-5 py-8 text-center text-sm text-fg-3">No tenants found.</p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[1050px] border-collapse text-sm">
                  <caption className="sr-only">Aggregate tenant overview by tenant</caption>
                  <thead>
                    <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Tenant</th>
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Plan</th>
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Status</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">Seats</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">Accepted / active</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">Cohorts</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">Submissions</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">Activation</th>
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Domain health</th>
                    </tr>
                  </thead>
                  <tbody>
                    {overview.items.map(item => (
                      <tr key={item.tenant_id} className="border-t border-line text-xs text-fg-2">
                        <th scope="row" className="px-3 py-3 text-left">
                          <span className="block font-medium text-fg">{item.name}</span>
                          <span className="mt-0.5 block font-mono text-[10px] text-fg-3">{item.slug}</span>
                        </th>
                        <td className="px-3 py-3">{item.plan_id}</td>
                        <td className="px-3 py-3">
                          <span className={`inline-flex rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${item.active ? 'bg-ok/10 text-ok' : 'bg-surface-2 text-fg-3'}`}>
                            {item.active ? 'Active' : 'Inactive'}
                          </span>
                        </td>
                        <td className="px-3 py-3 text-right tabular-nums">
                          <span className="block text-fg">{`${formatNumber(item.seats_used)} / ${formatNumber(item.seat_limit)}`}</span>
                          <span className="block text-[10px] text-fg-3">
                            {`${formatNumber(item.seats_available)} available · ${percent(item.seat_utilization)}`}
                          </span>
                        </td>
                        <td className="px-3 py-3 text-right tabular-nums">
                          {`${formatNumber(item.accepted_members)} / ${formatNumber(item.active_members)}`}
                        </td>
                        <td className="px-3 py-3 text-right tabular-nums">
                          <span className="block text-fg">{formatNumber(item.cohort_count)}</span>
                          <span className="block text-[10px] text-fg-3">{`${formatNumber(item.cohort_member_count)} members`}</span>
                        </td>
                        <td className="px-3 py-3 text-right tabular-nums">{formatNumber(item.submission_count)}</td>
                        <td className="px-3 py-3 text-right tabular-nums">
                          <span className="block text-fg">{percent(item.activation.activation_rate)}</span>
                          <span className="block text-[10px] text-fg-3">{`${formatNumber(item.activation.submitted)} submitted`}</span>
                        </td>
                        <td className="px-3 py-3">
                          <span className="block text-fg-2">{DOMAIN_HEALTH_COPY[item.domain_health.status] ?? item.domain_health.status}</span>
                          <span className="block text-[10px] text-fg-3">
                            {`Last checked ${formatDateTime(item.domain_health.last_checked_at)}`}
                          </span>
                          <span className="block text-[10px] text-fg-3">
                            {`Verified ${formatDateTime(item.domain_health.verified_at)}`}
                          </span>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line px-4 py-3 text-xs text-fg-3">
              <span>{`Page offset ${formatNumber(overview.offset)} · page size ${formatNumber(overviewLimit)}`}</span>
              <div className="flex gap-2">
                <button
                  type="button"
                  disabled={overviewLoading || overview.offset <= 0}
                  onClick={() => void loadOverview(Math.max(0, overviewOffset - overviewLimit))}
                  className="rounded border border-line px-3 py-1.5 font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                >
                  Previous
                </button>
                <button
                  type="button"
                  disabled={overviewLoading || !overview.has_more}
                  onClick={() => void loadOverview(overviewOffset + overviewLimit)}
                  className="rounded border border-line px-3 py-1.5 font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                >
                  Next
                </button>
              </div>
            </div>
          </div>
        )}
      </section>
    </div>
  )
}
