'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminSurfaceUsageResponse,
  type AdminSurfaceUsageSurfaceKey,
  type AdminSurfaceUsageSurfaceRow,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from './AdminCohortControl'
import { formatNumber } from './admin-format'

const RANGES = [7, 30, 90, 365] as const
const SURFACES: Array<{ key: '' | AdminSurfaceUsageSurfaceKey; label: string }> = [
  { key: '', label: 'All surfaces' },
  { key: 'public_api', label: 'Public API' },
  { key: 'browser_extension', label: 'Browser extension' },
  { key: 'tui', label: 'TUI' },
]

function number(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '-' : formatNumber(value)
}

function percent(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '-' : `${value.toFixed(1)}%`
}

function timestamp(value: string | null): string {
  if (!value) return '-'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? '-' : parsed.toLocaleString()
}

function Metric({ label, value, detail }: { label: string; value: string; detail?: string }) {
  return (
    <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
      <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">{label}</p>
      <p className="mt-2 text-2xl font-semibold tracking-tight text-fg">{value}</p>
      {detail && <p className="mt-1 text-[11px] leading-relaxed text-fg-3">{detail}</p>}
    </div>
  )
}

function SurfaceCard({ row }: { row: AdminSurfaceUsageSurfaceRow }) {
  if (row.suppressed) {
    return (
      <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-fg">{row.label}</h3>
          <span className="rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[10px] font-semibold text-fg-3">
            Suppressed
          </span>
        </div>
        <p className="mt-3 text-xs leading-relaxed text-fg-3">
          Hidden: fewer than the minimum cohort size of active accounts. Counts, rates and route
          rows are withheld.
        </p>
      </article>
    )
  }
  const clientsDetail =
    row.surface === 'public_api'
      ? `${number(row.enabled_keys)} enabled keys; ${number(row.active_keys)} used in window`
      : `${number(row.active_accounts_clients)} active accounts/clients (no device id stored)`
  return (
    <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-fg">{row.label}</h3>
        <span className="rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[10px] font-semibold text-fg-3">
          {number(row.active_users)} active users
        </span>
      </div>
      <dl className="mt-4 grid grid-cols-2 gap-3 text-xs">
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Requests</dt>
          <dd className="mt-0.5 text-lg font-semibold text-fg">{number(row.requests)}</dd>
        </div>
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Error rate</dt>
          <dd className="mt-0.5 text-lg font-semibold text-fg">{percent(row.error_rate)}</dd>
        </div>
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Quota units</dt>
          <dd className="mt-0.5 font-medium text-fg">{number(row.quota_units)}</dd>
        </div>
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Metered requests</dt>
          <dd className="mt-0.5 font-medium text-fg">{number(row.metered_requests)}</dd>
        </div>
      </dl>
      <p className="mt-3 text-[11px] leading-relaxed text-fg-3">{clientsDetail}</p>
      <p className="mt-1 text-[11px] leading-relaxed text-fg-3">
        4xx: {number(row.requests_4xx)} - 5xx: {number(row.requests_5xx)} - Last activity:{' '}
        {timestamp(row.last_activity)}
      </p>
    </article>
  )
}

