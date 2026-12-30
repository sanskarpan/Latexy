'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminAiFallbacksBucket,
  type AdminAiFallbacksResponse,
} from '@/lib/api-client'
import { formatNumber } from '@/components/admin/admin-format'

const DIMENSIONS = [
  { key: 'provider', label: 'Provider', bucketKey: 'by_provider' },
  { key: 'model', label: 'Model', bucketKey: 'by_model' },
  { key: 'feature', label: 'Feature', bucketKey: 'by_feature' },
  { key: 'requested_model', label: 'Requested model', bucketKey: 'by_requested_model' },
  { key: 'route', label: 'Route', bucketKey: 'by_route' },
] as const

const PLAN_OPTIONS = ['free', 'basic', 'pro', 'byok', 'team']
const PROVIDER_OPTIONS = ['openai', 'anthropic', 'gemini', 'openrouter', 'openai_compatible']

type DimensionKey = (typeof DIMENSIONS)[number]['key']
type DimensionBucketKey = (typeof DIMENSIONS)[number]['bucketKey']

function formatPct(value: number | null | undefined): string {
  return `${Number.isFinite(value ?? NaN) ? Number(value).toFixed(1) : '0.0'}%`
}

function formatId(value: string): string {
  return value.length > 36 ? `${value.slice(0, 24)}...${value.slice(-8)}` : value
}

export function SparseBadge({ sparse }: { sparse: boolean }) {
  if (!sparse) return null
  return (
    <span className="rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-warn">
      Sparse
    </span>
  )
}

export interface AdminAiFallbacksViewProps {
  data: AdminAiFallbacksResponse | null
  loading: boolean
  error: string | null
  dimension?: DimensionKey
  onDimensionChange?: (dimension: DimensionKey) => void
  plan?: string
  onPlanChange?: (value: string) => void
  provider?: string
  onProviderChange?: (value: string) => void
  modelInput?: string
  onModelInputChange?: (value: string) => void
  featureInput?: string
  onFeatureInputChange?: (value: string) => void
  onApplyFilters?: () => void
  onClearFilters?: () => void
  onRefresh?: () => void
  hasFilters?: boolean
}

