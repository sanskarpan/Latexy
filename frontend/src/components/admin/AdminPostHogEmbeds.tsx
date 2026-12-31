'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminPostHogEmbedChartSeries,
  type AdminPostHogEmbedDashboard,
  type AdminPostHogEmbedInsight,
  type AdminPostHogEmbedsResponse,
} from '@/lib/api-client'

export type AdminPostHogEmbedsStatus =
  | 'idle'
  | 'loading'
  | 'ready'
  | 'not_configured'
  | 'error'

export interface AdminPostHogEmbedsInitialState {
  status: AdminPostHogEmbedsStatus
  result?: AdminPostHogEmbedsResponse | null
  error?: string | null
}

export function isPostHogEmbedsNotConfiguredError(error: unknown): boolean {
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

function formatChartValue(value: number): string {
  if (!Number.isFinite(value)) return '0'
  return value.toLocaleString('en-US', { maximumFractionDigits: 2 })
}

function SeriesSparkline({
  insightName,
  series,
}: {
  insightName: string
  series: AdminPostHogEmbedChartSeries
}) {
  const points = series.points
  if (points.length === 0) return null
  const width = 240
  const height = 48
  const padding = 3
  const maxValue = Math.max(...points.map((point) => point.value), 1)
  const step = points.length > 1 ? (width - padding * 2) / (points.length - 1) : 0
  const coords = points.map((point, index) => {
    const x = points.length > 1 ? padding + index * step : width / 2
    const y = height - padding - (point.value / maxValue) * (height - padding * 2)
    return { x, y }
  })
  const firstLabel = points[0]?.label ?? ''
  const lastPoint = points[points.length - 1]
  const lastLabel = lastPoint?.label ?? ''
  const latest = typeof series.last === 'number' ? series.last : (lastPoint?.value ?? 0)
  const lastCoord = coords[coords.length - 1]
  return (
    <div className="rounded border border-line bg-surface-2/30 p-2">
      <div className="flex items-baseline justify-between gap-2">
        <span className="text-[10px] font-medium text-fg-2">{series.name}</span>
        <span className="font-mono text-[11px] font-semibold tabular-nums text-fg">
          {formatChartValue(latest)}
        </span>
      </div>
      <svg
        role="img"
        aria-label={`${insightName} ${series.name} trend chart, ${points.length} points, latest ${formatChartValue(latest)}`}
        viewBox={`0 0 ${width} ${height}`}
        className="mt-1 h-12 w-full text-accent"
        preserveAspectRatio="none"
        focusable="false"
      >
        <title>{`${insightName} — ${series.name}`}</title>
        <polyline
          fill="none"
          stroke="currentColor"
          strokeWidth="1.5"
          strokeLinejoin="round"
          strokeLinecap="round"
          points={coords.map((point) => `${point.x.toFixed(2)},${point.y.toFixed(2)}`).join(' ')}
          vectorEffect="non-scaling-stroke"
        />
        <circle cx={lastCoord.x.toFixed(2)} cy={lastCoord.y.toFixed(2)} r="2.5" fill="currentColor" />
      </svg>
      <div className="mt-0.5 flex justify-between gap-2 text-[9px] text-fg-3">
        <span className="tabular-nums">{firstLabel}</span>
        <span className="tabular-nums">{lastLabel}</span>
      </div>
      {typeof series.total === 'number' && (
        <p className="mt-0.5 text-[9px] text-fg-3">
          Sum of points <span className="tabular-nums">{formatChartValue(series.total)}</span>
        </p>
      )}
    </div>
  )
}

function BarItemsChart({
  insightName,
  items,
}: {
  insightName: string
  items: Array<{ label: string; value: number }>
}) {
  const maxValue = Math.max(...items.map((item) => item.value), 1)
  return (
    <ul aria-label={`${insightName} bar chart`} className="mt-2 space-y-1.5">
      {items.map((item, index) => {
        const width = Math.min(100, Math.max(0, (item.value / maxValue) * 100))
        return (
          <li
            key={`${item.label}:${index}`}
            className="grid grid-cols-[auto_1fr_auto] items-center gap-2 text-[10px]"
          >
            <span className="text-fg-3">{item.label}</span>
            <span
              className="block h-2 overflow-hidden rounded-full bg-surface-2"
              aria-hidden="true"
            >
              <span
                className="block h-full rounded-full bg-accent"
                style={{ width: `${width}%` }}
              />
            </span>
            <span className="font-mono tabular-nums text-fg-2">
              {formatChartValue(item.value)}
            </span>
          </li>
        )
      })}
    </ul>
  )
}

function InsightChartCard({ insight }: { insight: AdminPostHogEmbedInsight }) {
  const chart = insight.chart
  const chartReady = chart?.status === 'ok'
  const series = chart?.series ?? []
  const items = chart?.items ?? []
  const unavailableNote =
    chart?.status === 'unsupported_type'
      ? 'Chart unavailable: this insight type is metadata-only in the native view.'
      : chart?.status === 'not_fetched'
        ? 'Chart not loaded: this insight is beyond the per-dashboard native chart limit.'
        : 'Chart unavailable: safe numeric chart data could not be projected for this insight.'
  return (
    <div className="rounded-[var(--radius-md)] border border-line bg-surface p-3">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h5 className="truncate text-xs font-semibold text-fg">{insight.name}</h5>
          <p className="mt-0.5 font-mono text-[10px] text-fg-3">{insight.type}</p>
        </div>
        <span className="rounded-full border border-line px-2 py-0.5 text-[9px] uppercase tracking-wider text-fg-3">
          {chartReady ? 'Native chart' : 'Metadata only'}
        </span>
      </div>
      {chart && chart.status === 'ok' && chart.kind === 'metric' && typeof chart.value === 'number' ? (
        <div className="mt-2">
          <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Aggregate</p>
          <p className="mt-0.5 text-2xl font-bold tabular-nums text-fg">
            <span className="sr-only">{insight.name} metric value: </span>
            {formatChartValue(chart.value)}
          </p>
        </div>
      ) : chart && chart.status === 'ok' && chart.kind === 'series' && series.length > 0 ? (
        <div className="mt-2 grid gap-2">
          {series.map((item) => (
            <SeriesSparkline key={item.name} insightName={insight.name} series={item} />
          ))}
        </div>
      ) : chart && chart.status === 'ok' && chart.kind === 'bar' && items.length > 0 ? (
        <BarItemsChart insightName={insight.name} items={items} />
      ) : (
        <p className="mt-2 rounded border border-line bg-surface-2/40 px-2 py-1.5 text-[10px] leading-relaxed text-fg-3">
          {unavailableNote}
        </p>
      )}
      {chart?.status === 'ok' && chart.truncated && (
        <p className="mt-2 text-[9px] text-fg-3">Chart data was truncated to server bounds.</p>
      )}
    </div>
  )
}

function EmbedDashboardPanel({ dashboard }: { dashboard: AdminPostHogEmbedDashboard }) {
  return (
    <article className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h4 className="text-sm font-semibold text-fg">{dashboard.label}</h4>
          <p className="mt-1 text-[11px] leading-relaxed text-fg-3">
            {dashboard.description || `Allowlisted PostHog dashboard ${dashboard.dashboard_id}.`}
          </p>
        </div>
        <span className="rounded-full border border-line bg-bg px-2 py-0.5 font-mono text-[10px] text-fg-3">
          {dashboard.insight_count} insights
        </span>
      </div>

      <div className="mt-3 grid gap-2 sm:grid-cols-3">
        <div className="rounded border border-line bg-surface px-3 py-2">
          <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Name</p>
          <p className="mt-1 truncate text-xs text-fg">{dashboard.name}</p>
        </div>
        <div className="rounded border border-line bg-surface px-3 py-2">
          <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Updated</p>
          <p className="mt-1 text-xs text-fg">
            {dashboard.updated_at ? dashboard.updated_at.slice(0, 10) : 'Unavailable'}
          </p>
        </div>
        <div className="rounded border border-line bg-surface px-3 py-2">
          <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Rendering</p>
          <p className="mt-1 text-xs text-fg">Native panel + charts</p>
        </div>
      </div>

      {dashboard.insights.length > 0 && (
        <div className="mt-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h5 className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
              Native insight charts
            </h5>
            <span className="text-[10px] text-fg-3">Server-projected numeric aggregates</span>
          </div>
          <div className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
            {dashboard.insights.map((insight, index) => (
              <InsightChartCard
                key={`chart:${dashboard.key}:${insight.id ?? insight.short_id ?? index}`}
                insight={insight}
              />
            ))}
          </div>
          {dashboard.chart_insights_truncated && (
            <p className="mt-2 text-[10px] text-fg-3">
              Native charts are limited to the first {dashboard.chart_insights_limit} insights;
              remaining insights are descriptor-only.
            </p>
          )}
        </div>
      )}

      {dashboard.insights.length > 0 ? (
        <div className="mt-3 overflow-x-auto rounded border border-line bg-surface">
          <table className="min-w-full text-left text-[11px]">
            <caption className="sr-only">
              Native insight descriptors for {dashboard.label}
            </caption>
            <thead className="bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
              <tr>
                <th scope="col" className="px-3 py-2 font-semibold">Insight</th>
                <th scope="col" className="px-3 py-2 font-semibold">Type</th>
                <th scope="col" className="px-3 py-2 font-semibold">Last refresh</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {dashboard.insights.map((insight, index) => (
                <tr key={`${dashboard.key}:${insight.id ?? insight.short_id ?? index}`}>
                  <td className="px-3 py-1.5 text-fg-2">
                    {insight.name}
                    {insight.description && (
                      <p className="mt-0.5 text-[10px] text-fg-3">{insight.description}</p>
                    )}
                  </td>
                  <td className="px-3 py-1.5 font-mono text-[10px] text-fg-3">
                    {insight.type}
                  </td>
                  <td className="px-3 py-1.5 font-mono text-[10px] text-fg-3">
                    {insight.last_refresh
                      ? insight.last_refresh.slice(0, 10)
                      : insight.updated_at
                        ? insight.updated_at.slice(0, 10)
                        : 'Unknown'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {dashboard.insights_truncated && (
            <p className="border-t border-line px-3 py-2 text-[10px] text-fg-3">
              Showing the first {dashboard.insights.length} of {dashboard.total_insights}{' '}
              insight descriptors.
            </p>
          )}
        </div>
      ) : (
        <p className="mt-3 rounded border border-line bg-surface px-3 py-2 text-[11px] text-fg-3">
          No safe insight descriptors were returned for this dashboard. Use the authenticated
          PostHog link to inspect it.
        </p>
      )}

      {dashboard.posthog_url && (
        <div className="mt-3">
          <a
            href={dashboard.posthog_url}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center justify-center rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
          >
            Open {dashboard.label} in PostHog
          </a>
        </div>
      )}
    </article>
  )
}

export function PostHogEmbedsNotConfiguredNotice() {
  return (
    <div
      role="status"
      className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
    >
      <p className="font-semibold">Native PostHog dashboards are not configured</p>
      <p className="mt-1 leading-relaxed">
        The server-only dashboard allowlist is disabled, empty or invalid, or the server-side
        PostHog API key is missing. No dashboard request was sent. Public share links, embed
        tokens and iframes are not supported; configure allowlisted dashboard ids on the server
        to enable native projections.
      </p>
    </div>
  )
}

export default function AdminPostHogEmbeds({
  initialState,
}: {
  initialState?: AdminPostHogEmbedsInitialState
}) {
  const [status, setStatus] = useState<AdminPostHogEmbedsStatus>(
    initialState?.status ?? 'loading',
  )
  const [result, setResult] = useState<AdminPostHogEmbedsResponse | null>(
    initialState?.result ?? null,
  )
  const [error, setError] = useState<string | null>(initialState?.error ?? null)
  const requestGeneration = useRef(0)

  const load = useCallback(async () => {
    const generation = ++requestGeneration.current
    setStatus('loading')
    setError(null)
    try {
      const next = await apiClient.getAdminPostHogEmbeds()
      if (requestGeneration.current !== generation) return
      setResult(next)
      setStatus('ready')
    } catch (err) {
      if (requestGeneration.current !== generation) return
      setResult(null)
      if (isPostHogEmbedsNotConfiguredError(err)) {
        setStatus('not_configured')
        setError(null)
      } else {
        setStatus('error')
        setError(err instanceof Error ? err.message : 'Failed to load PostHog dashboards')
      }
    }
  }, [])

  useEffect(() => {
    if (initialState) return
    void load()
    return () => {
      requestGeneration.current += 1
    }
  }, [initialState, load])

  const loading = status === 'loading'

  return (
    <section
      aria-labelledby="posthog-embeds-heading"
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id="posthog-embeds-heading" className="text-sm font-semibold text-fg">
            PostHog dashboards (native)
          </h3>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Server-allowlisted dashboards projected into native panels, bounded numeric charts
            and tables for this admin view. Each panel links out to the authenticated PostHog
            project; no public share token, embed URL or iframe is used.
          </p>
        </div>
        <span
          className={
            status === 'ready'
              ? 'rounded-full border border-ok/30 bg-ok/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-ok'
              : 'rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn'
          }
        >
          {status === 'ready'
            ? 'Enabled'
            : status === 'not_configured'
              ? 'Not configured'
              : loading
                ? 'Loading'
                : 'Unavailable'}
        </span>
      </div>

      {status === 'not_configured' && <PostHogEmbedsNotConfiguredNotice />}

      {status === 'error' && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-err/30 bg-err/10 px-4 py-3 text-xs text-err"
        >
          <p className="font-semibold">Dashboard projection unavailable</p>
          <p className="mt-1 leading-relaxed">{error || 'Failed to load PostHog dashboards.'}</p>
          <button
            type="button"
            onClick={() => void load()}
            className="mt-2 rounded border border-line px-2.5 py-1 text-[11px] font-medium text-fg hover:bg-surface-2"
          >
            Retry
          </button>
        </div>
      )}

      {status === 'ready' && result && (
        <>
          <div className="mt-4 flex flex-wrap gap-2 text-[10px] text-fg-3">
            <span className="rounded-full border border-line px-2 py-0.5">
              {result.dashboard_count} allowlisted dashboards
            </span>
            <span className="rounded-full border border-line px-2 py-0.5">
              Native panels and charts
            </span>
            <span className="rounded-full border border-line px-2 py-0.5">
              No PII / no public share tokens
            </span>
          </div>
          {result.dashboards.length > 0 ? (
            <div className="mt-4 grid gap-4">
              {result.dashboards.map((dashboard) => (
                <EmbedDashboardPanel key={dashboard.key} dashboard={dashboard} />
              ))}
            </div>
          ) : (
            <div
              role="status"
              className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-4 py-3 text-xs text-fg-3"
            >
              No allowlisted dashboards are configured for this deployment.
            </div>
          )}
        </>
      )}

      <p className="mt-4 border-t border-line pt-3 text-[10px] leading-relaxed text-fg-3">
        Privacy guardrail: dashboard metadata, insight descriptors and bounded numeric chart
        aggregates are projected server-side with the server-only PostHog API key. Chart data
        uses generic series/item labels and validated ISO dates only; upstream labels, queries,
        filters and PII are dropped, and no share tokens, embed URLs or iframes are used. The
        browser receives no personal key, share token, embed URL, raw upstream body or PII, and
        the strict CSP has no frame-src exception.
      </p>
    </section>
  )
}
