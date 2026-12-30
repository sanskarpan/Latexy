'use client'

import type { TenantBenchmarkOptInResponse } from '@/lib/api-client'

const STATE_COPY: Record<TenantBenchmarkOptInResponse['state'], string> = {
  opted_in: 'Opted in',
  opted_out: 'Opted out (excluded)',
  unknown: 'Unknown — excluded by default',
}

export interface TenantBenchmarkOptInSectionProps {
  optIn: TenantBenchmarkOptInResponse | null
  loading: boolean
  error: string | null
  saving: boolean
  canOptIn: boolean
  onToggle: (next: boolean) => void | Promise<void>
  onRetry?: () => void
}

function formatUpdatedAt(value: string | null | undefined): string {
  if (!value) return 'Never updated'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Unknown update time' : date.toLocaleString()
}

export default function TenantBenchmarkOptInSection({
  optIn,
  loading,
  error,
  saving,
  canOptIn,
  onToggle,
  onRetry,
}: TenantBenchmarkOptInSectionProps) {
  const enabled = optIn?.opted_in === true
  const nextOptIn = !enabled
  const disabled = loading || saving || optIn === null || (nextOptIn && !canOptIn)

  return (
    <section
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
      aria-labelledby="tenant-benchmark-opt-in-heading"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <p id="tenant-benchmark-opt-in-heading" className="text-[10px] uppercase tracking-[0.25em] text-fg-3">
            Benchmark participation
          </p>
          <p className="mt-2 text-sm text-fg-2">
            {loading ? 'Loading benchmark participation…' : optIn ? STATE_COPY[optIn.state] : 'Unknown — excluded by default'}
          </p>
          {optIn?.updated_at && !loading && (
            <p className="mt-1 text-[11px] text-fg-3">{`Updated ${formatUpdatedAt(optIn.updated_at)}`}</p>
          )}
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={enabled}
          aria-label="Benchmark participation"
          aria-busy={saving || undefined}
          disabled={disabled}
          onClick={() => void onToggle(nextOptIn)}
          className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer items-center rounded-full border-2 transition-colors duration-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ring-offset-bg disabled:cursor-not-allowed disabled:opacity-50 ${
            enabled ? 'border-accent bg-accent-soft' : 'border-line bg-surface-2'
          }`}
        >
          <span
            className={`inline-block h-4 w-4 transform rounded-full transition duration-200 ${
              enabled ? 'translate-x-5 bg-accent' : 'translate-x-0.5 bg-fg-3'
            }`}
          />
        </button>
      </div>
      <p className="mt-3 text-xs leading-relaxed text-fg-3">
        Only active tenants that explicitly opt in are included in the cross-tenant benchmark. Aggregates publish
        only when at least 5 active opted-in tenants and 5 distinct accepted member users qualify. Unknown, opted-out
        and inactive tenants are excluded, internal/test accounts are excluded, and no tenant or member identifiers,
        domains or documents are shared.
      </p>
      {!canOptIn && !enabled && (
        <p className="mt-2 text-xs text-fg-3">Opting in requires tenant administration access.</p>
      )}
      {error && (
        <div role="alert" className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded border border-err/30 bg-err/5 px-3 py-2 text-xs text-err">
          <span>{error}</span>
          {onRetry && (
            <button type="button" onClick={() => void onRetry()} className="rounded border border-err/30 px-2 py-1">
              Retry benchmark opt-in
            </button>
          )}
        </div>
      )}
      {saving && <p className="mt-2 text-xs text-fg-3">Saving…</p>}
    </section>
  )
}
