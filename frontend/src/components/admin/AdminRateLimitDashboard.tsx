'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminRateLimitDashboardResponse,
  type AdminRateLimitReviewDecision,
  type AdminRateLimitReviewList,
  type AdminRateLimitWindow,
} from '@/lib/api-client'
import { formatDateTime, shortId } from './admin-format'

const BYOK_LABEL: Record<string, string> = {
  validate: 'Validate key',
  add_key: 'Add key',
  delete_key: 'Delete key',
}

const DECISION_LABEL: Record<AdminRateLimitReviewDecision, string> = {
  false_positive: 'Suspected false positive',
  expected: 'Expected limit',
}

const PRIVACY_NOTES = [
  'Raw IP addresses, tokens and user agents are never stored in these metrics or shown in this dashboard.',
  'Client identifiers are HMAC-SHA256 hashes keyed with a server secret and truncated to 12 hex characters before storage, aggregation and display.',
  'Route/bucket labels come from the API allowlist; raw paths and query strings are excluded and cardinality is capped.',
  'Top offender rows are suppressed while fewer than 5 distinct clients are observed in the selected window.',
  'Only server-validated canonical UUID request ids are stored for recent 429 drill-down; arbitrary client X-Request-ID values are replaced.',
  'Partial windows (failed metric writes) and limiter fail-open states are reported explicitly instead of showing zero-filled counts as healthy.',
  'Review decisions are advisory only and written to the append-only admin audit log; no limiter, counter or allowlist is mutated.',
]

function isMissingEndpoint(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)
  return /^HTTP 404\b/.test(message)
}

function isAbortError(error: unknown): boolean {
  if (error instanceof DOMException && error.name === 'AbortError') return true
  return error instanceof Error && error.name === 'AbortError'
}

function formatPercent(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return `${(value * 100).toFixed(1)}%`
}

function formatCount(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—'
  return String(value)
}

function isSafeLogUrl(value: string | null | undefined): value is string {
  if (!value) return false
  try {
    const parsed = new URL(value)
    return (
      (parsed.protocol === 'https:' || parsed.protocol === 'http:') &&
      !parsed.username &&
      !parsed.password
    )
  } catch {
    return false
  }
}

function currentBucketStart(window: AdminRateLimitWindow, nowMs: number = Date.now()): string {
  const seconds = window === 'minute' ? 60 : 3600
  const epochSeconds = Math.floor(nowMs / 1000)
  const startSeconds = Math.floor(epochSeconds / seconds) * seconds
  return new Date(startSeconds * 1000).toISOString()
}

