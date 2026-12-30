'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminPowerChurnCohort,
  type AdminPowerChurnResponse,
  type AdminPowerChurnSupportSignal,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from './AdminCohortControl'
import { formatNumber } from './admin-format'

const RANGES = [7, 30, 90] as const

function count(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '-' : formatNumber(value)
}

function rate(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '-' : `${value.toFixed(1)}%`
}

function decimal(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '-' : value.toFixed(2)
}

function ci(value: [number, number] | null | undefined): string {
  if (!value) return '-'
  return `${value[0].toFixed(1)} to ${value[1].toFixed(1)} pp`
}

function SignalCell({ label, signal }: { label: string; signal: AdminPowerChurnSupportSignal }) {
  return (
    <div className="rounded border border-line bg-surface-2 px-3 py-2">
      <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">{label}</p>
      <p className="mt-1 text-xs font-medium text-fg">
        {count(signal.users)} accounts - {count(signal.count)} records
      </p>
    </div>
  )
}

function CohortCard({ cohort, minimum }: { cohort: AdminPowerChurnCohort; minimum: number }) {
  if (cohort.suppressed || !cohort.metrics) {
    return (
      <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-fg">{cohort.label}</h3>
          <span className="rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[10px] font-semibold text-fg-3">
            Suppressed
          </span>
        </div>
        <p className="mt-3 text-xs leading-relaxed text-fg-3">
          Hidden: fewer than {minimum} accounts in this cohort. Counts, rates, plan mix, confidence
          intervals and differences are withheld to protect small groups.
        </p>
      </article>
    )
  }
  const metrics = cohort.metrics
  return (
    <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
      <div className="flex items-center justify-between gap-2">
        <h3 className="text-sm font-semibold text-fg">{cohort.label}</h3>
        <span className="rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[10px] font-semibold text-fg-3">
          {count(cohort.count)} accounts
        </span>
      </div>

      <div className="mt-4 grid grid-cols-2 gap-3 text-xs sm:grid-cols-4">
        <div>
          <p className="text-[10px] uppercase tracking-wider text-fg-3">Feature breadth</p>
          <p className="mt-0.5 font-semibold text-fg">{decimal(metrics.feature_breadth.mean)} mean</p>
          <p className="text-[10px] text-fg-3">{decimal(metrics.feature_breadth.median)} median</p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wider text-fg-3">Feature depth</p>
          <p className="mt-0.5 font-semibold text-fg">{decimal(metrics.feature_depth.mean)} mean</p>
          <p className="text-[10px] text-fg-3">{decimal(metrics.feature_depth.median)} median</p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wider text-fg-3">Activation speed</p>
          <p className="mt-0.5 font-semibold text-fg">
            {decimal(metrics.activation.median_days_signup_to_first_core_value)} days median
          </p>
          <p className="text-[10px] text-fg-3">
            {rate(metrics.activation.within_7d_rate_pct)} within 7 days
          </p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wider text-fg-3">AI usage</p>
          <p className="mt-0.5 font-semibold text-fg">{rate(metrics.ai_usage.rate_pct)}</p>
          <p className="text-[10px] text-fg-3">
            {count(metrics.ai_usage.users)} accounts - CI {ci(metrics.ai_usage.ci_95_pct)}
          </p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wider text-fg-3">Exports</p>
          <p className="mt-0.5 font-semibold text-fg">{rate(metrics.exports.rate_pct)}</p>
          <p className="text-[10px] text-fg-3">
            {count(metrics.exports.events)} events - CI {ci(metrics.exports.ci_95_pct)}
          </p>
        </div>
        <div>
          <p className="text-[10px] uppercase tracking-wider text-fg-3">Any support signal</p>
          <p className="mt-0.5 font-semibold text-fg">
            {rate(metrics.support_signals.rate_pct)}
          </p>
          <p className="text-[10px] text-fg-3">
            {count(metrics.support_signals.users_with_any_signal)} accounts - CI{' '}
            {ci(metrics.support_signals.ci_95_pct)}
          </p>
        </div>
      </div>

      <div className="mt-4">
        <h4 className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">Plan mix</h4>
        <div className="mt-2 flex flex-wrap gap-2">
          {metrics.plan_mix.map((cell) => (
            <span
              key={cell.plan}
              className="rounded border border-line bg-surface-2 px-2.5 py-1 text-[11px] text-fg-2"
            >
              {cell.label}:{' '}
              {cell.suppressed ? (
                <span className="text-fg-3">suppressed (&lt;{minimum})</span>
              ) : (
                <>
                  {count(cell.count)} ({rate(cell.share_pct)})
                </>
              )}
            </span>
          ))}
          {metrics.plan_mix.length === 0 && (
            <span className="text-xs text-fg-3">No plan mix available.</span>
          )}
        </div>
        {metrics.suppressed_plan_cells > 0 && (
          <p className="mt-1 text-[10px] text-fg-3">
            {metrics.suppressed_plan_cells} plan cell(s) suppressed below {minimum} accounts.
          </p>
        )}
      </div>

      <div className="mt-4">
        <h4 className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
          First-party support signals (aggregate metadata only)
        </h4>
        <div className="mt-2 grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          <SignalCell label="Admin notes" signal={metrics.support_signals.admin_notes} />
          <SignalCell label="Admin tags" signal={metrics.support_signals.admin_tags} />
          <SignalCell
            label="Refund/goodwill requests"
            signal={metrics.support_signals.refund_goodwill_requests}
          />
          <SignalCell
            label="Support audit actions"
            signal={metrics.support_signals.support_audit_actions}
          />
        </div>
      </div>
    </article>
  )
}

