'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminSyntheticCheck,
  type AdminSyntheticCheckStatus,
  type AdminSyntheticChecksResponse,
} from '@/lib/api-client'
import { formatDateTime, formatNumber } from './admin-format'

export interface AdminSyntheticChecksProps {
  /** Testable override; production loads GET /admin/synthetic-checks. */
  dataOverride?: AdminSyntheticChecksResponse | null
  /** Testable override for the explicit error state (including HTTP 404). */
  errorOverride?: string | null
}

const STATUS_COPY: Record<
  AdminSyntheticCheckStatus,
  { label: string; tone: string }
> = {
  passed: { label: 'Passed', tone: 'border-ok/30 bg-ok/10 text-ok' },
  failed: { label: 'Failed', tone: 'border-err/30 bg-err/10 text-err' },
  skipped: { label: 'Skipped', tone: 'border-line bg-surface-2 text-fg-3' },
  never_run: {
    label: 'Never run',
    tone: 'border-warn/30 bg-warn/10 text-warn',
  },
}

function formatAge(seconds: number | null): string {
  if (seconds == null || !Number.isFinite(seconds)) return '—'
  if (seconds < 60) return `${Math.max(0, Math.round(seconds))}s ago`
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`
  return `${Math.round(seconds / 86400)}d ago`
}

function formatLatency(ms: number | null): string {
  if (ms == null || !Number.isFinite(ms)) return '—'
  return ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${Math.round(ms)}ms`
}

function Metric({
  label,
  value,
  detail,
  tone,
}: {
  label: string
  value: string
  detail?: string
  tone?: string
}) {
  return (
    <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
      <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">
        {label}
      </p>
      <p className={`mt-1 text-xl font-semibold ${tone ?? 'text-fg'}`}>
        {value}
      </p>
      {detail && <p className="mt-0.5 text-[10px] text-fg-3">{detail}</p>}
    </div>
  )
}

