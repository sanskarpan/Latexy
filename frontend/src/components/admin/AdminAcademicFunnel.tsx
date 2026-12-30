'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
    apiClient,
    type AdminAcademicFunnelResponse,
    type AdminAcademicFunnelSegment,
    type AdminAcademicFunnelStage,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from '@/components/admin/AdminCohortControl'
import { formatNumber } from '@/components/admin/admin-format'

const RANGES = [7, 30, 90, 365] as const
const DIMENSIONS: Array<{ id: 'template_category' | 'template'; label: string }> = [
    { id: 'template_category', label: 'Template category' },
    { id: 'template', label: 'Template' },
]

function formatPercent(value: number | null | undefined): string {
    if (value == null || !Number.isFinite(value)) return '—'
    return `${value.toFixed(1)}%`
}

function MetricCard({ label, value, detail }: { label: string; value: string; detail: string }) {
    return (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
            <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">{label}</p>
            <p className="mt-1 text-lg font-semibold text-fg">{value}</p>
            <p className="text-[10px] text-fg-3">{detail}</p>
        </div>
    )
}

function StageCard({ stage }: { stage: AdminAcademicFunnelStage }) {
    const withheld = stage.count == null || stage.users == null
    return (
        <article className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-4">
            <div className="flex flex-wrap items-start justify-between gap-2">
                <h3 className="text-sm font-semibold text-fg">{stage.label}</h3>
                <span className="rounded-full border border-line bg-surface px-2 py-0.5 text-[10px] font-medium text-fg-3">
                    {withheld ? 'Withheld' : `${formatPercent(stage.penetration)} of audience`}
                </span>
            </div>
            {withheld ? (
                <p className="mt-3 rounded border border-dashed border-line px-3 py-4 text-xs text-fg-3">
                    This filtered audience is below the five-user floor, so funnel counts are
                    withheld.
                </p>
            ) : (
                <div className="mt-3 grid grid-cols-2 gap-2">
                    <MetricCard
                        label="Events"
                        value={formatNumber(stage.count ?? 0)}
                        detail="aggregate count in period"
                    />
                    <MetricCard
                        label="Users"
                        value={formatNumber(stage.users ?? 0)}
                        detail="distinct users in period"
                    />
                </div>
            )}
            {stage.key === 'conversions' && !withheld && (
                <p className="mt-2 text-[10px] text-fg-3">
                    Forced conversions: {formatNumber(stage.forced_count ?? 0)} events ·{' '}
                    {formatNumber(stage.forced_users ?? 0)} users
                </p>
            )}
        </article>
    )
}

function BreakdownTable({
    rows,
    dimension,
}: {
    rows: AdminAcademicFunnelSegment[]
    dimension: 'template_category' | 'template'
}) {
    if (!rows.length) {
        return (
            <div className="rounded-[var(--radius-md)] border border-dashed border-line px-4 py-8 text-center text-xs text-fg-3">
                No {dimension === 'template_category' ? 'template category' : 'template'} with at
                least five users is visible in this selection. Small cohorts are withheld and
                complementary suppression may hide an additional visible row.
            </div>
        )
    }
    return (
        <div className="overflow-x-auto">
            <table className="w-full min-w-[720px] border-collapse text-sm">
                <caption className="sr-only">
                    Academic funnel breakdown by{' '}
                    {dimension === 'template_category' ? 'template category' : 'template'}
                </caption>
                <thead>
                    <tr className="border-b border-line text-left text-[10px] uppercase tracking-wider text-fg-3">
                        <th scope="col" className="px-3 py-2 font-semibold">
                            {dimension === 'template_category' ? 'Template category' : 'Template'}
                        </th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">
                            Users
                        </th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">
                            Academic CV creates
                        </th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">
                            Detection hits
                        </th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">
                            Conversions
                        </th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">
                            Forced conversions
                        </th>
                    </tr>
                </thead>
                <tbody>
                    {rows.map(row => (
                        <tr key={`${row.dimension}:${row.key}`} className="border-t border-line/70">
                            <td className="px-3 py-2 font-medium text-fg">{row.label}</td>
                            <td className="px-3 py-2 text-right tabular-nums text-fg-2">
                                {formatNumber(row.users)}
                            </td>
                            <td className="px-3 py-2 text-right tabular-nums text-fg">
                                {formatNumber(row.academic_cv_creates)}
                            </td>
                            <td className="px-3 py-2 text-right tabular-nums text-fg-2">
                                {formatNumber(row.detection_hits)}
                            </td>
                            <td className="px-3 py-2 text-right tabular-nums text-fg-2">
                                {formatNumber(row.conversions)}
                            </td>
                            <td className="px-3 py-2 text-right tabular-nums text-fg-2">
                                {formatNumber(row.forced_conversions)}
                            </td>
                        </tr>
                    ))}
                </tbody>
            </table>
        </div>
    )
}

