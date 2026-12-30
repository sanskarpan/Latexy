'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminAiPromptVersionRollup,
  type AdminAiPromptVersionsResponse,
} from '@/lib/api-client'
import { formatNumber } from '@/components/admin/admin-format'
import { SparseBadge } from '@/components/admin/AdminAiFallbacks'

const PROVIDER_OPTIONS = ['openai', 'anthropic', 'gemini', 'openrouter', 'openai_compatible']

function formatPct(value: number | null | undefined): string {
  return `${Number.isFinite(value ?? NaN) ? Number(value).toFixed(1) : '0.0'}%`
}

function formatMs(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '-'
  if (value >= 1000) return `${(value / 1000).toFixed(2)}s`
  return `${Math.round(value)}ms`
}

function formatUsd(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '-'
  return `$${Number(value).toFixed(4)}`
}

function formatDelta(value: number | null | undefined, suffix = ''): string {
  if (value == null || !Number.isFinite(value)) return '-'
  const sign = value > 0 ? '+' : ''
  return `${sign}${Number(value).toFixed(2)}${suffix}`
}

export interface AdminAiPromptVersionsViewProps {
  data: AdminAiPromptVersionsResponse | null
  loading: boolean
  error: string | null
  promptIdInput?: string
  onPromptIdInputChange?: (value: string) => void
  versionInput?: string
  onVersionInputChange?: (value: string) => void
  featureInput?: string
  onFeatureInputChange?: (value: string) => void
  provider?: string
  onProviderChange?: (value: string) => void
  modelInput?: string
  onModelInputChange?: (value: string) => void
  versionAInput?: string
  onVersionAInputChange?: (value: string) => void
  versionBInput?: string
  onVersionBInputChange?: (value: string) => void
  onApplyFilters?: () => void
  onClearFilters?: () => void
  onRefresh?: () => void
  hasFilters?: boolean
}