function RouteTable({ rows }: { rows: AdminSurfaceUsageSurfaceRow[] }) {
  return (
    <div className="overflow-x-auto rounded border border-line">
      <table className="w-full min-w-[820px] text-left text-xs">
        <caption className="sr-only">Bounded surface usage by canonical route</caption>
        <thead className="bg-surface-2 text-[10px] uppercase tracking-[0.14em] text-fg-3">
          <tr>
            <th className="px-3 py-2 font-semibold">Surface</th>
            <th className="px-3 py-2 font-semibold">Canonical route</th>
            <th className="px-3 py-2 text-right font-semibold">Requests</th>
            <th className="px-3 py-2 text-right font-semibold">4xx/5xx</th>
            <th className="px-3 py-2 text-right font-semibold">Error rate</th>
            <th className="px-3 py-2 text-right font-semibold">Quota units</th>
            <th className="px-3 py-2 text-right font-semibold">Metered</th>
            <th className="px-3 py-2 text-right font-semibold">Last activity</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {rows.flatMap((surface) =>
            surface.by_route.map((route) => (
              <tr key={`${surface.surface}:${route.route}`}>
                <td className="px-3 py-1.5 text-fg-3">{surface.label}</td>
                <td className="px-3 py-1.5 font-mono text-[11px] text-fg">{route.route}</td>
                <td className="px-3 py-1.5 text-right font-medium text-fg">
                  {number(route.requests)}
                </td>
                <td className="px-3 py-1.5 text-right text-fg-3">
                  {number(route.requests_4xx)} / {number(route.requests_5xx)}
                </td>
                <td className="px-3 py-1.5 text-right text-fg-3">
                  {percent(route.error_rate)}
                </td>
                <td className="px-3 py-1.5 text-right text-fg-3">
                  {number(route.quota_units)}
                </td>
                <td className="px-3 py-1.5 text-right text-fg-3">
                  {number(route.metered_requests)}
                </td>
                <td className="px-3 py-1.5 text-right text-[10px] text-fg-3">
                  {timestamp(route.last_activity)}
                </td>
              </tr>
            )),
          )}
          {rows.every((surface) => surface.by_route.length === 0) && (
            <tr>
              <td colSpan={8} className="px-3 py-6 text-center text-fg-3">
                No route rows are visible for this selection.
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}

export default function AdminSurfaceUsage({ initialDays = 30 }: { initialDays?: number }) {
  const [days, setDays] = useState(initialDays)
  const [surface, setSurface] = useState<'' | AdminSurfaceUsageSurfaceKey>('')
  const [plan, setPlan] = useState('')
  const [appliedPlan, setAppliedPlan] = useState('')
  const [data, setData] = useState<AdminSurfaceUsageResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
  const generation = useRef(0)

  const load = useCallback(async () => {
    const current = ++generation.current
    setLoading(true)
    setError(null)
    try {
      const next = await apiClient.getAdminSurfaceUsage({
        days,
        surface: surface || undefined,
        plan: appliedPlan || undefined,
        include_internal: includeInternal,
      })
      if (generation.current === current) setData(next)
    } catch (err) {
      if (generation.current === current) {
        setError(err instanceof Error ? err.message : 'Failed to load surface usage analytics')
      }
    } finally {
      if (generation.current === current) setLoading(false)
    }
  }, [appliedPlan, days, includeInternal, surface])

  useEffect(() => {
    void load()
  }, [load])

  const reconciliation = data?.public_api_reconciliation
  const suppressedCount = (data?.surfaces ?? []).filter((row) => row.suppressed).length

  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="border-b border-line px-5 py-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-fg">Public API, extension and TUI usage</h2>
            <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
              Aggregate authenticated usage for the public API (/api/v1), browser extension
              (X-Latexy-Client: browser_extension) and TUI (X-Latexy-Client: tui). Stored rows
              contain only a UTC day, canonical route template, status class, account FK and
              counters. No key hashes or prefixes, tokens, user ids, bodies, IP addresses, user
              agents or device ids are stored or returned. Surfaces with fewer than{' '}
              {data?.minimum_cohort_size ?? 5} active users are suppressed.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <div className="flex items-center rounded border border-line bg-surface-2 p-0.5">
              {RANGES.map((range) => (
                <button
                  key={range}
                  type="button"
                  onClick={() => setDays(range)}
                  aria-pressed={days === range}
                  className={`rounded px-2 py-1 text-[10px] font-medium transition ${
                    days === range
                      ? 'bg-surface text-fg shadow-sm'
                      : 'text-fg-3 hover:text-fg'
                  }`}
                >
                  {range}d
                </button>
              ))}
            </div>
            <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
              Surface
              <select
                aria-label="Filter surface usage by surface"
                value={surface}
                onChange={(event) =>
                  setSurface(event.target.value as '' | AdminSurfaceUsageSurfaceKey)
                }
                className="ml-2 min-h-[30px] rounded border border-line bg-bg px-2 py-1 text-xs font-normal normal-case tracking-normal text-fg"
              >
                {SURFACES.map((item) => (
                  <option key={item.key || 'all'} value={item.key}>
                    {item.label}
                  </option>
                ))}
              </select>
            </label>
            <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
              Plan
              <input
                type="text"
                aria-label="Filter surface usage by plan"
                placeholder="All plans"
                value={plan}
                onChange={(event) => setPlan(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') setAppliedPlan(plan.trim().toLowerCase())
                }}
                className="ml-2 min-h-[30px] w-24 rounded border border-line bg-bg px-2 py-1 text-xs font-normal normal-case tracking-normal text-fg"
              />
            </label>
            <button
              type="button"
              onClick={() => setAppliedPlan(plan.trim().toLowerCase())}
              disabled={loading}
              className="rounded border border-line px-2.5 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
            >
              Apply plan
            </button>
            <button
              type="button"
              onClick={() => void load()}
              disabled={loading}
              className="rounded border border-line px-2.5 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
            >
              Refresh
            </button>
            <AdminCohortToggle
              includeInternal={includeInternal}
              onChange={setIncludeInternal}
              cohort={data?.cohort}
            />
          </div>
        </div>
      </div>

      {error && (
        <p role="alert" className="mx-5 mt-4 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err">
          {error}
        </p>
      )}

      {loading && !data ? (
        <div role="status" aria-live="polite" className="px-5 py-10 text-center text-sm text-fg-3">
          Loading surface usage...
        </div>
      ) : data ? (
        <div className="space-y-5 px-5 py-4">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-fg-3">
            <span>
              {data.start_date} to {data.end_date} UTC - {data.days} day window
            </span>
            <span>
              {suppressedCount > 0
                ? `${suppressedCount} surface(s) suppressed (<${data.minimum_cohort_size} active users)`
                : `Privacy floor: ${data.minimum_cohort_size} active users`}
            </span>
          </div>

          <div className="grid gap-3 lg:grid-cols-3">
            {data.surfaces.map((row) => (
              <SurfaceCard key={row.surface} row={row} />
            ))}
          </div>

          <div>
            <h3 className="mb-2 text-xs font-semibold text-fg">Bounded usage by canonical route</h3>
            <RouteTable rows={data.surfaces} />
          </div>

          {reconciliation && (
            <div className="rounded border border-line bg-surface-2 p-4">
              <h3 className="text-xs font-semibold text-fg">Public API reconciliation</h3>
              {reconciliation.suppressed ? (
                <p className="mt-2 text-xs text-fg-3">
                  Suppressed: the public API cohort is below {data.minimum_cohort_size} active
                  users, so reconciliation totals are withheld.
                </p>
              ) : (
                <div className="mt-3 grid gap-3 text-xs sm:grid-cols-3">
                  <div>
                    <p className="text-[10px] uppercase tracking-wider text-fg-3">
                      Lifetime authorization successes
                    </p>
                    <p className="mt-0.5 text-base font-semibold text-fg">
                      {number(reconciliation.lifetime_authorization_successes)}
                    </p>
                    <p className="text-[10px] text-fg-3">developer_api_keys.request_count</p>
                  </div>
                  <div>
                    <p className="text-[10px] uppercase tracking-wider text-fg-3">
                      Instrumented surface requests
                    </p>
                    <p className="mt-0.5 text-base font-semibold text-fg">
                      {number(reconciliation.surface_requests)}
                    </p>
                    <p className="text-[10px] text-fg-3">selected metric window</p>
                  </div>
                  <div>
                    <p className="text-[10px] uppercase tracking-wider text-fg-3">
                      Unattributed lifetime requests
                    </p>
                    <p className="mt-0.5 text-base font-semibold text-fg">
                      {number(reconciliation.unattributed_lifetime_requests)}
                    </p>
                    <p className="text-[10px] text-fg-3">pre-instrumentation + delta</p>
                  </div>
                </div>
              )}
              <p className="mt-3 text-[11px] leading-relaxed text-fg-3">{reconciliation.note}</p>
            </div>
          )}

          <div className="rounded border border-line bg-surface p-4 text-[11px] leading-relaxed text-fg-3">
            <h3 className="text-xs font-semibold text-fg">Definitions and limitations</h3>
            <ul className="mt-2 list-disc space-y-1 pl-4">
              <li>No pre-instrumentation history is fabricated or backfilled.</li>
              <li>Device ids are not collected; TUI and extension client counts are account counts.</li>
              <li>Quota units are allowed consumptions from entitlement_service.consume_quota; metered requests are public API authorization successes.</li>
              <li>Surfaces with fewer than 5 active accounts in the window are suppressed by design.</li>
            </ul>
          </div>
        </div>
      ) : (
        <div className="px-5 py-10 text-center text-sm text-fg-3">
          Surface usage is unavailable. Adjust the filters or retry.
        </div>
      )}
    </section>
  )
}