export default function AdminAcademicFunnel() {
    const [days, setDays] = useState(30)
    const [from, setFrom] = useState('')
    const [to, setTo] = useState('')
    const [plan, setPlan] = useState('')
    const [cohort, setCohort] = useState('')
    const [applied, setApplied] = useState({ days: 30, from: '', to: '', plan: '', cohort: '' })
    const [dimension, setDimension] = useState<'template_category' | 'template'>(
        'template_category'
    )
    const [data, setData] = useState<AdminAcademicFunnelResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
    const requestGeneration = useRef(0)

    const load = useCallback(async () => {
        const generation = ++requestGeneration.current
        setLoading(true)
        setError(null)
        try {
            const next = await apiClient.getAdminAcademicFunnel({
                days: applied.days,
                start_date: applied.from || undefined,
                end_date: applied.to || undefined,
                plan: applied.plan || undefined,
                cohort: applied.cohort || undefined,
                include_internal: includeInternal,
            })
            if (generation === requestGeneration.current) setData(next)
        } catch (err) {
            if (generation === requestGeneration.current) {
                setError(err instanceof Error ? err.message : String(err))
            }
        } finally {
            if (generation === requestGeneration.current) setLoading(false)
        }
    }, [applied, includeInternal])

    useEffect(() => {
        void load()
    }, [load])

    const applyPreset = (range: number) => {
        setDays(range)
        setFrom('')
        setTo('')
        setApplied(current => ({ ...current, days: range, from: '', to: '' }))
    }

    const conversionStage = useMemo(
        () => data?.funnel.find(stage => stage.key === 'conversions') ?? null,
        [data]
    )
    const suppressedTotal = data
        ? (data.suppressed_segments.template_category ?? 0) +
          (data.suppressed_segments.template ?? 0)
        : 0

    return (
        <section className="mt-6 overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
            <div className="border-b border-line px-5 py-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                    <div>
                        <h2 className="text-sm font-semibold text-fg">
                            Academic CV and publication adoption funnel
                        </h2>
                        <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
                            Academic CV creates, detection hits, conversions to industry (including
                            forced conversions), ORCID imports, failed ORCID fetches, publication
                            inserts and post-conversion outcomes by template and category. Aggregate
                            counts only — publication titles, authors, ORCID iDs, résumé content and
                            identities are never returned.
                        </p>
                    </div>
                    <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-[10px] font-semibold text-fg-3">
                        {data ? `${data.start_date} → ${data.end_date} · UTC` : 'Loading window…'}
                    </span>
                </div>

                <div className="mt-4 flex flex-wrap items-end gap-3">
                    <div
                        role="group"
                        aria-label="Academic funnel date range"
                        className="flex flex-wrap gap-1"
                    >
                        {RANGES.map(range => {
                            const active = !applied.from && !applied.to && applied.days === range
                            return (
                                <button
                                    key={range}
                                    type="button"
                                    aria-pressed={active}
                                    onClick={() => applyPreset(range)}
                                    className={`min-h-[36px] rounded border px-3 py-1.5 text-xs font-medium ${
                                        active
                                            ? 'border-accent text-accent-strong'
                                            : 'border-line text-fg-2 hover:bg-surface-2'
                                    }`}
                                >
                                    {range}d
                                </button>
                            )
                        })}
                    </div>
                    <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        From
                        <input
                            type="date"
                            aria-label="Academic funnel start date"
                            value={from}
                            onChange={event => setFrom(event.target.value)}
                            className="mt-1 block min-h-[36px] rounded border border-line bg-bg px-2 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        />
                    </label>
                    <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        To
                        <input
                            type="date"
                            aria-label="Academic funnel end date"
                            value={to}
                            onChange={event => setTo(event.target.value)}
                            className="mt-1 block min-h-[36px] rounded border border-line bg-bg px-2 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        />
                    </label>
                    <label className="min-w-[130px] text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        Plan
                        <input
                            type="text"
                            aria-label="Filter by plan"
                            placeholder="pro,team"
                            value={plan}
                            onChange={event => setPlan(event.target.value)}
                            className="mt-1 block w-full min-h-[36px] rounded border border-line bg-bg px-3 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        />
                    </label>
                    <label className="min-w-[130px] text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        Cohort
                        <input
                            type="text"
                            aria-label="Filter by signup cohort"
                            placeholder="2026-11"
                            value={cohort}
                            onChange={event => setCohort(event.target.value)}
                            className="mt-1 block w-full min-h-[36px] rounded border border-line bg-bg px-3 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        />
                    </label>
                    <button
                        type="button"
                        onClick={() => setApplied({ days, from, to, plan, cohort })}
                        disabled={loading}
                        className="min-h-[36px] rounded border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                    >
                        {loading ? 'Loading…' : 'Apply filters'}
                    </button>
                    <AdminCohortToggle
                        includeInternal={includeInternal}
                        onChange={setIncludeInternal}
                        cohort={data?.cohort}
                    />
                </div>

                {error && (
                    <p
                        role="alert"
                        className="mt-3 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err"
                    >
                        {error}
                    </p>
                )}
            </div>

            {data && (
                <>
                    <div className="grid gap-px border-b border-line bg-line sm:grid-cols-2 lg:grid-cols-5">
                        <MetricCard
                            label="Audience"
                            value={formatNumber(data.audience_users)}
                            detail="users in the selected plan/cohort"
                        />
                        <MetricCard
                            label="Forced conversions"
                            value={
                                conversionStage?.forced_count == null
                                    ? '—'
                                    : formatNumber(conversionStage.forced_count)
                            }
                            detail="included in conversion total"
                        />
                        <MetricCard
                            label="Failed ORCID fetches"
                            value={
                                data.orcid.failed_fetches == null
                                    ? '—'
                                    : formatNumber(data.orcid.failed_fetches)
                            }
                            detail={`${formatPercent(data.orcid.failure_rate)} failure rate`}
                        />
                        <MetricCard
                            label="Publication inserts"
                            value={
                                data.funnel.find(stage => stage.key === 'publication_inserts')
                                    ?.count == null
                                    ? '—'
                                    : formatNumber(
                                          data.funnel.find(
                                              stage => stage.key === 'publication_inserts'
                                          )?.count ?? 0
                                      )
                            }
                            detail="publications or ORCID entries inserted"
                        />
                        <MetricCard
                            label="Hidden segments"
                            value={formatNumber(suppressedTotal)}
                            detail={`below ${data.minimum_segment_size} users`}
                        />
                    </div>

                    {data.suppressed ? (
                        <div className="px-5 py-10 text-center text-sm text-fg-3">
                            The filtered audience has fewer than {data.minimum_segment_size} users,
                            so all academic funnel metrics are withheld.
                        </div>
                    ) : (
                        <>
                            <div className="grid gap-3 border-b border-line p-4 md:grid-cols-2 xl:grid-cols-5">
                                {data.funnel.map(stage => (
                                    <StageCard key={stage.key} stage={stage} />
                                ))}
                            </div>

                            <div className="grid gap-3 border-b border-line p-4 lg:grid-cols-2">
                                <article className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-4">
                                    <h3 className="text-sm font-semibold text-fg">
                                        ORCID fetch outcomes
                                    </h3>
                                    <div className="mt-3 grid grid-cols-2 gap-2">
                                        <MetricCard
                                            label="ORCID imports"
                                            value={formatNumber(data.orcid.imports ?? 0)}
                                            detail={`${formatNumber(data.orcid.import_users ?? 0)} distinct users`}
                                        />
                                        <MetricCard
                                            label="Failed ORCID fetches"
                                            value={formatNumber(data.orcid.failed_fetches ?? 0)}
                                            detail={`${formatNumber(data.orcid.failed_fetch_users ?? 0)} distinct users`}
                                        />
                                    </div>
                                    <p className="mt-2 text-[10px] text-fg-3">
                                        Only success/failure counts and bounded surface/reason
                                        labels are stored; ORCID iDs and publication metadata are
                                        never written to analytics.
                                    </p>
                                </article>
                                <article className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-4">
                                    <h3 className="text-sm font-semibold text-fg">
                                        Post-conversion outcomes
                                    </h3>
                                    <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4">
                                        <MetricCard
                                            label="Variants"
                                            value={formatNumber(
                                                data.post_conversion.converted_variants ?? 0
                                            )}
                                            detail={`${formatNumber(data.post_conversion.converted_users ?? 0)} users`}
                                        />
                                        <MetricCard
                                            label="Optimized"
                                            value={formatNumber(
                                                data.post_conversion.variants_optimized ?? 0
                                            )}
                                            detail={`${formatPercent(data.post_conversion.optimization_rate)} of variants`}
                                        />
                                        <MetricCard
                                            label="Compiled"
                                            value={formatNumber(
                                                data.post_conversion.variants_compiled ?? 0
                                            )}
                                            detail={`${formatPercent(data.post_conversion.compile_success_rate)} success`}
                                        />
                                        <MetricCard
                                            label="Compile failed"
                                            value={formatNumber(
                                                data.post_conversion.variants_with_failed_compile ??
                                                    0
                                            )}
                                            detail="variants with a failed compile"
                                        />
                                    </div>
                                </article>
                            </div>

                            <div className="flex flex-wrap items-center justify-between gap-3 border-b border-line px-5 py-3">
                                <div
                                    className="flex flex-wrap gap-1"
                                    role="tablist"
                                    aria-label="Academic funnel breakdown dimension"
                                >
                                    {DIMENSIONS.map(item => (
                                        <button
                                            key={item.id}
                                            type="button"
                                            role="tab"
                                            aria-selected={dimension === item.id}
                                            onClick={() => setDimension(item.id)}
                                            className={`rounded-md border px-3 py-1.5 text-xs font-medium ${
                                                dimension === item.id
                                                    ? 'border-accent text-accent-strong'
                                                    : 'border-line text-fg-3 hover:bg-surface-2'
                                            }`}
                                        >
                                            {item.label}
                                        </button>
                                    ))}
                                </div>
                                <span className="text-[10px] text-fg-3">
                                    {formatNumber(data.suppressed_segments[dimension] ?? 0)} hidden
                                    in{' '}
                                    {dimension === 'template_category' ? 'categories' : 'templates'}
                                    {data.suppression.complementary_applied
                                        ? ' · complementary suppression applied'
                                        : ''}
                                </span>
                            </div>

                            <div className="px-4 py-4">
                                <BreakdownTable
                                    rows={data.breakdowns[dimension] ?? []}
                                    dimension={dimension}
                                />
                            </div>

                            <div className="grid gap-2 border-t border-line px-5 py-3 text-[10px] text-fg-3 sm:grid-cols-2 lg:grid-cols-3">
                                <p>
                                    <span className="font-semibold text-fg-2">Conversions:</span>{' '}
                                    {formatNumber(data.reconciliation.conversion_events ?? 0)}{' '}
                                    records ·{' '}
                                    {formatNumber(data.reconciliation.matched_events ?? 0)} matched
                                    to created variants ·{' '}
                                    {formatNumber(data.reconciliation.forced_events ?? 0)} forced
                                </p>
                                <p>
                                    <span className="font-semibold text-fg-2">CV creates:</span>{' '}
                                    {formatNumber(data.reconciliation.template_linked_creates ?? 0)}{' '}
                                    template-linked ·{' '}
                                    {formatNumber(data.reconciliation.manual_creates ?? 0)} manual
                                </p>
                                <p>
                                    <span className="font-semibold text-fg-2">Unattributed:</span>{' '}
                                    {formatNumber(data.reconciliation.unattributed_events ?? 0)}{' '}
                                    events without an account
                                </p>
                            </div>
                        </>
                    )}

                    <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line px-5 py-3 text-[10px] text-fg-3">
                        <span>
                            Five-user suppression applies to template and category rows; whenever a
                            row is withheld, the smallest visible row in the same dimension is also
                            withheld. Small cohorts return no metrics.
                        </span>
                        <span>
                            Source: resumes, conversions, usage_analytics, optimizations and
                            compilations · aggregate counts only
                        </span>
                    </div>
                </>
            )}

            {!data && !error && (
                <div role="status" className="px-5 py-10 text-center text-sm text-fg-3">
                    Loading academic funnel…
                </div>
            )}
        </section>
    )
}
