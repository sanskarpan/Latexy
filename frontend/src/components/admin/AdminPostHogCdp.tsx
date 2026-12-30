'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminPostHogCdpDestination,
  type AdminPostHogCdpStatus,
} from '@/lib/api-client'

export type AdminPostHogCdpPanelStatus =
  | 'idle'
  | 'loading'
  | 'ready'
  | 'not_configured'
  | 'error'

export interface AdminPostHogCdpInitialState {
  status: AdminPostHogCdpPanelStatus
  result?: AdminPostHogCdpStatus | null
  error?: string | null
}

export function isPostHogCdpNotConfiguredError(error: unknown): boolean {
  if (error && typeof error === 'object') {
    const candidate = error as { code?: unknown; status?: unknown; detail?: unknown }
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

function formatAge(seconds: number | null): string {
  if (seconds == null) return '—'
  if (seconds < 60) return `${seconds}s`
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m`
  return `${Math.floor(seconds / 3600)}h`
}

function DestinationRow({ destination }: { destination: AdminPostHogCdpDestination }) {
  const delivery = destination.delivery
  return (
    <tr>
      <td className="px-3 py-2 align-top">
        <p className="font-medium text-fg">{destination.name}</p>
        <p className="mt-0.5 font-mono text-[10px] text-fg-3">{destination.id}</p>
      </td>
      <td className="px-3 py-2 align-top font-mono text-[10px] text-fg-3">
        {destination.type}
      </td>
      <td className="px-3 py-2 align-top text-fg-2">
        {destination.enabled ? 'Enabled' : 'Disabled'}
      </td>
      <td className="px-3 py-2 align-top">
        <span
          className={
            destination.approved
              ? 'rounded-full border border-ok/30 bg-ok/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-ok'
              : 'rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-warn'
          }
        >
          {destination.approved ? 'Approved' : 'Unapproved'}
        </span>
      </td>
      <td className="px-3 py-2 align-top text-fg-3">
        {delivery.status === 'ok' ? (
          <span>
            {delivery.points} points · total {delivery.total ?? 'unknown'}
          </span>
        ) : (
          <span>Unknown</span>
        )}
      </td>
      <td className="px-3 py-2 align-top font-mono text-[10px] text-fg-3">
        {destination.updated_at ? destination.updated_at.slice(0, 10) : 'Unknown'}
      </td>
    </tr>
  )
}

export default function AdminPostHogCdp({
  initialState,
}: {
  initialState?: AdminPostHogCdpInitialState
}) {
  const [status, setStatus] = useState<AdminPostHogCdpPanelStatus>(
    initialState?.status ?? 'loading',
  )
  const [result, setResult] = useState<AdminPostHogCdpStatus | null>(
    initialState?.result ?? null,
  )
  const [error, setError] = useState<string | null>(initialState?.error ?? null)
  const requestGeneration = useRef(0)

  const load = useCallback(async () => {
    const generation = ++requestGeneration.current
    setStatus('loading')
    setError(null)
    try {
      const next = await apiClient.getAdminPostHogCdpStatus()
      if (requestGeneration.current !== generation) return
      setResult(next)
      setStatus('ready')
    } catch (err) {
      if (requestGeneration.current !== generation) return
      setResult(null)
      if (isPostHogCdpNotConfiguredError(err)) {
        setStatus('not_configured')
        setError(null)
      } else {
        setStatus('error')
        setError(err instanceof Error ? err.message : 'Failed to load PostHog CDP status')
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

  const configStatus = result?.configured
    ? 'Configured'
    : result?.status === 'disabled'
      ? 'Disabled'
      : 'Not configured'
  const panelStatus = status === 'ready' ? configStatus : status === 'loading' ? 'Loading' : 'Unavailable'

  return (
    <section
      aria-labelledby="posthog-cdp-heading"
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id="posthog-cdp-heading" className="text-sm font-semibold text-fg">
            PostHog CDP propagation
          </h3>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Read-only status for lifecycle-only PostHog CDP exports and privacy propagation.
            Destination setup, credentials and event filters remain operator-only in PostHog.
          </p>
        </div>
        <span
          className={
            status === 'ready' && result?.configured
              ? 'rounded-full border border-ok/30 bg-ok/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-ok'
              : 'rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn'
          }
        >
          {panelStatus}
        </span>
      </div>

      {status === 'not_configured' && (
        <div
          role="status"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
        >
          <p className="font-semibold">PostHog CDP propagation is not configured</p>
          <p className="mt-1 leading-relaxed">
            The server-side CDP flag, dedicated privacy API key, destination allowlist or admin
            read key is missing or invalid. No PostHog write is attempted and no key is exposed.
          </p>
        </div>
      )}

      {status === 'error' && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-err/30 bg-err/10 px-4 py-3 text-xs text-err"
        >
          <p className="font-semibold">CDP status unavailable</p>
          <p className="mt-1 leading-relaxed">{error || 'Failed to load PostHog CDP status.'}</p>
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
        <div className="mt-4 space-y-4">
          {!result.configured && (
            <div
              role="status"
              className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
            >
              <p className="font-semibold">
                {result.status === 'disabled' ? 'CDP propagation is disabled' : 'CDP propagation is not configured'}
              </p>
              <p className="mt-1 leading-relaxed">
                {result.missing.length > 0
                  ? `Missing or invalid configuration: ${result.missing.join(', ')}.`
                  : 'Enable the server-side CDP flag and dedicated privacy API key to propagate privacy actions.'}
              </p>
            </div>
          )}

          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
            <div className="rounded border border-line bg-surface-2/40 p-3">
              <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">State</p>
              <p className="mt-1 text-sm font-semibold text-fg">{configStatus}</p>
              <p className="mt-1 text-[10px] text-fg-3">
                Privacy key: {result.privacy_api_key_configured ? 'configured' : 'missing'}
              </p>
            </div>
            <div className="rounded border border-line bg-surface-2/40 p-3">
              <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Approved destinations</p>
              <p className="mt-1 text-sm font-semibold text-fg">{result.approved_destination_count}</p>
              <p className="mt-1 text-[10px] text-fg-3">
                {result.approved_destinations_valid ? 'Allowlist valid' : 'Allowlist invalid'}
              </p>
            </div>
            <div className="rounded border border-line bg-surface-2/40 p-3">
              <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Queue pending</p>
              <p className="mt-1 text-sm font-semibold text-fg">{result.queue.pending}</p>
              <p className="mt-1 text-[10px] text-fg-3">
                Processing {result.queue.processing} · Failed {result.queue.failed}
              </p>
            </div>
            <div className="rounded border border-line bg-surface-2/40 p-3">
              <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Oldest pending</p>
              <p className="mt-1 text-sm font-semibold text-fg">
                {formatAge(result.queue.oldest_pending_age_seconds)}
              </p>
              <p className="mt-1 text-[10px] text-fg-3">
                Completed {result.queue.completed}
              </p>
            </div>
          </div>

          <div className="grid gap-4 lg:grid-cols-2">
            <div>
              <h4 className="text-xs font-semibold text-fg">Lifecycle event allowlist</h4>
              <div className="mt-2 overflow-x-auto rounded border border-line">
                <table className="min-w-full text-left text-[11px]">
                  <caption className="sr-only">Allowlisted lifecycle export events</caption>
                  <thead className="bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                    <tr>
                      <th scope="col" className="px-3 py-2 font-semibold">Event</th>
                      <th scope="col" className="px-3 py-2 font-semibold">Scalar properties</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {result.lifecycle_events.map((entry) => (
                      <tr key={entry.event}>
                        <td className="px-3 py-1.5 font-mono text-[10px] text-fg-2">
                          {entry.event}
                        </td>
                        <td className="px-3 py-1.5 font-mono text-[10px] text-fg-3">
                          {entry.properties.length > 0 ? entry.properties.join(', ') : 'none'}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>

            <div>
              <h4 className="text-xs font-semibold text-fg">Propagation queue</h4>
              <dl className="mt-2 grid grid-cols-2 gap-2 text-[11px]">
                <div className="rounded border border-line bg-surface-2/40 px-3 py-2">
                  <dt className="text-fg-3">Failed</dt>
                  <dd className="font-semibold text-fg">{result.queue.failed}</dd>
                </div>
                <div className="rounded border border-line bg-surface-2/40 px-3 py-2">
                  <dt className="text-fg-3">Oldest failed age</dt>
                  <dd className="font-semibold text-fg">
                    {formatAge(result.queue.oldest_failed_age_seconds)}
                  </dd>
                </div>
                <div className="rounded border border-line bg-surface-2/40 px-3 py-2">
                  <dt className="text-fg-3">Oldest processing age</dt>
                  <dd className="font-semibold text-fg">
                    {formatAge(result.queue.oldest_processing_age_seconds)}
                  </dd>
                </div>
                <div className="rounded border border-line bg-surface-2/40 px-3 py-2">
                  <dt className="text-fg-3">Last error code</dt>
                  <dd className="font-mono text-fg">{result.queue.last_error_code ?? 'none'}</dd>
                </div>
              </dl>
              {result.fallback_url && (
                <a
                  href={result.fallback_url}
                  target="_blank"
                  rel="noreferrer"
                  className="mt-3 inline-flex items-center justify-center rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
                >
                  Open PostHog destinations
                </a>
              )}
            </div>
          </div>

          <div>
            <h4 className="text-xs font-semibold text-fg">PostHog destinations</h4>
            <p className="mt-1 text-[10px] text-fg-3">
              Projection only: id, name, type, enabled, approval and updated time. Destination
              inputs, URLs, filters and credentials are never returned by the server.
            </p>
            {result.destinations_status === 'ok' ? (
              <div className="mt-2 overflow-x-auto rounded border border-line">
                <table className="min-w-full text-left text-[11px]">
                  <caption className="sr-only">PostHog CDP destination status</caption>
                  <thead className="bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                    <tr>
                      <th scope="col" className="px-3 py-2 font-semibold">Destination</th>
                      <th scope="col" className="px-3 py-2 font-semibold">Type</th>
                      <th scope="col" className="px-3 py-2 font-semibold">Enabled</th>
                      <th scope="col" className="px-3 py-2 font-semibold">Approval</th>
                      <th scope="col" className="px-3 py-2 font-semibold">Delivery (7d)</th>
                      <th scope="col" className="px-3 py-2 font-semibold">Updated</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {result.destinations.map((destination) => (
                      <DestinationRow key={destination.id} destination={destination} />
                    ))}
                  </tbody>
                </table>
                {result.destinations.length === 0 && (
                  <p className="px-3 py-4 text-xs text-fg-3">
                    No PostHog destination hog functions were returned.
                  </p>
                )}
              </div>
            ) : (
              <div
                role="status"
                className="mt-2 rounded border border-warn/30 bg-warn/10 px-3 py-2 text-[11px] text-warn"
              >
                Destination projection is unavailable
                {result.destinations_error_code
                  ? ` (${result.destinations_error_code})`
                  : ''}
                . Local propagation queue status remains visible.
              </div>
            )}
          </div>
        </div>
      )}

      <p className="mt-4 border-t border-line pt-3 text-[10px] leading-relaxed text-fg-3">
        Operator-only boundary: this panel is read-only and cannot add destination credentials or
        URLs. PostHog destination filters should include only the lifecycle event allowlist and
        exclude persons with cdp_opt_out=true; destination-side deletion may need operator
        verification.
      </p>
    </section>
  )
}