export function AdminAiFallbacksView({
  data,
  loading,
  error,
  dimension = 'provider',
  onDimensionChange,
  plan = '',
  onPlanChange,
  provider = '',
  onProviderChange,
  modelInput = '',
  onModelInputChange,
  featureInput = '',
  onFeatureInputChange,
  onApplyFilters,
  onClearFilters,
  onRefresh,
  hasFilters = false,
}: AdminAiFallbacksViewProps) {
  const dimensionConfig = DIMENSIONS.find(entry => entry.key === dimension) ?? DIMENSIONS[0]
  const buckets = (data?.[dimensionConfig.bucketKey as DimensionBucketKey] ?? []) as AdminAiFallbacksBucket[]
  const cardinality = data?.cardinality?.[dimension]
  const alertMeta = data?.alert_metadata ?? data?.alert

  return (
    <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
      <div className="flex flex-wrap items-start justify-between gap-4">
        <div>
          <h3 className="text-sm font-semibold text-fg">AI routing and fallback rate</h3>
          <p className="mt-1 max-w-2xl text-xs leading-relaxed text-fg-3">
            Aggregate fallback rate over attributed attempts, broken down by provider, model,
            feature, requested model and route. Legacy unattributed attempts are counted
            separately and excluded from the fallback-rate denominator. Only aggregate
            dimensions are returned, never prompts, documents, raw provider errors or user ids.
          </p>
        </div>
        <div
          className="inline-flex flex-wrap rounded-[var(--radius-md)] border border-line bg-surface p-0.5"
          role="group"
          aria-label="AI fallback dimension"
        >
          {DIMENSIONS.map(entry => (
            <button
              key={entry.key}
              type="button"
              aria-pressed={dimension === entry.key}
              onClick={() => onDimensionChange?.(entry.key)}
              className={`rounded px-3 py-1.5 text-xs font-medium transition ${
                dimension === entry.key
                  ? 'bg-accent-soft text-accent-strong'
                  : 'text-fg-3 hover:text-fg'
              }`}
            >
              {entry.label}
            </button>
          ))}
        </div>
      </div>

      <div className="mt-4 flex flex-wrap items-end gap-2">
        <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
          Plan
          <select
            value={plan}
            onChange={event => onPlanChange?.(event.target.value)}
            className="mt-1 block rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
          >
            <option value="">All plans</option>
            {PLAN_OPTIONS.map(value => (
              <option key={value} value={value}>
                {value}
              </option>
            ))}
          </select>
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
        <form
          className="flex items-end gap-2"
          onSubmit={event => {
            event.preventDefault()
            onApplyFilters?.()
          }}
        >
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Model
            <input
              value={modelInput}
              onChange={event => onModelInputChange?.(event.target.value)}
              placeholder="gpt-4o-mini"
              className="mt-1 block w-40 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3"
            />
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Feature
            <input
              value={featureInput}
              onChange={event => onFeatureInputChange?.(event.target.value)}
              placeholder="resume_optimization"
              className="mt-1 block w-48 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg placeholder:text-fg-3"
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
        <button
          type="button"
          onClick={() => onRefresh?.()}
          disabled={loading}
          className="ml-auto rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
        >
          {loading ? 'Refreshing...' : 'Refresh'}
        </button>
      </div>

      {error && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
        >
          {data ? 'Showing the last successful data. ' : ''}
          AI fallback analytics could not be loaded: {error}
        </div>
      )}

      {!data && loading ? (
        <div role="status" className="mt-6 text-center text-xs text-fg-3">
          Loading AI routing and fallbacks...
        </div>
      ) : data ? (
        <>
          <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {[
              { label: 'Fallback rate', value: formatPct(data.overall.fallback_rate_pct), primary: true },
              { label: 'Fallback attempts', value: formatNumber(data.overall.fallback_attempts) },
              { label: 'Attributed attempts', value: formatNumber(data.overall.attributed_attempts) },
              { label: 'Legacy unattributed', value: formatNumber(data.overall.legacy_unattributed_attempts) },
            ].map(metric => (
              <div
                key={metric.label}
                className="rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2"
              >
                <p className="text-[10px] uppercase tracking-wider text-fg-3">{metric.label}</p>
                <p
                  className={`mt-0.5 tabular-nums font-semibold text-fg ${
                    metric.primary ? 'text-lg' : 'text-sm'
                  }`}
                >
                  {metric.value}
                </p>
              </div>
            ))}
          </div>

          <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
            {[
              { label: 'Total attempts', value: formatNumber(data.overall.attempts) },
              { label: 'Success rate', value: formatPct(data.overall.success_rate_pct) },
              { label: 'Timeout rate', value: formatPct(data.overall.timeout_rate_pct) },
              { label: 'Error rate', value: formatPct(data.overall.error_rate_pct) },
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

          {data.overall.attempts === 0 ? (
            <div className="mt-4 rounded-[var(--radius-md)] border border-dashed border-line px-4 py-8 text-center text-xs text-fg-3">
              No LLM attempts recorded for these filters yet.
            </div>
          ) : (
            <div className="mt-5 grid gap-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,320px)]">
              <div className="overflow-x-auto">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                  {dimensionConfig.label} breakdown
                </h4>
                <table className="mt-3 w-full min-w-[640px] border-collapse text-left text-xs">
                  <caption className="sr-only">
                    AI routing fallbacks by {dimensionConfig.label.toLowerCase()}
                  </caption>
                  <thead>
                    <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                      <th scope="col" className="py-2 pr-3 font-semibold">
                        {dimensionConfig.label}
                      </th>
                      <th scope="col" className="px-2 py-2 text-right font-semibold">
                        Attempts
                      </th>
                      <th scope="col" className="px-2 py-2 text-right font-semibold">
                        Fallbacks
                      </th>
                      <th scope="col" className="px-2 py-2 text-right font-semibold">
                        Fallback rate
                      </th>
                      <th scope="col" className="px-2 py-2 text-right font-semibold">
                        Success
                      </th>
                      <th scope="col" className="pl-2 py-2 text-right font-semibold">
                        Timeout
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {buckets.length === 0 && (
                      <tr>
                        <td colSpan={6} className="py-6 text-center text-fg-3">
                          No {dimensionConfig.label.toLowerCase()} buckets match these filters.
                        </td>
                      </tr>
                    )}
                    {buckets.map(bucket => (
                      <tr key={`${bucket.dimension}:${bucket.value}`} className="border-t border-line">
                        <td className="py-2 pr-3">
                          <span
                            className="block max-w-[240px] truncate font-mono text-[11px] text-fg"
                            title={bucket.value}
                          >
                            {formatId(bucket.label)}
                          </span>
                          <SparseBadge sparse={bucket.sparse} />
                        </td>
                        <td className="px-2 py-2 text-right tabular-nums text-fg-2">
                          {formatNumber(bucket.attempts)}
                        </td>
                        <td className="px-2 py-2 text-right tabular-nums text-fg-2">
                          {formatNumber(bucket.fallback_attempts)}
                        </td>
                        <td className="px-2 py-2 text-right tabular-nums text-fg-2">
                          {formatPct(bucket.fallback_rate_pct)}
                        </td>
                        <td className="px-2 py-2 text-right tabular-nums text-fg-2">
                          {formatPct(bucket.success_rate_pct)}
                        </td>
                        <td className="pl-2 py-2 text-right tabular-nums text-fg-2">
                          {formatPct(bucket.timeout_rate_pct)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {cardinality?.truncated && (
                  <p className="mt-2 text-[11px] text-fg-3">
                    Showing the {formatNumber(cardinality.returned_groups)} busiest of{' '}
                    {formatNumber(cardinality.groups)} groups;{' '}
                    {formatNumber(cardinality.truncated_attempts)} attempts are counted in
                    totals but omitted from this table.
                  </p>
                )}
              </div>

              <div className="space-y-4">
                <div>
                  <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                    Fallback reasons
                  </h4>
                  {data.fallback_reasons.length === 0 ? (
                    <p className="mt-2 text-[11px] text-fg-3">
                      No fallbacks in this period.
                    </p>
                  ) : (
                    <ul className="mt-2 space-y-1.5">
                      {data.fallback_reasons.map(reason => (
                        <li
                          key={reason.reason}
                          className="flex items-center justify-between gap-3 text-xs"
                        >
                          <span className="text-fg-2">{reason.label}</span>
                          <span className="tabular-nums text-fg-3">
                            {formatNumber(reason.attempts)} ({formatPct(reason.share_pct)})
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>

                {alertMeta && (
                  <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-2">
                    <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                      Alert metadata
                    </h4>
                    <p className="mt-1 text-[11px] leading-relaxed text-fg-3">
                      Alert {alertMeta.kind} triggers at {formatPct(alertMeta.threshold_pct)} over at
                      least {formatNumber(alertMeta.min_attempts)} attributed attempts in{' '}
                      {formatNumber(alertMeta.window_hours)}h. Evaluated every{' '}
                      {formatNumber(alertMeta.schedule_minutes)} min on the existing alert schedule.
                      Advisory only: providers are never auto-disabled.
                    </p>
                  </div>
                )}
              </div>
            </div>
          )}

          <div className="mt-4 border-t border-line pt-3 text-[11px] text-fg-3">
            <p>
              Reconciliation: {formatNumber(data.reconciliation.total_attempts)} attempts ={' '}
              {formatNumber(data.reconciliation.attributed_attempts)} attributed +{' '}
              {formatNumber(data.reconciliation.legacy_unattributed_attempts)} legacy;{' '}
              {formatNumber(data.reconciliation.fallback_reason_attempts)} fallback reasons vs{' '}
              {formatNumber(data.reconciliation.fallback_attempts)} fallbacks
              {data.reconciliation.attributed_reconcile &&
              data.reconciliation.fallback_reasons_reconcile &&
              data.reconciliation.all_dimensions_reconcile
                ? ' - all dimensions reconcile.'
                : ' - see truncated groups above.'}
            </p>
            <p className="mt-1">
              Missing attribution: {formatNumber(data.missing_dimensions.provider)} provider,{' '}
              {formatNumber(data.missing_dimensions.model)} model,{' '}
              {formatNumber(data.missing_dimensions.feature)} feature,{' '}
              {formatNumber(data.missing_dimensions.plan)} plan,{' '}
              {formatNumber(data.missing_dimensions.requested_provider)} requested provider,{' '}
              {formatNumber(data.missing_dimensions.requested_model)} requested model,{' '}
              {formatNumber(data.missing_dimensions.legacy_unattributed)} legacy unattributed.
              Groups below {formatNumber(data.sparse_threshold)} attempts stay visible but are
              marked sparse; the ledger stores no user dimension.
            </p>
            <p className="mt-1">
              Privacy: aggregate-only, no per-user rows, no per-row records. Excluded fields:{' '}
              {data.privacy.fields_excluded.join(', ')}.
            </p>
          </div>
        </>
      ) : null}
    </section>
  )
}

export default function AdminAiFallbacks({ days }: { days: number }) {
  const [dimension, setDimension] = useState<DimensionKey>('provider')
  const [plan, setPlan] = useState('')
  const [provider, setProvider] = useState('')
  const [modelInput, setModelInput] = useState('')
  const [model, setModel] = useState('')
  const [featureInput, setFeatureInput] = useState('')
  const [feature, setFeature] = useState('')
  const [data, setData] = useState<AdminAiFallbacksResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const requestGeneration = useRef(0)

  const load = useCallback(async () => {
    const generation = ++requestGeneration.current
    setLoading(true)
    setError(null)
    try {
      const next = await apiClient.getAdminAiFallbacks({
        days,
        plan: plan || undefined,
        provider: provider || undefined,
        model: model || undefined,
        feature: feature || undefined,
      })
      if (requestGeneration.current === generation) setData(next)
    } catch (err) {
      if (requestGeneration.current === generation) {
        setError(err instanceof Error ? err.message : 'Failed to load AI fallback analytics')
      }
    } finally {
      if (requestGeneration.current === generation) setLoading(false)
    }
  }, [days, feature, model, plan, provider])

  useEffect(() => {
    void load()
    return () => {
      requestGeneration.current += 1
    }
  }, [load])

  const hasFilters = Boolean(plan || provider || model || feature)
  return (
    <AdminAiFallbacksView
      data={data}
      loading={loading}
      error={error}
      dimension={dimension}
      onDimensionChange={setDimension}
      plan={plan}
      onPlanChange={setPlan}
      provider={provider}
      onProviderChange={setProvider}
      modelInput={modelInput}
      onModelInputChange={setModelInput}
      featureInput={featureInput}
      onFeatureInputChange={setFeatureInput}
      onApplyFilters={() => {
        setModel(modelInput.trim().toLowerCase())
        setFeature(featureInput.trim().toLowerCase())
      }}
      onClearFilters={() => {
        setPlan('')
        setProvider('')
        setModel('')
        setModelInput('')
        setFeature('')
        setFeatureInput('')
      }}
      onRefresh={() => void load()}
      hasFilters={hasFilters}
    />
  )
}