export default function AdminPowerChurn({ initialDays = 30 }: { initialDays?: number }) {
  const [days, setDays] = useState(initialDays)
  const [plan, setPlan] = useState('')
  const [appliedPlan, setAppliedPlan] = useState('')
  const [data, setData] = useState<AdminPowerChurnResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
  const generation = useRef(0)

  const load = useCallback(async () => {
    const current = ++generation.current
    setLoading(true)
    setError(null)
    try {
      const next = await apiClient.getAdminPowerChurn({
        days,
        plan: appliedPlan || undefined,
        include_internal: includeInternal,
      })
      if (generation.current === current) setData(next)
    } catch (err) {
      if (generation.current === current) {
        setError(err instanceof Error ? err.message : 'Failed to load power vs churn cohorts')
      }
    } finally {
      if (generation.current === current) setLoading(false)
    }
  }, [appliedPlan, days, includeInternal])

  useEffect(() => {
    void load()
  }, [load])

  const cohorts = data?.cohorts
  const comparison = data?.comparison

  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="border-b border-line px-5 py-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-sm font-semibold text-fg">Power users vs churned accounts</h2>
            <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
              Versioned cohort comparison ({data?.definition_version ?? 'power_churn_v1'}). Power =
              not churned, 5+ distinct UTC ISO weeks with qualifying activity and 3+ canonical
              features in the fixed trailing 84-day lookback. Churned = paid cancellation in
              subscription_history within trailing 90 days or 30-day inactivity (accounts younger
              than 30 days are not inactive-churned); churn takes precedence. The selected 7/30/90
              window changes only metrics, never cohort denominators. Observational and
              correlational only - no causal claims. Cohorts below {data?.minimum_cohort_size ?? 5}{' '}
              accounts are suppressed entirely; plan cells below {data?.minimum_cohort_size ?? 5}{' '}
              have suppressed counts.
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
              Plan
              <input
                type="text"
                aria-label="Filter power churn analytics by plan"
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
          Loading power vs churn cohorts...
        </div>
      ) : data && cohorts ? (
        <div className="space-y-5 px-5 py-4">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] text-fg-3">
            <span>
              Metric window: {data.start_date} to {data.end_date} UTC ({data.days} days) -
              classification windows fixed
            </span>
            <span>
              qualification lookback {String(data.windows.qualification_lookback_days)}d; paid
              cancellation {String(data.windows.churn_paid_cancellation_lookback_days)}d; inactivity{' '}
              {String(data.windows.churn_inactivity_days)}d
            </span>
          </div>

          {data.suppressed && (
            <div className="rounded border border-line bg-surface-2 px-4 py-3 text-xs text-fg-3">
              {data.suppressed_cohorts} cohort(s) hidden because fewer than{' '}
              {data.minimum_cohort_size} accounts qualified. Hidden counts and differences are not
              emitted.
            </div>
          )}

          <div className="grid gap-4 xl:grid-cols-2">
            <CohortCard cohort={cohorts.power} minimum={data.minimum_cohort_size} />
            <CohortCard cohort={cohorts.churned} minimum={data.minimum_cohort_size} />
          </div>

          <div>
            <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
              <h3 className="text-xs font-semibold text-fg">Power vs churned comparison</h3>
              <span className="text-[10px] text-fg-3">
                Wilson 95% CI for proportions; Newcombe 95% difference CI only when both cohorts are
                visible; continuous metrics are descriptive only.
              </span>
            </div>
            {comparison?.available ? (
              <div className="overflow-x-auto rounded border border-line">
                <table className="w-full min-w-[760px] text-left text-xs">
                  <caption className="sr-only">Power vs churned cohort comparison</caption>
                  <thead className="bg-surface-2 text-[10px] uppercase tracking-[0.14em] text-fg-3">
                    <tr>
                      <th className="px-3 py-2 font-semibold">Metric</th>
                      <th className="px-3 py-2 text-right font-semibold">Power</th>
                      <th className="px-3 py-2 text-right font-semibold">Churned</th>
                      <th className="px-3 py-2 text-right font-semibold">Difference</th>
                      <th className="px-3 py-2 text-right font-semibold">95% CI</th>
                      <th className="px-3 py-2 text-right font-semibold">Inference</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-line">
                    {comparison.rows.map((row) => (
                      <tr key={row.metric}>
                        <td className="px-3 py-1.5 font-medium text-fg">{row.label}</td>
                        <td className="px-3 py-1.5 text-right text-fg-3">
                          {row.power == null ? '-' : decimal(row.power)}
                        </td>
                        <td className="px-3 py-1.5 text-right text-fg-3">
                          {row.churned == null ? '-' : decimal(row.churned)}
                        </td>
                        <td className="px-3 py-1.5 text-right font-medium text-fg">
                          {row.kind === 'proportion'
                            ? row.difference_pp == null
                              ? '-'
                              : `${row.difference_pp > 0 ? '+' : ''}${decimal(row.difference_pp)} pp`
                            : row.difference == null
                              ? '-'
                              : `${row.difference > 0 ? '+' : ''}${decimal(row.difference)}`}
                        </td>
                        <td className="px-3 py-1.5 text-right text-[10px] text-fg-3">
                          {row.kind === 'proportion' ? ci(row.ci_95_pp) : 'descriptive only'}
                        </td>
                        <td className="px-3 py-1.5 text-right text-[10px] text-fg-3">
                          {row.kind === 'proportion'
                            ? row.ci_method ?? '-'
                            : row.inference.replace(/_/g, ' ')}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <div className="rounded border border-line bg-surface-2 px-4 py-6 text-center text-xs text-fg-3">
                Differences and confidence intervals are hidden until both cohorts have at least{' '}
                {data.minimum_cohort_size} accounts.
              </div>
            )}
          </div>

          <div className="rounded border border-line bg-surface p-4 text-[11px] leading-relaxed text-fg-3">
            <h3 className="text-xs font-semibold text-fg">Definitions, windows and caveats</h3>
            <ul className="mt-2 list-disc space-y-1 pl-4">
              <li>Qualifying activity: usage_analytics rows, completed compilations, optimizations and resumes.updated_at.</li>
              <li>Power: 5+ distinct UTC ISO weeks with activity and 3+ allowlisted canonical features in the fixed trailing 84-day lookback, not churned.</li>
              <li>Churned: paid cancellation in subscription_history within 90 days OR 30-day inactivity; expired, refunded and cancel_scheduled are not paid cancellations; churn takes precedence.</li>
              <li>7/30/90 days controls only the metric window; cohort denominators stay fixed.</li>
              <li>Support signals use aggregate metadata only (admin notes/tags, refund/goodwill requests, support audit actions) with no note or email content.</li>
              <li>Observational and correlational only; no causal claims. Continuous metrics are descriptive only.</li>
            </ul>
            <ul className="mt-2 list-disc space-y-1 pl-4">
              {data.caveats.map((caveat) => (
                <li key={caveat}>{caveat}</li>
              ))}
            </ul>
          </div>
        </div>
      ) : (
        <div className="px-5 py-10 text-center text-sm text-fg-3">
          Power vs churn cohorts are unavailable. Adjust the filters or retry.
        </div>
      )}
    </section>
  )
}