function CheckCard({ check }: { check: AdminSyntheticCheck }) {
  const status = STATUS_COPY[check.status] ?? STATUS_COPY.never_run
  return (
    <article className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-4">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h4 className="text-sm font-semibold text-fg">{check.label}</h4>
          <code className="mt-0.5 block truncate text-[10px] text-fg-3">
            {check.check_key}
          </code>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <span
            className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${status.tone}`}
          >
            {status.label}
          </span>
          {check.missing && (
            <span className="rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-warn">
              Missing
            </span>
          )}
          {check.stale && (
            <span className="rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-warn">
              Stale
            </span>
          )}
        </div>
      </div>

      <dl className="mt-3 grid gap-2 text-[11px] sm:grid-cols-2 lg:grid-cols-4">
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Last run</dt>
          <dd className="mt-0.5 text-fg-2">
            {check.last_run_at ? formatDateTime(check.last_run_at) : 'Never'}
          </dd>
        </div>
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Age</dt>
          <dd className="mt-0.5 text-fg-2">{formatAge(check.age_seconds)}</dd>
        </div>
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Latency</dt>
          <dd className="mt-0.5 tabular-nums text-fg-2">
            {formatLatency(check.latency_ms)}
          </dd>
        </div>
        <div>
          <dt className="text-[10px] uppercase tracking-wider text-fg-3">Run key</dt>
          <dd className="mt-0.5 truncate font-mono text-fg-3">
            {check.run_key ?? '—'}
          </dd>
        </div>
      </dl>

      {(check.failure_code || check.failure_summary) && (
        <div
          role="note"
          className="mt-3 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-[11px] text-err"
        >
          {check.failure_code && (
            <p className="font-mono font-semibold">{check.failure_code}</p>
          )}
          {check.failure_summary && (
            <p className="mt-1 break-words leading-relaxed">
              {check.failure_summary}
            </p>
          )}
        </div>
      )}

      {check.runbook_url && (
        <a
          href={check.runbook_url}
          target="_blank"
          rel="noreferrer"
          className="mt-3 inline-flex text-[11px] font-medium text-accent hover:underline"
        >
          Open runbook
        </a>
      )}
    </article>
  )
}

function CheckGroup({
  title,
  subtitle,
  checks,
}: {
  title: string
  subtitle: string
  checks: AdminSyntheticCheck[]
}) {
  return (
    <section aria-label={title}>
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-semibold text-fg">{title}</h3>
        <span className="text-[10px] text-fg-3">{subtitle}</span>
      </div>
      {checks.length === 0 ? (
        <p className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-3 text-xs text-fg-3">
          No {title.toLowerCase()} checks are in the server catalog.
        </p>
      ) : (
        <div className="grid gap-3 xl:grid-cols-2">
          {checks.map(check => (
            <CheckCard key={check.check_key} check={check} />
          ))}
        </div>
      )}
    </section>
  )
}

export default function AdminSyntheticChecks({
  dataOverride,
  errorOverride,
}: AdminSyntheticChecksProps) {
  const [data, setData] = useState<AdminSyntheticChecksResponse | null>(
    dataOverride ?? null,
  )
  const [loading, setLoading] = useState(dataOverride === undefined)
  const [error, setError] = useState<string | null>(errorOverride ?? null)
  const requestId = useRef(0)

  const load = useCallback(async () => {
    const id = ++requestId.current
    setLoading(true)
    setError(null)
    try {
      const next = await apiClient.getAdminSyntheticChecks()
      if (requestId.current === id) setData(next)
    } catch (err) {
      if (requestId.current === id) {
        // Never hide a 404 or other failure: the operator must see that the
        // synthetic-check status endpoint is explicitly unavailable.
        setError(
          err instanceof Error
            ? err.message
            : 'Failed to load synthetic check status.',
        )
        setData(null)
      }
    } finally {
      if (requestId.current === id) setLoading(false)
    }
  }, [])

  useEffect(() => {
    if (dataOverride !== undefined || errorOverride !== undefined) return
    void load()
    return () => {
      requestId.current += 1
    }
  }, [dataOverride, errorOverride, load])

  const viewData = dataOverride !== undefined ? dataOverride : data
  const viewError =
    errorOverride !== undefined
      ? errorOverride
      : viewData
        ? null
        : error
  const summary = viewData?.summary
  const requiredChecks = (viewData?.checks ?? []).filter(check => check.required)
  const optionalChecks = (viewData?.checks ?? []).filter(check => !check.required)
  const noRunsRecorded =
    Boolean(viewData) &&
    viewData!.checks.length > 0 &&
    viewData!.checks.every(check => check.missing)
  const noCatalogEntries = Boolean(viewData) && viewData!.checks.length === 0

  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-line px-5 py-4">
        <div>
          <h3 className="text-sm font-semibold text-fg">
            Synthetic production checks
          </h3>
          <p className="mt-1 max-w-3xl text-[11px] leading-relaxed text-fg-3">
            Last results from the signed production launch smoke. Only
            allowlisted check metadata, timing and sanitized failure summaries
            are stored; endpoint URLs, request bodies, headers, cookies and
            credentials are never shown.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {viewData && (
            <span className="text-[10px] text-fg-3">
              {viewData.environment} · stale after{' '}
              {formatNumber(viewData.policy.stale_after_seconds)}s
            </span>
          )}
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading || dataOverride !== undefined || errorOverride !== undefined}
            className="rounded border border-line px-2.5 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
          >
            Refresh
          </button>
        </div>
      </div>

      {viewError && (
        <div
          role="alert"
          className="mx-5 mt-4 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err"
        >
          <p className="font-semibold">Synthetic check status is unavailable.</p>
          <p className="mt-0.5 break-words">{viewError}</p>
        </div>
      )}

      {loading && !viewData && !viewError && (
        <p role="status" className="px-5 py-4 text-xs text-fg-3">
          Loading synthetic check status…
        </p>
      )}

      {viewData && summary && (
        <div className="space-y-5 px-5 py-4">
          <div className="flex flex-wrap items-center gap-2">
            <span
              className={`rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${
                summary.healthy
                  ? 'border-ok/30 bg-ok/10 text-ok'
                  : 'border-err/30 bg-err/10 text-err'
              }`}
            >
              {summary.status}
            </span>
            <span className="text-[10px] text-fg-3">
              {formatNumber(summary.expected)} expected ·{' '}
              {formatNumber(summary.required)} required ·{' '}
              {formatNumber(summary.optional)} optional · generated{' '}
              {formatDateTime(viewData.generated_at)}
            </span>
          </div>

          {noCatalogEntries && (
            <p
              role="status"
              className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
            >
              No expected synthetic checks are available in the server catalog.
            </p>
          )}

          {noRunsRecorded && (
            <p
              role="status"
              className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
            >
              No synthetic check runs have been recorded yet. Every expected
              check is explicitly listed below as never run / missing.
            </p>
          )}

          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
            <Metric
              label="Passed"
              value={formatNumber(summary.passed)}
              detail={`${formatNumber(summary.required_passed)} required`}
              tone="text-ok"
            />
            <Metric
              label="Failed"
              value={formatNumber(summary.failed)}
              detail={`${formatNumber(summary.required_failed)} required`}
              tone={summary.failed > 0 ? 'text-err' : undefined}
            />
            <Metric
              label="Missing"
              value={formatNumber(summary.missing)}
              detail={`${formatNumber(summary.required_missing)} required never run`}
              tone={summary.missing > 0 ? 'text-warn' : undefined}
            />
            <Metric
              label="Stale"
              value={formatNumber(summary.stale)}
              detail={`stale after ${formatNumber(viewData.policy.stale_after_seconds)}s`}
              tone={summary.stale > 0 ? 'text-warn' : undefined}
            />
            <Metric
              label="Skipped"
              value={formatNumber(summary.skipped)}
              detail="Optional checks not enabled"
            />
          </div>

          <CheckGroup
            title="Required checks"
            subtitle={`${requiredChecks.length} server-expected probes`}
            checks={requiredChecks}
          />
          <CheckGroup
            title="Optional checks"
            subtitle={`${optionalChecks.length} opt-in probes`}
            checks={optionalChecks}
          />

          <section aria-label="Recent synthetic check history">
            <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
              <h3 className="text-sm font-semibold text-fg">Recent history</h3>
              <span className="text-[10px] text-fg-3">
                Last {formatNumber(viewData.policy.history_limit)} checks
              </span>
            </div>
            {viewData.recent_history.length === 0 ? (
              <p className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-3 text-xs text-fg-3">
                No recent check history is recorded yet.
              </p>
            ) : (
              <div className="overflow-x-auto rounded-[var(--radius-md)] border border-line">
                <table className="min-w-full text-left text-[11px]">
                  <thead className="bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                    <tr>
                      <th className="px-3 py-2 font-semibold">Observed</th>
                      <th className="px-3 py-2 font-semibold">Check</th>
                      <th className="px-3 py-2 font-semibold">Status</th>
                      <th className="px-3 py-2 font-semibold">Latency</th>
                      <th className="px-3 py-2 font-semibold">Run key</th>
                      <th className="px-3 py-2 font-semibold">Failure</th>
                    </tr>
                  </thead>
                  <tbody>
                    {viewData.recent_history.map(item => {
                      const copy = STATUS_COPY[item.status] ?? STATUS_COPY.skipped
                      return (
                        <tr
                          key={`${item.run_key}-${item.check_key}-${item.observed_at}`}
                          className="border-t border-line"
                        >
                          <td className="whitespace-nowrap px-3 py-2 text-fg-2">
                            {formatDateTime(item.observed_at)}
                          </td>
                          <td className="px-3 py-2 font-mono text-fg-2">
                            {item.check_key}
                          </td>
                          <td className="px-3 py-2">
                            <span
                              className={`rounded-full border px-1.5 py-0.5 text-[10px] font-semibold uppercase ${copy.tone}`}
                            >
                              {copy.label}
                            </span>
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 tabular-nums text-fg-2">
                            {formatLatency(item.latency_ms)}
                          </td>
                          <td className="px-3 py-2 font-mono text-fg-3">
                            {item.run_key}
                          </td>
                          <td className="px-3 py-2 text-fg-2">
                            {item.failure_code
                              ? `${item.failure_code}${item.failure_summary ? ` — ${item.failure_summary}` : ''}`
                              : '—'}
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </div>
      )}
    </section>
  )
}
