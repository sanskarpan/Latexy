'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
    apiClient,
    type AdminAtsCoverageIndustryRow,
    type AdminAtsCoverageProfileRow,
    type AdminAtsCoverageResponse,
    type AdminAtsCoverageStatus,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from './AdminCohortControl'
import { formatNumber } from '@/components/admin/admin-format'

const RANGES = [
    { days: 7, label: '7d' },
    { days: 30, label: '30d' },
    { days: 90, label: '90d' },
    { days: 365, label: '365d' },
] as const

const PLAN_OPTIONS = [
    { value: '', label: 'All plans' },
    { value: 'free', label: 'Free' },
    { value: 'basic', label: 'Basic' },
    { value: 'pro', label: 'Pro' },
    { value: 'byok', label: 'BYOK' },
    { value: 'team', label: 'Team' },
] as const

const STATUS_LABELS: Record<AdminAtsCoverageStatus, string> = {
    measured: 'Measured',
    insufficient_sample: 'Insufficient sample',
    not_instrumented: 'Not instrumented',
    no_analyses: 'No analyses',
}

const STATUS_STYLES: Record<AdminAtsCoverageStatus, string> = {
    measured: 'border-ok/30 bg-ok/10 text-ok',
    insufficient_sample: 'border-warn/30 bg-warn/10 text-warn',
    not_instrumented: 'border-line bg-surface-2/60 text-fg-3',
    no_analyses: 'border-line bg-surface-2/40 text-fg-3',
}

function formatPct(value: number | null | undefined): string {
    if (value == null || !Number.isFinite(Number(value))) return '—'
    return `${Number(value).toFixed(2)}%`
}

function formatScore(value: number | null | undefined): string {
    return value == null || !Number.isFinite(Number(value)) ? '—' : Number(value).toFixed(1)
}

function formatMetric(value: number | null | undefined): string {
    if (value == null || !Number.isFinite(Number(value))) return '—'
    return formatNumber(Number(value))
}

function MetricCard({
    label,
    value,
    detail,
}: {
    label: string
    value: string
    detail: string
}) {
    return (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
            <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">{label}</p>
            <p className="mt-1 text-lg font-semibold text-fg">{value}</p>
            <p className="text-[10px] text-fg-3">{detail}</p>
        </div>
    )
}

function StatusBadge({ status }: { status: AdminAtsCoverageStatus }) {
    return (
        <span
            className={`inline-flex rounded-full border px-2 py-0.5 text-[10px] font-medium ${STATUS_STYLES[status]}`}
        >
            {STATUS_LABELS[status]}
        </span>
    )
}

