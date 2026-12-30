'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  apiClient,
  type AdminSeoPerformancePageRow,
  type AdminSeoPerformanceQueryRow,
  type AdminSeoPerformanceReport,
  type AdminSeoPerformanceResponse,
} from '@/lib/api-client'

const SEO_DAY_OPTIONS = [7, 30, 90] as const
export const SEARCH_CONSOLE_DWELL_TIME_NOTE = 'Search Console does not provide dwell time.'
const numberFormatter = new Intl.NumberFormat('en-IN')

export type AdminSeoPerformanceStatus =
  | 'loading'
  | 'not_configured'
  | 'error'
  | 'ready'

export interface AdminSeoPerformanceInitialState {
  status: AdminSeoPerformanceStatus
  data?: AdminSeoPerformanceResponse | null
  error?: string | null
}

export interface AdminSeoPerformanceProps {
  /** Selected admin range; same 7/30/90-day range as the Growth panel. */
  days: number
  /** Optional testable override; when provided no request is issued. */
  initialState?: AdminSeoPerformanceInitialState
}

export function normalizeSeoDays(days: number): number {
  return (SEO_DAY_OPTIONS as readonly number[]).includes(days) ? days : 30
}

export function formatSeoCount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return numberFormatter.format(value)
}

export function formatSeoCtr(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${(value * 100).toFixed(2)}%`
}

export function formatSeoPosition(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return value.toFixed(1)
}

function propertyHost(property: string | null | undefined): string | null {
  if (!property) return null
  const trimmed = property.trim().toLowerCase()
  if (!trimmed) return null
  if (trimmed.startsWith('sc-domain:')) {
    const domain = trimmed.slice('sc-domain:'.length).replace(/\.$/, '')
    return /^[a-z0-9.-]+$/.test(domain) ? domain : null
  }
  try {
    const parsed = new URL(trimmed)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null
    return parsed.hostname.toLowerCase().replace(/\.$/, '') || null
  } catch {
    return null
  }
}

/**
 * Return a safe same-site href for a Search Console page URL, or null when the
 * value must be rendered as plain text. Relative paths stay same-origin; absolute
 * URLs must be http(s) on the configured property host (or a subdomain) with no
 * userinfo. Never returns javascript:, data: or cross-site links.
 */
export function safePageHref(
  page: string | null | undefined,
  property: string | null | undefined,
): string | null {
  if (typeof page !== 'string') return null
  const trimmed = page.trim()
  if (!trimmed || trimmed.length > 2048) return null
  if (/[\u0000-\u001f\u007f\s]/.test(trimmed)) return null
  if (trimmed.startsWith('/') && !trimmed.startsWith('//')) return trimmed
  let parsed: URL
  try {
    parsed = new URL(trimmed)
  } catch {
    return null
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null
  if (parsed.username || parsed.password) return null
  const host = parsed.hostname.toLowerCase().replace(/\.$/, '')
  const allowedHost = propertyHost(property)
  if (!host || !allowedHost) return null
  if (host !== allowedHost && !host.endsWith(`.${allowedHost}`)) return null
  return parsed.href
}

export function isSeoNotConfiguredError(error: unknown): boolean {
  if (error && typeof error === 'object') {
    const candidate = error as {
      code?: unknown
      status?: unknown
      detail?: unknown
    }
    if (candidate.code === 'not_configured' || candidate.status === 'not_configured') {
      return true
    }
    const detail = candidate.detail
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      const nested = detail as { code?: unknown; status?: unknown }
      if (nested.code === 'not_configured' || nested.status === 'not_configured') {
        return true
      }
    }
  }
  const message = error instanceof Error ? error.message : String(error ?? '')
  return /\bnot_configured\b/.test(message)
}

function limitationsFor(data: AdminSeoPerformanceReport): string[] {
  const items = [SEARCH_CONSOLE_DWELL_TIME_NOTE]
  for (const item of data.limitations ?? []) {
    if (
      typeof item === 'string' &&
      item.trim() &&
      !items.includes(item)
    ) {
      items.push(item)
    }
  }
  return items
}

type BreakdownSortKey = 'label' | 'clicks' | 'impressions' | 'ctr' | 'average_position'
type SortDirection = 'asc' | 'desc'

function defaultSortDirection(key: BreakdownSortKey): SortDirection {
  return key === 'label' || key === 'average_position' ? 'asc' : 'desc'
}

function rowLabel(row: AdminSeoPerformanceQueryRow | AdminSeoPerformancePageRow): string {
  return 'query' in row ? row.query : row.page
}

function BreakdownTable({
  kind,
  rows,
  property,
  truncated,
  limit,
}: {
  kind: 'queries' | 'pages'
  rows: Array<AdminSeoPerformanceQueryRow | AdminSeoPerformancePageRow>
  property: string
  truncated: boolean
  limit: number
}) {
  const isQueries = kind === 'queries'
  const title = isQueries ? 'Top queries' : 'Top pages'
  const labelHeader = isQueries ? 'Query' : 'Page'
  const emptyMessage = isQueries
    ? 'No query data in this period.'
    : 'No page data in this period.'
  const [sortKey, setSortKey] = useState<BreakdownSortKey>('clicks')
  const [sortDirection, setSortDirection] = useState<SortDirection>('desc')

  const sortedRows = useMemo(() => {
    const factor = sortDirection === 'asc' ? 1 : -1
    return [...rows].sort((left, right) => {
      if (sortKey === 'label') {
        return rowLabel(left).localeCompare(rowLabel(right)) * factor
      }
      const leftValue = left[sortKey]
      const rightValue = right[sortKey]
      const leftNumber = Number.isFinite(leftValue) ? Number(leftValue) : null
      const rightNumber = Number.isFinite(rightValue) ? Number(rightValue) : null
      if (leftNumber === null && rightNumber === null) return 0
      if (leftNumber === null) return 1
      if (rightNumber === null) return -1
      if (leftNumber === rightNumber) return 0
      return leftNumber < rightNumber ? -factor : factor
    })
  }, [rows, sortDirection, sortKey])

  const toggleSort = (key: BreakdownSortKey) => {
    if (key === sortKey) {
      setSortDirection((current) => (current === 'asc' ? 'desc' : 'asc'))
      return
    }
    setSortKey(key)
    setSortDirection(defaultSortDirection(key))
  }

  const ariaSort = (key: BreakdownSortKey): 'ascending' | 'descending' | 'none' => {
    if (sortKey !== key) return 'none'
    return sortDirection === 'asc' ? 'ascending' : 'descending'
  }

  const sortButton = (key: BreakdownSortKey, label: string) => (
    <button
      type="button"
      onClick={() => toggleSort(key)}
      aria-label={`Sort by ${label}`}
      className="inline-flex items-center gap-1 rounded font-semibold uppercase tracking-wider text-inherit hover:text-fg-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-1"
    >
      {label}
      <span aria-hidden="true" className="text-[8px]">
        {sortKey === key ? (sortDirection === 'asc' ? '▲' : '▼') : '↕'}
      </span>
    </button>
  )

  return (
    <div className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-line px-4 py-3">
        <h4 className="text-xs font-semibold text-fg">{title}</h4>
        <span className="text-[10px] text-fg-3">
          {truncated
            ? `Truncated to top ${limit} · more rows available upstream`
            : `Showing top ${limit}`}
        </span>
      </div>
      {rows.length === 0 ? (
        <p className="px-4 py-6 text-center text-xs text-fg-3">{emptyMessage}</p>
      ) : (
        <div className="overflow-x-auto">
          <table
            data-seo-breakdown={kind}
            className="w-full min-w-[560px] border-collapse text-xs"
          >
            <caption className="sr-only">
              {isQueries ? 'Top Search Console queries' : 'Top Search Console pages'}
            </caption>
            <thead>
              <tr className="border-b border-line bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                <th scope="col" aria-sort={ariaSort('label')} className="px-4 py-2 text-left font-semibold">
                  {sortButton('label', labelHeader)}
                </th>
                <th scope="col" aria-sort={ariaSort('clicks')} className="px-3 py-2 text-right font-semibold">
                  {sortButton('clicks', 'Clicks')}
                </th>
                <th scope="col" aria-sort={ariaSort('impressions')} className="px-3 py-2 text-right font-semibold">
                  {sortButton('impressions', 'Impressions')}
                </th>
                <th scope="col" aria-sort={ariaSort('ctr')} className="px-3 py-2 text-right font-semibold">
                  {sortButton('ctr', 'CTR')}
                </th>
                <th scope="col" aria-sort={ariaSort('average_position')} className="px-4 py-2 text-right font-semibold">
                  {sortButton('average_position', 'Avg position')}
                </th>
              </tr>
            </thead>
            <tbody>
              {sortedRows.map((row, index) => {
                const isQueryRow = 'query' in row
                const label = isQueryRow ? row.query : row.page
                const href = isQueryRow ? null : safePageHref(row.page, property)
                return (
                  <tr key={`${label}-${index}`} className="border-t border-line">
                    <th
                      scope="row"
                      className={`max-w-[360px] px-4 py-2 text-left font-normal text-fg-2 ${
                        isQueries ? 'break-words' : 'break-all'
                      }`}
                    >
                      {href ? (
                        <a
                          href={href}
                          target="_blank"
                          rel="noopener noreferrer"
                          className="text-accent-strong underline decoration-accent/40 underline-offset-2 hover:decoration-accent"
                        >
                          {label}
                        </a>
                      ) : (
                        <span>{label}</span>
                      )}
                    </th>
                    <td className="px-3 py-2 text-right text-fg">{formatSeoCount(row.clicks)}</td>
                    <td className="px-3 py-2 text-right text-fg-2">
                      {formatSeoCount(row.impressions)}
                    </td>
                    <td className="px-3 py-2 text-right text-fg-2">{formatSeoCtr(row.ctr)}</td>
                    <td className="px-4 py-2 text-right text-fg-2">
                      {formatSeoPosition(row.average_position)}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

export default function AdminSeoPerformance({
  days,
  initialState,
}: AdminSeoPerformanceProps) {
  const normalizedDays = normalizeSeoDays(days)
  const [status, setStatus] = useState<AdminSeoPerformanceStatus>(
    initialState?.status ?? 'loading',
  )
  const [data, setData] = useState<AdminSeoPerformanceResponse | null>(
    initialState?.data ?? null,
  )
  const [error, setError] = useState<string | null>(initialState?.error ?? null)
  const generation = useRef(0)

  const load = useCallback(async () => {
    const current = ++generation.current
    setStatus('loading')
    setError(null)
    try {
      const next = await apiClient.getAdminSeoPerformance(normalizedDays)
      if (generation.current !== current) return
      setData(next)
      setStatus(next.status === 'not_configured' ? 'not_configured' : 'ready')
    } catch (err) {
      if (generation.current !== current) return
      setData(null)
      if (isSeoNotConfiguredError(err)) {
        setStatus('not_configured')
        setError(null)
      } else {
        setStatus('error')
        setError(
          err instanceof Error ? err.message : 'Failed to load Search Console performance',
        )
      }
    }
  }, [normalizedDays])

  useEffect(() => {
    if (initialState) return
    void load()
    return () => {
      generation.current += 1
    }
  }, [initialState, load])

  const readyData = data && data.status === 'ready' ? data : null
  const maxTrendClicks = readyData
    ? Math.max(
        0,
        ...readyData.trend.map((item) =>
          Number.isFinite(item.clicks) ? item.clicks : 0,
        ),
      )
    : 0
  const statusLabel =
    status === 'not_configured'
      ? 'Not configured'
      : status === 'loading'
        ? 'Loading'
        : status === 'error'
          ? 'Unavailable'
          : readyData?.cached
            ? 'Cached'
            : 'Finalized'

  return (
    <section
      aria-labelledby="seo-performance-heading"
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id="seo-performance-heading" className="text-sm font-semibold text-fg">
            SEO &amp; content performance
          </h3>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Read-only finalized web search metrics from Google Search Console, aggregated by
            date, query and page for a range ending yesterday in Pacific Time. No browser
            session or cookie is reused. {SEARCH_CONSOLE_DWELL_TIME_NOTE}
          </p>
        </div>
        <span
          className={
            status === 'not_configured'
              ? 'rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn'
              : status === 'error'
                ? 'rounded-full border border-err/30 bg-err/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-err'
                : 'rounded-full border border-line bg-surface-2 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-fg-3'
          }
        >
          {statusLabel}
        </span>
      </div>

      {status === 'not_configured' && (
        <div
          role="status"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
        >
          <p className="font-semibold">Search Console analytics are not configured</p>
          <p className="mt-1 leading-relaxed">
            The server-side Search Console service account or property is not configured on this
            deployment. No request was sent to Google Search Console and no credential is exposed
            to the browser. Configure the server-only service account and property to enable SEO
            reporting.
          </p>
        </div>
      )}

      {status === 'loading' && (
        <p role="status" className="mt-4 text-xs text-fg-3">
          Loading Search Console performance…
        </p>
      )}

      {status === 'error' && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-err/30 bg-err/10 px-4 py-3 text-xs text-err"
        >
          <p className="font-semibold">Search Console analytics unavailable</p>
          {error && <p className="mt-1 leading-relaxed">{error}</p>}
          <p className="mt-1 text-[11px] text-fg-3">
            Upstream response bodies, credentials and tokens are never shown. Retry after checking
            the server configuration or Google Search Console access.
          </p>
          <button
            type="button"
            onClick={() => void load()}
            className="mt-2 rounded border border-line bg-surface px-2.5 py-1 text-[11px] font-medium text-fg-2 hover:bg-surface-2"
          >
            Retry
          </button>
        </div>
      )}

      {status === 'ready' && readyData && (
        <div className="mt-4 space-y-4">
          <div className="flex flex-wrap items-center gap-2 text-[10px] text-fg-3">
            <span className="rounded border border-line bg-bg px-2 py-0.5 font-medium text-fg-2">
              Property: {readyData.property}
            </span>
            <span className="rounded border border-line bg-bg px-2 py-0.5">
              {`Finalized period: ${readyData.period.start_date} – ${readyData.period.end_date} (${readyData.period.timezone}, ${readyData.period.days} days)`}
            </span>
            <span className="rounded border border-line bg-bg px-2 py-0.5">
              {`Data through: ${readyData.data_through} · final`}
            </span>
            <span className="rounded border border-line bg-bg px-2 py-0.5">
              {readyData.cached ? 'Cached (15 min)' : 'Fresh'}
            </span>
            {readyData.truncated.top_queries && (
              <span className="rounded border border-warn/30 bg-warn/10 px-2 py-0.5 font-semibold text-warn">
                Top queries truncated
              </span>
            )}
            {readyData.truncated.top_pages && (
              <span className="rounded border border-warn/30 bg-warn/10 px-2 py-0.5 font-semibold text-warn">
                Top pages truncated
              </span>
            )}
          </div>

          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            {[
              { label: 'Clicks', value: formatSeoCount(readyData.summary.clicks) },
              { label: 'Impressions', value: formatSeoCount(readyData.summary.impressions) },
              { label: 'CTR', value: formatSeoCtr(readyData.summary.ctr) },
              { label: 'Avg position', value: formatSeoPosition(readyData.summary.average_position) },
            ].map((item) => (
              <div
                key={item.label}
                className="rounded-[var(--radius-lg)] border border-line bg-surface p-4"
              >
                <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
                  {item.label}
                </p>
                <p className="mt-2 text-2xl font-semibold tracking-tight text-fg">{item.value}</p>
              </div>
            ))}
          </div>

          <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h4 className="text-xs font-semibold text-fg">Daily trend</h4>
                <p className="mt-0.5 text-[10px] text-fg-3">
                  Finalized clicks per day · Pacific Time
                </p>
              </div>
              <span className="text-[10px] text-fg-3">
                {readyData.trend.length} days
              </span>
            </div>
            <div
              className="mt-3 flex h-32 items-end gap-1"
              role="img"
              aria-label="Daily Search Console clicks trend"
            >
              {readyData.trend.map((point) => {
                const height =
                  maxTrendClicks > 0 && Number.isFinite(point.clicks)
                    ? Math.max(2, Math.round((point.clicks / maxTrendClicks) * 100))
                    : 0
                return (
                  <div
                    key={point.date}
                    className="min-w-[2px] flex-1 rounded-t bg-accent/70"
                    style={{ height: `${height}%` }}
                    title={`${point.date}: ${formatSeoCount(point.clicks)} clicks`}
                  />
                )
              })}
            </div>
            <table className="sr-only">
              <caption>Daily Search Console trend</caption>
              <thead>
                <tr>
                  <th scope="col">Date</th>
                  <th scope="col">Clicks</th>
                  <th scope="col">Impressions</th>
                  <th scope="col">CTR</th>
                  <th scope="col">Average position</th>
                </tr>
              </thead>
              <tbody>
                {readyData.trend.map((point) => (
                  <tr key={`${point.date}-row`}>
                    <td>{point.date}</td>
                    <td>{formatSeoCount(point.clicks)}</td>
                    <td>{formatSeoCount(point.impressions)}</td>
                    <td>{formatSeoCtr(point.ctr)}</td>
                    <td>{formatSeoPosition(point.average_position)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="grid gap-4 xl:grid-cols-2">
            <BreakdownTable
              kind="queries"
              rows={readyData.top_queries}
              property={readyData.property}
              truncated={readyData.truncated.top_queries}
              limit={readyData.limits?.top_queries ?? 20}
            />
            <BreakdownTable
              kind="pages"
              rows={readyData.top_pages}
              property={readyData.property}
              truncated={readyData.truncated.top_pages}
              limit={readyData.limits?.top_pages ?? 20}
            />
          </div>

          <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-4 py-3">
            <h4 className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">
              Limitations
            </h4>
            <ul className="mt-1 space-y-1 text-[11px] leading-relaxed text-fg-3">
              {limitationsFor(readyData).map((item) => (
                <li key={item}>• {item}</li>
              ))}
            </ul>
          </div>
        </div>
      )}
    </section>
  )
}