export function AdminAiPromptVersionsView({
  data,
  loading,
  error,
  promptIdInput = '',
  onPromptIdInputChange,
  versionInput = '',
  onVersionInputChange,
  featureInput = '',
  onFeatureInputChange,
  provider = '',
  onProviderChange,
  modelInput = '',
  onModelInputChange,
  versionAInput = '',
  onVersionAInputChange,
  versionBInput = '',
  onVersionBInputChange,
  onApplyFilters,
  onClearFilters,
  onRefresh,
  hasFilters = false,
}: AdminAiPromptVersionsViewProps) {
  const rollups: AdminAiPromptVersionRollup[] = data?.by_version ?? data?.versions ?? []
  const comparison = data?.ab_comparison ?? data?.comparison ?? null
  const knownPromptIds = data?.prompt_ids ?? []
  const compareRequiresPrompt = !promptIdInput.trim()
  const compareNeedsPromptMessage =
    compareRequiresPrompt && Boolean(versionAInput.trim() || versionBInput.trim())

  return (
    <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h3 className="text-sm font-semibold text-fg">AI prompt version performance</h3>
          <p className="mt-1 max-w-2xl text-xs leading-relaxed text-fg-3">
            Aggregate volume, success rate, errors/timeouts, latency, tokens and cost by
            stable prompt ID and version, with A/B comparison and an explicit missing-version
            unknown bucket. Only bounded prompt identifiers are stored - never prompt text,
            documents, raw provider errors or user identifiers.
          </p>
        </div>
        <button
          type="button"
          onClick={() => onRefresh?.()}
          disabled={loading}
          className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
        >
          {loading ? 'Refreshing...' : 'Refresh'}
        </button>
      </div>

      <div className="mt-4 flex flex-wrap items-end gap-2">
        <form
          className="flex flex-wrap items-end gap-2"
          onSubmit={event => {
            event.preventDefault()
            onApplyFilters?.()
          }}
        >
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Prompt ID
            <input
              value={promptIdInput}
              onChange={event => onPromptIdInputChange?.(event.target.value)}
              placeholder="resume.optimization"
              list="admin-ai-prompt-version-prompt-ids"
              className="mt-1 block w-44 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3"
            />
            <datalist id="admin-ai-prompt-version-prompt-ids">
              {knownPromptIds.map(promptId => (
                <option key={promptId} value={promptId} />
              ))}
            </datalist>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Version
            <input
              value={versionInput}
              onChange={event => onVersionInputChange?.(event.target.value)}
              placeholder="v1"
              className="mt-1 block w-24 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3"
            />
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Provider
            <select
              value={provider}
              onChange={event => onProviderChange?.(event.target.value)}
              className="mt-1 block rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
            >
              <option value="">All providers</option>
              {PROVIDER_OPTIONS.map(value => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Model
            <input
              value={modelInput}
              onChange={event => onModelInputChange?.(event.target.value)}
              placeholder="gpt-4o-mini"
              className="mt-1 block w-36 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3"
            />
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Feature
            <input
              value={featureInput}
              onChange={event => onFeatureInputChange?.(event.target.value)}
              placeholder="resume_optimization"
              className="mt-1 block w-44 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3"
            />
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Version A
            <input
              value={versionAInput}
              onChange={event => onVersionAInputChange?.(event.target.value)}
              placeholder="v1"
              disabled={compareRequiresPrompt}
              title="Select a Prompt ID before comparing versions"
              className="mt-1 block w-24 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3 disabled:cursor-not-allowed disabled:opacity-50"
            />
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Version B
            <input
              value={versionBInput}
              onChange={event => onVersionBInputChange?.(event.target.value)}
              placeholder="v2"
              disabled={compareRequiresPrompt}
              title="Select a Prompt ID before comparing versions"
              className="mt-1 block w-24 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3 disabled:cursor-not-allowed disabled:opacity-50"
            />
          </label>
          <button
            type="submit"
            className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
          >
            Apply
          </button>
        </form>
        {hasFilters && (
          <button
            type="button"
            onClick={() => onClearFilters?.()}
            className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
          >
            Clear filters
          </button>
        )}
      </div>

      {compareNeedsPromptMessage && (
        <p role="status" className="mt-2 text-[11px] text-warn">
          Select or enter a Prompt ID before comparing prompt versions.
        </p>
      )}

      {error && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          {data ? 'Showing the last successful data. ' : ''}
          AI prompt version analytics could not be loaded: {error}
        </div>
      )}

      {!data && loading ? (
        <div role="status" className="mt-6 text-center text-xs text-fg-3">
          Loading AI prompt version performance...
        </div>
      ) : data ? (
        <>
          <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {[
              { label: 'Total attempts', value: formatNumber(data.overall.attempts) },
              { label: 'Versions', value: formatNumber(rollups.length) },
              { label: 'Tokens', value: formatNumber(data.overall.tokens) },
              { label: 'Cost (USD)', value: formatUsd(data.overall.cost_usd) },
            ].map(metric => (
              <div
                key={metric.label}
                className="rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2"
              >
                <p className="text-[10px] uppercase tracking-wider text-fg-3">{metric.label}</p>
                <p className="mt-0.5 text-sm font-semibold tabular-nums text-fg">{metric.value}</p>
              </div>
            ))}
          </div>

          <div className="mt-4 overflow-x-auto">
            <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
              Prompt version rollups
            </h4>
            <table className="mt-3 w-full min-w-[900px] border-collapse text-left text-xs">
              <caption className="sr-only">Prompt version performance rollups</caption>
              <thead>
                <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                  <th scope="col" className="py-2 pr-3 font-semibold">Prompt ID</th>
                  <th scope="col" className="px-2 py-2 font-semibold">Version</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Attempts</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Success</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Errors</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Timeouts</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">p50</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">p95</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Mean</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Tokens</th>
                  <th scope="col" className="px-2 py-2 text-right font-semibold">Cost</th>
                  <th scope="col" className="pl-2 py-2 text-right font-semibold">Pricing</th>
                </tr>
              </thead>
              <tbody>
                {rollups.length === 0 && (
                  <tr>
                    <td colSpan={12} className="py-6 text-center text-fg-3">
                      No prompt-version attempts match these filters yet.
                    </td>
                  </tr>
                )}
                {rollups.map(row => (
                  <tr key={`${row.prompt_id}@${row.prompt_version}`} className="border-t border-line">
                    <td className="py-2 pr-3">
                      <span className="block max-w-[200px] truncate font-mono text-[11px] text-fg" title={row.prompt_id}>
                        {row.prompt_id}
                      </span>
                      <SparseBadge sparse={row.sparse} />
                    </td>
                    <td className="px-2 py-2 font-mono text-[11px] text-fg-2">{row.prompt_version}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatNumber(row.attempts)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatPct(row.success_rate_pct)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatNumber(row.errors)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatNumber(row.timeouts)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatMs(row.p50_ms)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatMs(row.p95_ms)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatMs(row.mean_ms)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatNumber(row.tokens)}</td>
                    <td className="px-2 py-2 text-right tabular-nums text-fg-2">{formatUsd(row.cost_usd)}</td>
                    <td className="pl-2 py-2 text-right text-[10px] text-fg-3">
                      {row.unknown_pricing
                        ? `unknown (${formatNumber(row.unknown_pricing_attempts)})`
                        : row.estimated
                          ? 'estimated'
                          : 'recorded'}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="mt-5 rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-3">
            <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
              A/B version comparison
            </h4>
            {comparison ? (
              <>
                <div className="mt-2 grid gap-2 sm:grid-cols-3 lg:grid-cols-6">
                  {[
                    { label: 'Success rate delta', value: formatDelta(comparison.deltas.success_rate_pct, 'pp') },
                    { label: 'p95 delta', value: formatDelta(comparison.deltas.p95_ms, 'ms') },
                    { label: 'Mean delta', value: formatDelta(comparison.deltas.mean_ms, 'ms') },
                    { label: 'Attempts delta', value: formatDelta(comparison.deltas.attempts) },
                    { label: 'Tokens delta', value: formatDelta(comparison.deltas.tokens) },
                    { label: 'Cost delta', value: formatDelta(comparison.deltas.cost_usd) },
                  ].map(metric => (
                    <div key={metric.label} className="rounded border border-line bg-surface px-2.5 py-2">
                      <p className="text-[10px] uppercase tracking-wider text-fg-3">{metric.label}</p>
                      <p className="mt-0.5 text-sm font-semibold tabular-nums text-fg">{metric.value}</p>
                    </div>
                  ))}
                </div>
                <p className="mt-2 text-[11px] text-fg-3">
                  Comparing {comparison.version_a} (A) with {comparison.version_b} (B).
                  {comparison.comparable
                    ? ` A: ${formatNumber(comparison.a.attempts)} attempts, ${formatPct(comparison.a.success_rate_pct)} success. B: ${formatNumber(comparison.b.attempts)} attempts, ${formatPct(comparison.b.success_rate_pct)} success.`
                    : ' One or both versions have no samples for these filters.'}
                </p>
              </>
            ) : (
              <p className="mt-2 text-[11px] text-fg-3">
                Set Version A and Version B to compare prompt versions.
              </p>
            )}
          </div>

          <div className="mt-4 rounded-[var(--radius-md)] border border-warn/20 bg-warn/5 px-3 py-2 text-[11px] text-fg-3">
            <p className="font-semibold text-fg-2">Missing versions (unknown bucket)</p>
            <p className="mt-1">
              Missing prompt ID: {formatNumber(data.missing_versions.prompt_id)}; missing prompt
              version: {formatNumber(data.missing_versions.prompt_version)}; total missing:{' '}
              {formatNumber(data.missing_versions.total)}. Unknown-bucket attempts:{' '}
              {formatNumber(data.missing_versions.unknown_bucket_attempts)}.
            </p>
          </div>

          <div className="mt-4 border-t border-line pt-3 text-[11px] text-fg-3">
            <p>
              Reconciliation: {formatNumber(data.reconciliation.version_attempts)} version
              attempts vs {formatNumber(data.reconciliation.total_attempts)} total attempts
              {data.reconciliation.versions_reconcile
                ? ' - versions reconcile.'
                : ' - totals do not reconcile.'}{' '}
              {formatNumber(data.reconciliation.overall_latency_samples)} latency samples;{' '}
              {formatNumber(data.reconciliation.sparse_groups)} sparse version groups (threshold{' '}
              {formatNumber(data.sparse_threshold)}).
            </p>
            <p className="mt-1">
              Privacy: aggregate-only, no per-user rows, prompt text is not stored. Excluded
              fields: {data.privacy.fields_excluded.join(', ')}.
            </p>
          </div>
        </>
      ) : null}
    </section>
  )
}

export default function AdminAiPromptVersions({ days }: { days: number }) {
  const [promptIdInput, setPromptIdInput] = useState('')
  const [promptId, setPromptId] = useState('')
  const [versionInput, setVersionInput] = useState('')
  const [version, setVersion] = useState('')
  const [featureInput, setFeatureInput] = useState('')
  const [feature, setFeature] = useState('')
  const [provider, setProvider] = useState('')
  const [modelInput, setModelInput] = useState('')
  const [model, setModel] = useState('')
  const [versionAInput, setVersionAInput] = useState('')
  const [versionA, setVersionA] = useState('')
  const [versionBInput, setVersionBInput] = useState('')
  const [versionB, setVersionB] = useState('')
  const [data, setData] = useState<AdminAiPromptVersionsResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const requestGeneration = useRef(0)

  const load = useCallback(async () => {
    const generation = ++requestGeneration.current
    setLoading(true)
    setError(null)
    try {
      const compareReady = Boolean(promptId && versionA && versionB)
      const next = await apiClient.getAdminAiPromptVersions({
        days,
        prompt_id: promptId || undefined,
        version: version || undefined,
        feature: feature || undefined,
        provider: provider || undefined,
        model: model || undefined,
        version_a: compareReady ? versionA : undefined,
        version_b: compareReady ? versionB : undefined,
      })
      if (requestGeneration.current === generation) setData(next)
    } catch (err) {
      if (requestGeneration.current === generation) {
        setError(err instanceof Error ? err.message : 'Failed to load AI prompt version analytics')
      }
    } finally {
      if (requestGeneration.current === generation) setLoading(false)
    }
  }, [days, feature, model, promptId, provider, version, versionA, versionB])

  useEffect(() => {
    void load()
    return () => {
      requestGeneration.current += 1
    }
  }, [load])

  const hasFilters = Boolean(promptId || version || feature || provider || model || versionA || versionB)
  return (
    <AdminAiPromptVersionsView
      data={data}
      loading={loading}
      error={error}
      promptIdInput={promptIdInput}
      onPromptIdInputChange={setPromptIdInput}
      versionInput={versionInput}
      onVersionInputChange={setVersionInput}
      featureInput={featureInput}
      onFeatureInputChange={setFeatureInput}
      provider={provider}
      onProviderChange={setProvider}
      modelInput={modelInput}
      onModelInputChange={setModelInput}
      versionAInput={versionAInput}
      onVersionAInputChange={setVersionAInput}
      versionBInput={versionBInput}
      onVersionBInputChange={setVersionBInput}
      onApplyFilters={() => {
        const nextPromptId = promptIdInput.trim().toLowerCase()
        const nextVersionA = versionAInput.trim().toLowerCase()
        const nextVersionB = versionBInput.trim().toLowerCase()
        if ((nextVersionA || nextVersionB) && !nextPromptId) {
          setError('Select a Prompt ID before comparing prompt versions.')
          return
        }
        if (Boolean(nextVersionA) !== Boolean(nextVersionB)) {
          setError('Provide both Version A and Version B to compare prompt versions.')
          return
        }
        setError(null)
        setPromptId(nextPromptId)
        setVersion(versionInput.trim().toLowerCase())
        setFeature(featureInput.trim().toLowerCase())
        setModel(modelInput.trim().toLowerCase())
        setVersionA(nextVersionA)
        setVersionB(nextVersionB)
      }}
      onClearFilters={() => {
        setPromptId('')
        setPromptIdInput('')
        setVersion('')
        setVersionInput('')
        setFeature('')
        setFeatureInput('')
        setProvider('')
        setModel('')
        setModelInput('')
        setVersionA('')
        setVersionAInput('')
        setVersionB('')
        setVersionBInput('')
      }}
      onRefresh={() => void load()}
      hasFilters={hasFilters}
    />
  )
}