export default function AdminRateLimitDashboard({ refreshKey = 0 }: { refreshKey?: number }) {
  const [window, setWindow] = useState<AdminRateLimitWindow>('minute')
  const [data, setData] = useState<AdminRateLimitDashboardResponse | null>(null)
  const [reviews, setReviews] = useState<AdminRateLimitReviewList | null>(null)
  const [loading, setLoading] = useState(true)
  const [reviewsLoading, setReviewsLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [reviewsError, setReviewsError] = useState<string | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)

  const [clientHash, setClientHash] = useState('')
  const [routeBucket, setRouteBucket] = useState('default:compile')
  const [reviewWindow, setReviewWindow] = useState<AdminRateLimitWindow>('minute')
  const [decision, setDecision] = useState<AdminRateLimitReviewDecision>('false_positive')
  const [reason, setReason] = useState('')
  const [confirm, setConfirm] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [formError, setFormError] = useState<string | null>(null)

  const dashboardSequence = useRef(0)
  const reviewsSequence = useRef(0)
  const dashboardAbort = useRef<AbortController | null>(null)
  const reviewsAbort = useRef<AbortController | null>(null)

  const loadDashboard = useCallback(async () => {
    const sequence = ++dashboardSequence.current
    dashboardAbort.current?.abort()
    const controller = new AbortController()
    dashboardAbort.current = controller
    setLoading(true)
    setError(null)
    // Never keep data from a previous window/request visible while a new load
    // is pending or after it fails: a failed window switch must not show the
    // old window's numbers as if they belonged to the new one.
    setData(null)
    setUnavailable(false)
    try {
      const dashboard = await apiClient.getAdminRateLimits(window, {
        signal: controller.signal,
      })
      if (sequence !== dashboardSequence.current) return
      setData(dashboard)
      setUnavailable(false)
    } catch (err) {
      if (sequence !== dashboardSequence.current || isAbortError(err)) return
      setData(null)
      if (isMissingEndpoint(err)) {
        setUnavailable(true)
        setError(null)
      } else {
        setError(err instanceof Error ? err.message : 'Rate-limit operations could not be loaded')
      }
    } finally {
      if (sequence === dashboardSequence.current) setLoading(false)
    }
  }, [window])

  const loadReviews = useCallback(async () => {
    const sequence = ++reviewsSequence.current
    reviewsAbort.current?.abort()
    const controller = new AbortController()
    reviewsAbort.current = controller
    setReviewsLoading(true)
    setReviewsError(null)
    try {
      const history = await apiClient.getAdminRateLimitReviews(
        { limit: 25 },
        { signal: controller.signal },
      )
      if (sequence !== reviewsSequence.current) return
      setReviews(history)
    } catch (err) {
      if (sequence !== reviewsSequence.current || isAbortError(err)) return
      setReviewsError(
        err instanceof Error ? err.message : 'Review history could not be loaded',
      )
    } finally {
      if (sequence === reviewsSequence.current) setReviewsLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadDashboard()
  }, [loadDashboard, refreshKey])

  useEffect(() => {
    void loadReviews()
  }, [loadReviews, refreshKey])

  useEffect(
    () => () => {
      dashboardAbort.current?.abort()
      reviewsAbort.current?.abort()
    },
    [],
  )

  const refresh = () => {
    void loadDashboard()
    void loadReviews()
  }

  const submitReview = async () => {
    const cleanedHash = clientHash.trim().toLowerCase()
    const cleanedReason = reason.trim()
    if (!/^[0-9a-f]{12}$/.test(cleanedHash)) {
      setFormError('Enter the 12-character hashed client id shown in the dashboard')
      return
    }
    if (cleanedReason.length < 3) {
      setFormError('Enter a reason of at least 3 characters')
      return
    }
    if (!confirm) {
      setFormError('Tick the confirmation box to record this advisory review decision')
      return
    }
    setSubmitting(true)
    setFormError(null)
    setNotice(null)
    try {
      const bucketStart =
        data && data.window === reviewWindow ? data.bucket_start : currentBucketStart(reviewWindow)
      const result = await apiClient.createAdminRateLimitReview({
        client_hash: cleanedHash,
        route_bucket: routeBucket,
        window: reviewWindow,
        bucket_start: bucketStart,
        decision,
        reason: cleanedReason,
        confirm: true,
      })
      setNotice(
        `Review recorded as ${DECISION_LABEL[result.decision ?? decision].toLowerCase()}. Advisory only: limiter counters and allowlists were not changed.`,
      )
      setReason('')
      setConfirm(false)
      await loadReviews()
    } catch (err) {
      setFormError(err instanceof Error ? err.message : 'Review decision could not be recorded')
    } finally {
      setSubmitting(false)
    }
  }

  if (unavailable) return null

  const isUnavailable = data?.status === 'unavailable' || data?.fail_open === true
  const isPartial = !isUnavailable && (data?.status === 'partial' || data?.partial === true)
  const totals = data?.totals ?? null
  const routeOptions = data?.allowed_route_buckets ?? []

  return (
    <section
      id="admin-rate-limit-dashboard"
      aria-labelledby="admin-rate-limit-heading"
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id="admin-rate-limit-heading" className="text-lg font-semibold text-fg">
            Rate-limit operations
          </h2>
          <p className="mt-1 text-xs text-fg-3">
            Aggregated 429 rate by route/bucket, top hashed client ids, BYOK operation limits and
            advisory false-positive review. Raw IP addresses, tokens and user agents never appear
            here.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            <span className="mb-1 block">Window</span>
            <select
              aria-label="Rate-limit aggregation window"
              value={window}
              onChange={(event) => {
                const next = event.target.value as AdminRateLimitWindow
                setWindow(next)
                setReviewWindow(next)
              }}
              className="block min-h-[38px] rounded border border-line bg-bg px-3 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
            >
              <option value="minute">Per minute</option>
              <option value="hour">Per hour</option>
            </select>
          </label>
          <button
            type="button"
            onClick={refresh}
            disabled={loading}
            className="self-end rounded-[var(--radius-md)] border border-line px-3 py-2 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-60"
          >
            {loading ? 'Refreshing…' : 'Refresh rate limits'}
          </button>
          {data && (
            <span
              className={`self-end rounded-full border px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider ${
                isUnavailable
                  ? 'border-warn/30 bg-warn/10 text-warn'
                  : isPartial
                    ? 'border-warn/30 bg-warn/10 text-warn'
                    : 'border-ok/30 bg-ok/10 text-ok'
              }`}
            >
              {isUnavailable
                ? 'unavailable · fail-open'
                : isPartial
                  ? 'partial · metrics gap'
                  : data.status}
            </span>
          )}
        </div>
      </div>

      {loading && !data && (
        <p role="status" className="mt-4 text-xs text-fg-3">
          Loading rate-limit metrics…
        </p>
      )}
      {error && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          {error}
        </div>
      )}

      {isUnavailable && data && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-3 text-xs text-warn"
        >
          <p className="font-semibold">Rate-limit metrics unavailable — limiter is fail-open</p>
          <p className="mt-1">
            {data.detail ??
              'Redis could not be read for this window. Rate limiting remains fail-open while telemetry is unavailable.'}{' '}
            Totals, route rates and observed BYOK counts are withheld and are not zero-filled.
          </p>
          {data.degrade_reason && (
            <p className="mt-1 font-mono text-[10px] text-fg-3">
              reason: {data.degrade_reason}
            </p>
          )}
        </div>
      )}

      {isPartial && data && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-3 text-xs text-warn"
        >
          <p className="font-semibold">Rate-limit metrics partial — counts may be incomplete</p>
          <p className="mt-1">
            {data.detail ??
              'Metric writes failed during part of this window, so counts are incomplete rather than silently healthy.'}
          </p>
          {data.gap?.reason && (
            <p className="mt-1 font-mono text-[10px] text-fg-3">gap: {data.gap.reason}</p>
          )}
        </div>
      )}

      {notice && (
        <p className="mt-4 rounded-[var(--radius-md)] bg-ok/10 px-3 py-2 text-xs text-ok ring-1 ring-ok/20">
          {notice}
        </p>
      )}

      {data && (
        <p className="mt-3 text-[10px] text-fg-3">
          {data.window === 'minute' ? 'Minute' : 'Hour'} bucket{' '}
          {formatDateTime(data.bucket_start)} → {formatDateTime(data.bucket_end)} · generated{' '}
          {formatDateTime(data.generated_at)} · freshness{' '}
          {data.freshness.available ? `${data.freshness.age_seconds}s old` : 'unavailable'}
        </p>
      )}

      {data && !isUnavailable && totals && (
        <div className="mt-4 grid grid-cols-2 gap-2 sm:grid-cols-4">
          <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2">
            <p className="text-[10px] uppercase tracking-wider text-fg-3">Allowed</p>
            <p className="font-semibold tabular-nums text-fg">{formatCount(totals.allowed)}</p>
          </div>
          <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2">
            <p className="text-[10px] uppercase tracking-wider text-fg-3">429 blocked</p>
            <p className="font-semibold tabular-nums text-err">{formatCount(totals.blocked)}</p>
          </div>
          <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2">
            <p className="text-[10px] uppercase tracking-wider text-fg-3">Total</p>
            <p className="font-semibold tabular-nums text-fg">{formatCount(totals.total)}</p>
          </div>
          <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2">
            <p className="text-[10px] uppercase tracking-wider text-fg-3">429 rate</p>
            <p className="font-semibold tabular-nums text-fg">{formatPercent(totals.rate_429)}</p>
          </div>
        </div>
      )}

      {data && !isUnavailable && (
        <div className="mt-4 grid gap-4 lg:grid-cols-[1.35fr_1fr]">
          <div className="overflow-hidden rounded-[var(--radius-lg)] border border-line">
            <div className="border-b border-line bg-surface-2/60 px-3 py-2">
              <h3 className="text-sm font-semibold text-fg">429 rate by route / bucket</h3>
              <p className="text-[11px] text-fg-3">
                Bounded route/bucket labels only; no raw paths or query strings.
              </p>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="bg-surface-2 text-fg-3">
                  <tr>
                    <th className="px-3 py-2 font-medium">Route / bucket</th>
                    <th className="px-3 py-2 font-medium">Category</th>
                    <th className="px-3 py-2 font-medium">Allowed</th>
                    <th className="px-3 py-2 font-medium">429</th>
                    <th className="px-3 py-2 font-medium">Total</th>
                    <th className="px-3 py-2 font-medium">429 rate</th>
                    <th className="px-3 py-2 font-medium" />
                  </tr>
                </thead>
                <tbody>
                  {data.by_route.map((row) => (
                    <tr key={row.route_bucket} className="border-t border-line">
                      <td className="px-3 py-2 font-mono text-[11px] text-fg">{row.route_bucket}</td>
                      <td className="px-3 py-2 text-fg-3">{row.category}</td>
                      <td className="px-3 py-2 tabular-nums text-fg-2">{row.allowed}</td>
                      <td className="px-3 py-2 tabular-nums text-err">{row.blocked}</td>
                      <td className="px-3 py-2 tabular-nums text-fg-2">{row.total}</td>
                      <td className="px-3 py-2 tabular-nums text-fg">{formatPercent(row.rate_429)}</td>
                      <td className="px-3 py-2">
                        <button
                          type="button"
                          onClick={() => setRouteBucket(row.route_bucket)}
                          className="rounded border border-line px-2 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2"
                        >
                          Review bucket
                        </button>
                      </td>
                    </tr>
                  ))}
                  {data.by_route.length === 0 && (
                    <tr>
                      <td colSpan={7} className="px-3 py-5 text-center text-fg-3">
                        No rate-limit outcomes in this window.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>

          <div className="rounded-[var(--radius-lg)] border border-line p-3">
            <h3 className="text-sm font-semibold text-fg">Top hashed client ids</h3>
            <p className="mt-1 text-[11px] text-fg-3">
              HMAC-SHA256 keyed with a server secret and truncated to 12 hex characters; raw IPs,
              tokens and user agents are never stored.
            </p>
            {data.suppression.applied ? (
              <p className="mt-3 rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2 text-xs text-fg-3">
                Top clients suppressed: {data.suppression.distinct_clients ?? 0} distinct client(s)
                observed (minimum cohort size {data.suppression.minimum_cohort_size}). Small cohorts
                stay aggregated.
              </p>
            ) : data.top_clients.length > 0 ? (
              <div className="mt-3 overflow-x-auto">
                <table className="w-full text-left text-xs">
                  <thead className="bg-surface-2 text-fg-3">
                    <tr>
                      <th className="px-2 py-1.5 font-medium">Client hash</th>
                      <th className="px-2 py-1.5 font-medium">429</th>
                      <th className="px-2 py-1.5 font-medium">Allowed</th>
                      <th className="px-2 py-1.5 font-medium">Total</th>
                      <th className="px-2 py-1.5 font-medium" />
                    </tr>
                  </thead>
                  <tbody>
                    {data.top_clients.map((row) => (
                      <tr key={row.client_hash} className="border-t border-line">
                        <td className="px-2 py-1.5 font-mono text-[10px] text-fg">
                          {row.client_hash}
                        </td>
                        <td className="px-2 py-1.5 tabular-nums text-err">{row.blocked}</td>
                        <td className="px-2 py-1.5 tabular-nums text-fg-2">{row.allowed}</td>
                        <td className="px-2 py-1.5 tabular-nums text-fg-2">{row.total}</td>
                        <td className="px-2 py-1.5">
                          <button
                            type="button"
                            onClick={() => setClientHash(row.client_hash)}
                            className="rounded border border-line px-2 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2"
                          >
                            Review
                          </button>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <p className="mt-3 rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2 text-xs text-fg-3">
                No 429 offenders in this window.
              </p>
            )}
          </div>
        </div>
      )}

      {data && !isUnavailable && (
        <div className="mt-4 grid gap-4 lg:grid-cols-[1fr_1fr]">
          <div className="rounded-[var(--radius-lg)] border border-line p-3">
            <h3 className="text-sm font-semibold text-fg">BYOK operation limits</h3>
            <p className="mt-1 text-[11px] text-fg-3">
              Configured operation budgets and observed outcome counts for this window.
            </p>
            <div className="mt-3 overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="bg-surface-2 text-fg-3">
                  <tr>
                    <th className="px-2 py-1.5 font-medium">Operation</th>
                    <th className="px-2 py-1.5 font-medium">Configured limit</th>
                    <th className="px-2 py-1.5 font-medium">Allowed</th>
                    <th className="px-2 py-1.5 font-medium">429</th>
                    <th className="px-2 py-1.5 font-medium">429 rate</th>
                  </tr>
                </thead>
                <tbody>
                  {Object.entries(data.byok.configured).map(([operation, config]) => {
                    const observed = data.byok.observed?.[operation]
                    return (
                      <tr key={operation} className="border-t border-line">
                        <td className="px-2 py-1.5 text-fg">
                          {BYOK_LABEL[operation] ?? operation}
                          <span className="ml-1 font-mono text-[10px] text-fg-3">
                            {config.route_bucket}
                          </span>
                        </td>
                        <td className="px-2 py-1.5 text-fg-2">
                          {config.calls} / {config.window_seconds}s
                        </td>
                        <td className="px-2 py-1.5 tabular-nums text-fg-2">
                          {data.byok.observed_available && observed
                            ? observed.allowed
                            : 'unavailable'}
                        </td>
                        <td className="px-2 py-1.5 tabular-nums text-err">
                          {data.byok.observed_available && observed
                            ? observed.blocked
                            : 'unavailable'}
                        </td>
                        <td className="px-2 py-1.5 tabular-nums text-fg">
                          {data.byok.observed_available && observed
                            ? formatPercent(observed.rate_429)
                            : 'unavailable'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            {!data.byok.observed_available && (
              <p className="mt-2 text-[11px] text-warn">
                Observed BYOK metrics are unavailable and are not zero-filled.
              </p>
            )}
          </div>

          <div className="rounded-[var(--radius-lg)] border border-line p-3">
            <h3 className="text-sm font-semibold text-fg">Recent 429 request IDs</h3>
            <p className="mt-1 text-[11px] text-fg-3">
              Server-validated UUID request IDs only for drill-down to logs by request ID.
            </p>
            {!data.log_links.available && (
              <p className="mt-2 rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2 text-[11px] text-fg-3">
                Log links unavailable
                {data.log_links.detail ? ` · ${data.log_links.detail}` : ''}. No log URL is
                fabricated.
              </p>
            )}
            {isUnavailable ? (
              <p className="mt-3 text-xs text-fg-3">Recent request IDs unavailable.</p>
            ) : data.recent_429.length === 0 ? (
              <p className="mt-3 rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2 text-xs text-fg-3">
                No 429 responses in this window.
              </p>
            ) : (
              <ul className="mt-2 space-y-1">
                {data.recent_429.map((entry) => (
                  <li
                    key={entry.request_id}
                    className="flex flex-wrap items-center justify-between gap-2 rounded border border-line px-2 py-1.5 text-[11px]"
                  >
                    <span className="font-mono text-fg-2">{entry.request_id}</span>
                    {isSafeLogUrl(entry.log_url) ? (
                      <a
                        href={entry.log_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="font-medium text-accent-strong hover:underline"
                      >
                        Open log ↗
                      </a>
                    ) : (
                      <span className="text-fg-3">log link unavailable</span>
                    )}
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}

      <div className="mt-4 rounded-[var(--radius-lg)] border border-line p-3">
        <h3 className="text-sm font-semibold text-fg">Review suspected false positives</h3>
        <p className="mt-1 text-[11px] text-fg-3">
          Advisory review only. Decisions are recorded in the append-only admin audit log and never
          change limiter counters, configuration or allowlists. A reason and explicit confirmation
          are required.
        </p>
        <div className="mt-3 grid gap-2 md:grid-cols-2 xl:grid-cols-4">
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            <span className="mb-1 block">Hashed client id</span>
            <input
              aria-label="Hashed client id"
              value={clientHash}
              onChange={(event) => setClientHash(event.target.value)}
              maxLength={12}
              placeholder="12 hex characters"
              className="block w-full rounded border border-line bg-bg px-3 py-2 font-mono text-xs font-normal normal-case tracking-normal text-fg"
            />
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            <span className="mb-1 block">Route / bucket</span>
            <select
              aria-label="Route bucket under review"
              value={routeBucket}
              onChange={(event) => setRouteBucket(event.target.value)}
              className="block w-full rounded border border-line bg-bg px-3 py-2 text-xs font-normal normal-case tracking-normal text-fg"
            >
              {routeOptions.map((option) => (
                <option key={option} value={option}>
                  {option}
                </option>
              ))}
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            <span className="mb-1 block">Window</span>
            <select
              aria-label="Review aggregation window"
              value={reviewWindow}
              onChange={(event) => setReviewWindow(event.target.value as AdminRateLimitWindow)}
              className="block w-full rounded border border-line bg-bg px-3 py-2 text-xs font-normal normal-case tracking-normal text-fg"
            >
              <option value="minute">Per minute</option>
              <option value="hour">Per hour</option>
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            <span className="mb-1 block">Decision</span>
            <select
              aria-label="Review decision"
              value={decision}
              onChange={(event) =>
                setDecision(event.target.value as AdminRateLimitReviewDecision)
              }
              className="block w-full rounded border border-line bg-bg px-3 py-2 text-xs font-normal normal-case tracking-normal text-fg"
            >
              <option value="false_positive">Suspected false positive</option>
              <option value="expected">Expected limit</option>
            </select>
          </label>
        </div>
        <div className="mt-2 grid gap-2 md:grid-cols-[1fr_auto]">
          <div className="grid gap-2">
            <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
              <span className="mb-1 block">Reason</span>
              <input
                aria-label="Reason for the rate-limit review decision"
                value={reason}
                onChange={(event) => setReason(event.target.value)}
                minLength={3}
                maxLength={500}
                placeholder="Reason (required for every review decision)"
                className="block w-full rounded border border-line bg-bg px-3 py-2 text-xs font-normal normal-case tracking-normal text-fg"
              />
            </label>
            <label className="flex items-center gap-2 text-xs text-fg-2">
              <input
                type="checkbox"
                checked={confirm}
                onChange={(event) => setConfirm(event.target.checked)}
                className="h-4 w-4 rounded border-line"
              />
              I confirm this review decision is advisory only and does not change rate limits or
              allowlists.
            </label>
          </div>
          <button
            type="button"
            onClick={() => void submitReview()}
            disabled={submitting}
            className="self-start rounded-[var(--radius-md)] bg-accent px-3 py-2 text-xs font-semibold text-accent-fg disabled:opacity-60 md:self-end"
          >
            {submitting ? 'Recording…' : 'Record review decision'}
          </button>
        </div>
        {formError && (
          <p role="alert" className="mt-2 rounded-[var(--radius-md)] bg-err/10 px-3 py-2 text-xs text-err">
            {formError}
          </p>
        )}
      </div>

      <div className="mt-4 rounded-[var(--radius-lg)] border border-line p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-fg">Review decision history</h3>
          <span className="text-[10px] text-fg-3">
            {reviews?.total ?? 0} audited decision(s) · advisory only
          </span>
        </div>
        {reviewsError && (
          <p role="alert" className="mt-2 rounded-[var(--radius-md)] bg-warn/10 px-3 py-2 text-xs text-warn">
            {reviewsError}
          </p>
        )}
        {reviewsLoading && !reviews && !reviewsError && (
          <p role="status" className="mt-2 text-xs text-fg-3">
            Loading review decision history…
          </p>
        )}
        {reviews && reviews.items.length > 0 ? (
          <div className="mt-2 overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="bg-surface-2 text-fg-3">
                <tr>
                  <th className="px-2 py-1.5 font-medium">Time</th>
                  <th className="px-2 py-1.5 font-medium">Actor</th>
                  <th className="px-2 py-1.5 font-medium">Client hash</th>
                  <th className="px-2 py-1.5 font-medium">Route / bucket</th>
                  <th className="px-2 py-1.5 font-medium">Window</th>
                  <th className="px-2 py-1.5 font-medium">Bucket start</th>
                  <th className="px-2 py-1.5 font-medium">Observed</th>
                  <th className="px-2 py-1.5 font-medium">Decision</th>
                  <th className="px-2 py-1.5 font-medium">Reason</th>
                  <th className="px-2 py-1.5 font-medium">Request ID</th>
                </tr>
              </thead>
              <tbody>
                {reviews.items.map((item) => (
                  <tr key={item.id} className="border-t border-line">
                    <td className="px-2 py-1.5 text-fg-3">{formatDateTime(item.created_at)}</td>
                    <td className="px-2 py-1.5 font-mono text-[10px] text-fg-3">
                      {shortId(item.actor_user_id)}
                    </td>
                    <td className="px-2 py-1.5 font-mono text-[10px] text-fg">
                      {item.client_hash ?? item.target_id ?? '—'}
                    </td>
                    <td className="px-2 py-1.5 font-mono text-[10px] text-fg-2">
                      {item.route_bucket ?? '—'}
                    </td>
                    <td className="px-2 py-1.5 text-fg-3">{item.window ?? '—'}</td>
                    <td className="px-2 py-1.5 text-fg-3">
                      {item.bucket_start ? formatDateTime(item.bucket_start) : '—'}
                    </td>
                    <td className="px-2 py-1.5 text-fg-3">
                      {item.observed ? 'observed' : 'not observed'}
                    </td>
                    <td className="px-2 py-1.5 text-fg-2">
                      {item.decision
                        ? DECISION_LABEL[item.decision]
                        : '—'}
                    </td>
                    <td className="px-2 py-1.5 text-fg-2">{item.reason ?? '—'}</td>
                    <td className="px-2 py-1.5 font-mono text-[10px] text-fg-3">
                      {item.request_id ?? '—'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : !reviewsError && !reviewsLoading ? (
          <p className="mt-2 text-xs text-fg-3">No review decisions recorded yet.</p>
        ) : null}
      </div>

      <div className="mt-4 border-t border-line pt-3">
        <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
          Privacy &amp; safety notes
        </p>
        <ul className="mt-1 list-disc space-y-1 pl-4 text-[11px] text-fg-3">
          {PRIVACY_NOTES.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      </div>
    </section>
  )
}