function CoverageTable({
    dimension,
    rows,
}: {
    dimension: 'industry' | 'profile'
    rows: Array<AdminAtsCoverageIndustryRow | AdminAtsCoverageProfileRow>
}) {
    return (
        <div className="mt-3 overflow-x-auto">
            <table className="w-full min-w-[900px] border-collapse text-sm">
                <caption className="sr-only">
                    ATS keyword coverage by {dimension}.
                </caption>
                <thead>
                    <tr className="border-b border-line text-left text-[10px] uppercase tracking-wider text-fg-3">
                        <th scope="col" className="px-2 py-2">{dimension}</th>
                        <th scope="col" className="px-2 py-2">Status</th>
                        <th scope="col" className="px-2 py-2 text-right">Analyses</th>
                        <th scope="col" className="px-2 py-2 text-right">Users</th>
                        <th scope="col" className="px-2 py-2 text-right">Mean score</th>
                        <th scope="col" className="px-2 py-2 text-right">Keyword hits</th>
                        <th scope="col" className="px-2 py-2 text-right">Keyword misses</th>
                        <th scope="col" className="px-2 py-2 text-right">Hit rate</th>
                        <th scope="col" className="px-2 py-2 text-right">Sample runs</th>
                    </tr>
                </thead>
                <tbody>
                    {rows.map(row => {
                        const key = dimension === 'industry'
                            ? (row as AdminAtsCoverageIndustryRow).industry
                            : (row as AdminAtsCoverageProfileRow).profile
                        return (
                            <tr key={key} className="border-b border-line/60 align-top">
                                <td className="px-2 py-2.5 text-xs">
                                    <p className="font-medium text-fg">{row.label}</p>
                                    <p className="text-[10px] text-fg-3">
                                        {key}
                                        {!row.supported ? ' · unmapped bucket' : ''}
                                        {!row.keyword_instrumented ? ' · no profile keywords' : ''}
                                    </p>
                                </td>
                                <td className="px-2 py-2.5">
                                    <StatusBadge status={row.coverage_status} />
                                    {row.suppressed && (
                                        <p className="mt-1 text-[10px] text-fg-3">
                                            {row.suppression_reasons.includes('complementary_suppression') ||
                                            row.suppression_reasons.includes('complement_cohort_below_minimum')
                                                ? 'Suppressed to prevent differencing'
                                                : 'Metrics hidden for small cohort'}
                                        </p>
                                    )}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                    {formatMetric(row.analyses)}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs text-fg-3">
                                    {formatMetric(row.distinct_users)}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs text-fg-3">
                                    {formatScore(row.mean_score)}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                    {formatMetric(row.keyword_hits)}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                    {formatMetric(row.keyword_misses)}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs font-semibold text-fg">
                                    {formatPct(row.keyword_hit_rate_pct)}
                                </td>
                                <td className="px-2 py-2.5 text-right text-xs text-fg-3">
                                    {formatMetric(row.keyword_sample_runs)}
                                </td>
                            </tr>
                        )
                    })}
                    {rows.length === 0 && (
                        <tr>
                            <td colSpan={9} className="px-2 py-8 text-center text-xs text-fg-3">
                                No aggregate {dimension} rows for this selection.
                            </td>
                        </tr>
                    )}
                </tbody>
            </table>
        </div>
    )
}

export default function AdminAtsCoverage() {
    const [days, setDays] = useState<number>(30)
    const [industry, setIndustry] = useState<string>('')
    const [profile, setProfile] = useState<string>('')
    const [plan, setPlan] = useState<string>('')
    const [industryInput, setIndustryInput] = useState<string>('')
    const [profileInput, setProfileInput] = useState<string>('')
    const [data, setData] = useState<AdminAtsCoverageResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
    const requestGeneration = useRef(0)

    const load = useCallback(async () => {
        const generation = ++requestGeneration.current
        setLoading(true)
        setError(null)
        try {
            const next = await apiClient.getAdminAtsCoverage({
                days,
                industry: industry || undefined,
                profile: profile || undefined,
                plan: plan || undefined,
                include_internal: includeInternal,
            })
            if (requestGeneration.current === generation) setData(next)
        } catch (err) {
            if (requestGeneration.current === generation) {
                setError(err instanceof Error ? err.message : 'Failed to load ATS keyword coverage')
            }
        } finally {
            if (requestGeneration.current === generation) setLoading(false)
        }
    }, [days, industry, profile, plan, includeInternal])

    useEffect(() => {
        void load()
        return () => {
            requestGeneration.current += 1
        }
    }, [load])

    const applyFilters = useCallback(() => {
        setIndustry(industryInput.trim().toLowerCase())
        setProfile(profileInput.trim().toLowerCase())
    }, [industryInput, profileInput])

    const totals = data?.totals
    const maxBucket = Math.max(
        ...(data?.totals.score_distribution ?? []).map(bucket => bucket.count),
        1,
    )

    return (
        <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="flex flex-wrap items-start justify-between gap-4">
                <div>
                    <h3 className="text-sm font-semibold text-fg">ATS industry keyword coverage</h3>
                    <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
                        Aggregate keyword coverage and score distribution across completed optimization
                        analyses by industry and profile. Keyword instrumentation stores counts only:
                        no job descriptions, keyword names, resume content or identities are stored or
                        returned. Rows with fewer than {data?.minimum_users ?? 5} distinct users or{' '}
                        {data?.minimum_keyword_runs ?? 5} keyword sample runs withhold metrics; totals
                        are withheld when any cohort is suppressed.
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <div
                        className="inline-flex rounded-[var(--radius-md)] border border-line bg-surface p-0.5"
                        role="group"
                        aria-label="ATS keyword coverage period"
                    >
                        {RANGES.map(range => (
                            <button
                                key={range.days}
                                type="button"
                                aria-pressed={days === range.days}
                                onClick={() => setDays(range.days)}
                                className={`rounded px-2.5 py-1.5 text-xs font-medium transition ${
                                    days === range.days
                                        ? 'bg-accent-soft text-accent-strong'
                                        : 'text-fg-3 hover:text-fg'
                                }`}
                            >
                                {range.label}
                            </button>
                        ))}
                    </div>
                    <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        Plan
                        <select
                            value={plan}
                            onChange={event => setPlan(event.target.value)}
                            className="mt-1 block rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        >
                            {PLAN_OPTIONS.map(option => (
                                <option key={option.value || 'all'} value={option.value}>
                                    {option.label}
                                </option>
                            ))}
                        </select>
                    </label>
                    <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        Industry
                        <input
                            value={industryInput}
                            onChange={event => setIndustryInput(event.target.value)}
                            maxLength={100}
                            placeholder="tech_saas"
                            className="mt-1 block w-36 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        />
                    </label>
                    <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                        Profile
                        <input
                            value={profileInput}
                            onChange={event => setProfileInput(event.target.value)}
                            maxLength={64}
                            placeholder="startup"
                            className="mt-1 block w-28 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                        />
                    </label>
                    <button
                        type="button"
                        onClick={applyFilters}
                        disabled={loading}
                        className="mt-4 rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
                    >
                        Apply
                    </button>
                    <button
                        type="button"
                        onClick={() => void load()}
                        disabled={loading}
                        className="mt-4 rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
                    >
                        {loading ? 'Refreshing…' : 'Refresh'}
                    </button>
                    <AdminCohortToggle
                        includeInternal={includeInternal}
                        onChange={setIncludeInternal}
                        cohort={data?.cohort}
                        className="mt-4"
                    />
                </div>
            </div>

            {error && (
                <div
                    role="alert"
                    className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
                >
                    {data ? 'Showing the last successful data. ' : ''}
                    {error}
                </div>
            )}

            {!data && loading ? (
                <div role="status" className="mt-6 text-center text-xs text-fg-3">
                    Loading ATS keyword coverage…
                </div>
            ) : data ? (
                <>
                    <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                        <MetricCard
                            label="Analyses"
                            value={formatMetric(totals?.analyses)}
                            detail={`${formatMetric(totals?.distinct_users)} distinct users`}
                        />
                        <MetricCard
                            label="Mean score"
                            value={formatScore(totals?.mean_score)}
                            detail={`Median ${formatScore(totals?.median_score)}`}
                        />
                        <MetricCard
                            label="Keyword hit rate"
                            value={formatPct(totals?.keyword_hit_rate_pct)}
                            detail={`${formatMetric(totals?.keyword_hits)} hits · ${formatMetric(totals?.keyword_misses)} misses`}
                        />
                        <MetricCard
                            label="Keyword sample runs"
                            value={formatMetric(totals?.keyword_sample_runs)}
                            detail={`${formatMetric(totals?.keyword_sample_users)} users · ${formatMetric(totals?.keyword_jd_runs)} with a job description`}
                        />
                    </div>

                    {data.suppressed && (
                        <div className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2 text-xs text-fg-3">
                            {data.suppression.filtered_suppressed
                                ? `This selection has fewer than ${data.minimum_users} distinct users or ${data.minimum_keyword_runs} keyword sample runs. Metrics and totals are withheld; widen the date range or change the filters.`
                                : data.suppression.filter_complement_suppression
                                  ? `Filtering this selection would expose an excluded cohort with fewer than ${data.minimum_users} distinct users or ${data.minimum_keyword_runs} keyword sample runs. Affected cells and report totals are withheld to prevent differencing.`
                                  : `Some cohorts have fewer than ${data.minimum_users} distinct users or ${data.minimum_keyword_runs} keyword sample runs. Their metrics and report totals are withheld to prevent differencing.`}
                        </div>
                    )}

                    <div className="mt-6">
                        <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                            Profile catalog
                        </h4>
                        <p className="mt-1 text-[10px] text-fg-3">
                            Static industry profiles and keyword vocabulary sizes. Keyword names are
                            never exposed; the general profile has no keyword vocabulary.
                        </p>
                        <div className="mt-3 grid gap-2 sm:grid-cols-2 lg:grid-cols-5">
                            {data.catalog.map(entry => (
                                <div
                                    key={entry.key}
                                    className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 px-3 py-2"
                                >
                                    <p className="text-xs font-medium text-fg">{entry.label}</p>
                                    <p className="text-[10px] text-fg-3">{entry.key}</p>
                                    <p className="mt-1 text-[10px] text-fg-2">
                                        {formatNumber(entry.keyword_count)} keywords · weight{' '}
                                        {entry.total_weight.toFixed(1)}
                                    </p>
                                    <p className="text-[10px] text-fg-3">
                                        {entry.keyword_instrumented
                                            ? 'Keyword-instrumented'
                                            : 'Not keyword-instrumented'}
                                    </p>
                                </div>
                            ))}
                        </div>
                    </div>

                    <div className="mt-6">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <div>
                                <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                                    Industry coverage
                                </h4>
                                <p className="mt-1 text-[10px] text-fg-3">
                                    {data.reconciliation.suppressed ||
                                    data.reconciliation.rows_scanned == null
                                        ? 'UTC days. Reconciliation counts are withheld while report metrics are suppressed for small cohorts.'
                                        : `UTC days. ${formatMetric(data.reconciliation.rows_scanned)} optimization rows scanned; ${formatMetric(data.reconciliation.included)} included; ${formatMetric(data.reconciliation.excluded_invalid)} invalid scores; ${formatMetric(data.reconciliation.keyword_events)} keyword events.`}
                                </p>
                            </div>
                            <p className="text-[10px] text-fg-3">
                                {formatNumber(data.suppression.suppressed_industry_rows)} suppressed industry
                                row(s)
                            </p>
                        </div>
                        <CoverageTable dimension="industry" rows={data.by_industry} />
                    </div>

                    <div className="mt-6">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                                Profile coverage
                            </h4>
                            <p className="text-[10px] text-fg-3">
                                {formatNumber(data.suppression.suppressed_profile_rows)} suppressed profile
                                row(s)
                            </p>
                        </div>
                        <CoverageTable dimension="profile" rows={data.by_profile} />
                    </div>

                    <div className="mt-6">
                        <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                            Score distribution
                        </h4>
                        {totals?.score_distribution.length ? (
                            <div className="mt-3 space-y-1.5">
                                {totals.score_distribution.map(bucket => (
                                    <div
                                        key={bucket.bucket}
                                        className="grid grid-cols-[56px_1fr_72px] items-center gap-2"
                                    >
                                        <span className="text-[10px] font-medium text-fg-3">
                                            {bucket.bucket}
                                        </span>
                                        <div className="flex items-center gap-2">
                                            <div className="h-2.5 flex-1 overflow-hidden rounded-sm bg-surface-2">
                                                <div
                                                    className="h-full bg-accent"
                                                    style={{ width: `${(bucket.count / maxBucket) * 100}%` }}
                                                />
                                            </div>
                                        </div>
                                        <span className="text-right text-[10px] tabular-nums text-fg-3">
                                            {formatNumber(bucket.count)} · {formatPct(bucket.pct)}
                                        </span>
                                    </div>
                                ))}
                            </div>
                        ) : (
                            <p className="mt-2 text-xs text-fg-3">
                                Score distribution is withheld or has no scored analyses for this selection.
                            </p>
                        )}
                    </div>

                    <div className="mt-4 grid gap-2 rounded-[var(--radius-md)] border border-line bg-surface-2/30 px-3 py-2.5 text-[10px] text-fg-3 sm:grid-cols-2">
                        <p>
                            {data.reconciliation.reconciled
                                ? 'Scanned rows reconcile to included, invalid-score, filtered, keyword-event and unlinked counts.'
                                : 'Reconciliation pending.'}{' '}
                            Unknown industry values are mapped to the unknown bucket rather than echoed.
                        </p>
                        <p>
                            {data.privacy.aggregate_only
                                ? 'Aggregate-only response: no per-user rows, job descriptions, keyword names, resume content or identities.'
                                : 'Privacy metadata unavailable.'}
                        </p>
                        {data.notes.map(note => (
                            <p key={note}>{note}</p>
                        ))}
                    </div>
                </>
            ) : null}
        </section>
    )
}
