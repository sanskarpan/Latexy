'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
    apiClient,
    type AdminPdfAccessibilityMetrics,
    type AdminPdfAccessibilityResponse,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from '@/components/admin/AdminCohortControl'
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
    { value: 'anonymous', label: 'Anonymous' },
] as const

const ISSUE_FALLBACK_URL = 'https://github.com/sanskarpan/Latexy/issues/1288'

function failureSummary(metrics: AdminPdfAccessibilityMetrics): string {
    if (metrics.failure_reasons.length === 0) return '—'
    return metrics.failure_reasons
        .map(item => `${item.reason} (${formatNumber(item.count)})`)
        .join(', ')
}

function taggingFallbackSummary(metrics: AdminPdfAccessibilityMetrics): string {
    if (metrics.tagging_fallback_reasons.length === 0) return '—'
    return metrics.tagging_fallback_reasons
        .map(item => `${item.reason} (${formatNumber(item.count)})`)
        .join(', ')
}

function compilerSummary(metrics: AdminPdfAccessibilityMetrics): string {
    if (metrics.compiler_versions.length === 0) return '—'
    return metrics.compiler_versions
        .map(item => {
            if (item.compiler === 'other') {
                return `${item.label || 'Other (folded buckets under 5)'} (${formatNumber(item.compilations)})`
            }
            const version = item.compiler_version ? ` ${item.compiler_version}` : ''
            return `${item.compiler}${version} (${formatNumber(item.compilations)})`
        })
        .join(', ')
}

function formatMaybeNumber(value: number | null): string {
    return value === null ? 'Withheld' : formatNumber(value)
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

function Distribution({
    title,
    entries,
}: {
    title: string
    entries: Array<{ label: string; value: number }>
}) {
    return (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 px-3 py-2.5">
            <h4 className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                {title}
            </h4>
            <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-xs">
                {entries.map(entry => (
                    <div key={entry.label} className="flex items-baseline justify-between gap-2">
                        <dt className="text-fg-3">{entry.label}</dt>
                        <dd className="font-medium text-fg">{formatNumber(entry.value)}</dd>
                    </div>
                ))}
            </dl>
        </div>
    )
}

function AccessibilityRowsTable<T extends AdminPdfAccessibilityMetrics>({
    caption,
    rows,
    labelHeader,
    rowLabel,
}: {
    caption: string
    rows: T[]
    labelHeader: string
    rowLabel: (row: T) => string
}) {
    return (
        <div className="overflow-x-auto">
            <table className="w-full min-w-[1180px] border-collapse text-sm">
                <caption className="sr-only">{caption}</caption>
                <thead>
                    <tr className="border-b border-line text-left text-[10px] uppercase tracking-wider text-fg-3">
                        <th scope="col" className="px-2 py-2">{labelHeader}</th>
                        <th scope="col" className="px-2 py-2 text-right">Compiles</th>
                        <th scope="col" className="px-2 py-2 text-right">Tagged yes / no / unknown</th>
                        <th scope="col" className="px-2 py-2 text-right">
                            Structure present / missing / unknown
                        </th>
                        <th scope="col" className="px-2 py-2 text-right">
                            PDF/UA pass / fail / not validated / unavailable
                        </th>
                        <th scope="col" className="px-2 py-2 text-right">Validator veraPDF / none</th>
                        <th scope="col" className="px-2 py-2 text-right">Language present / missing</th>
                        <th scope="col" className="px-2 py-2 text-right">Tagging applied / fallback / not requested</th>
                        <th scope="col" className="px-2 py-2">Tagging fallbacks</th>
                        <th scope="col" className="px-2 py-2">Failure reasons</th>
                        <th scope="col" className="px-2 py-2">Compiler / version</th>
                    </tr>
                </thead>
                <tbody>
                    {rows.map(row => (
                        <tr key={rowLabel(row)} className="border-b border-line/60 align-top">
                            <td className="px-2 py-2.5 text-xs font-medium text-fg">
                                {rowLabel(row)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.compilations)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.tagged.yes)} / {formatNumber(row.tagged.no)} /{' '}
                                {formatNumber(row.tagged.unknown)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.structure_tree.present)} /{' '}
                                {formatNumber(row.structure_tree.missing)} /{' '}
                                {formatNumber(row.structure_tree.unknown)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.pdfua_status.pass)} /{' '}
                                {formatNumber(row.pdfua_status.fail)} /{' '}
                                {formatNumber(row.pdfua_status.not_validated)} /{' '}
                                {formatNumber(row.pdfua_status.unavailable)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.validator.verapdf)} /{' '}
                                {formatNumber(row.validator.none)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.language.present)} /{' '}
                                {formatNumber(row.language.missing)}
                            </td>
                            <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                {formatNumber(row.tagging_status.applied)} /{' '}
                                {formatNumber(row.tagging_status.fallback)} /{' '}
                                {formatNumber(row.tagging_status.not_requested)}
                            </td>
                            <td className="px-2 py-2.5 text-xs text-fg-3">
                                {taggingFallbackSummary(row)}
                            </td>
                            <td className="px-2 py-2.5 text-xs text-fg-3">
                                {failureSummary(row)}
                            </td>
                            <td className="px-2 py-2.5 text-xs text-fg-3">
                                {compilerSummary(row)}
                            </td>
                        </tr>
                    ))}
                    {rows.length === 0 && (
                        <tr>
                            <td
                                colSpan={11}
                                className="px-2 py-8 text-center text-xs text-fg-3"
                            >
                                No visible aggregate rows for this selection.
                            </td>
                        </tr>
                    )}
                </tbody>
            </table>
        </div>
    )
}

export function AdminPdfAccessibilityView({
    data,
}: {
    data: AdminPdfAccessibilityResponse
}) {
    const issueUrl = data.issue_url || ISSUE_FALLBACK_URL
    const issueReference = data.issue_reference || '#1288'
    const totals = data.totals
    return (
        <section
            aria-labelledby="pdf-accessibility-heading"
            className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
        >
            <div className="flex flex-wrap items-start justify-between gap-4">
                <div>
                    <div className="flex flex-wrap items-center gap-2">
                        <h3
                            id="pdf-accessibility-heading"
                            className="text-sm font-semibold text-fg"
                        >
                            PDF accessibility and tagging status
                        </h3>
                        <span className="rounded-full border border-warn/40 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-warn">
                            {data.labels?.experimental || 'Experimental'}
                        </span>
                    </div>
                    <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
                        {data.labels?.unvalidated || 'Experimental — not validated as PDF/UA'}.
                        Tagging, structure tree, language and validator status are compile-time
                        diagnostic metadata, not a PDF/UA compliance claim. Only a persisted
                        validator result supports a PDF/UA pass or fail. Tracked in{' '}
                        <a
                            href={issueUrl}
                            target="_blank"
                            rel="noreferrer"
                            className="font-medium text-accent-strong underline underline-offset-2"
                        >
                            {issueReference}
                        </a>
                        .
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <span className="text-[10px] text-fg-3" data-testid="pdf-a11y-period">
                        {data.period.start.slice(0, 10)} → {data.period.end.slice(0, 10)} UTC
                        (half-open)
                    </span>
                </div>
            </div>

            <p className="mt-2 text-[10px] leading-relaxed text-fg-3">{data.disclosure}</p>

            <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-5">
                <MetricCard
                    label="Compilations"
                    value={formatNumber(totals.compilations)}
                    detail="Joined compilations in period"
                />
                <MetricCard
                    label="Tagged yes"
                    value={formatNumber(totals.tagged.yes)}
                    detail="Catalog declares /MarkInfo /Marked true"
                />
                <MetricCard
                    label="Tagged no"
                    value={formatNumber(totals.tagged.no)}
                    detail="Parsed catalog lacks tagging markers"
                />
                <MetricCard
                    label="Tagged unknown"
                    value={formatNumber(totals.tagged.unknown)}
                    detail="Unparseable catalog or missing report (not fail)"
                />
                <MetricCard
                    label="PDF/UA pass"
                    value={formatNumber(totals.pdfua_status.pass)}
                    detail="Only with persisted validator result"
                />
                <MetricCard
                    label="PDF/UA fail"
                    value={formatNumber(totals.pdfua_status.fail)}
                    detail="Validator reported failures"
                />
                <MetricCard
                    label="Not validated"
                    value={formatNumber(totals.pdfua_status.not_validated)}
                    detail="No validator evidence — not a pass"
                />
                <MetricCard
                    label="Validator unavailable"
                    value={formatNumber(totals.pdfua_status.unavailable)}
                    detail="Inspection or validation could not complete"
                />
                <MetricCard
                    label="Language present"
                    value={formatNumber(totals.language.present)}
                    detail={`${formatNumber(totals.language.missing)} missing or invalid`}
                />
                <MetricCard
                    label="Structure tree present"
                    value={formatNumber(totals.structure_tree.present)}
                    detail={`${formatNumber(totals.structure_tree.missing)} missing, ${formatNumber(totals.structure_tree.unknown)} unknown`}
                />
                <MetricCard
                    label="Tagging applied"
                    value={formatNumber(totals.tagging_status.applied)}
                    detail="Tagged yes + structure tree present"
                />
                <MetricCard
                    label="Tagging fallback"
                    value={formatNumber(totals.tagging_status.fallback)}
                    detail={`${formatNumber(totals.tagging_status.not_requested)} not requested`}
                />
            </div>

            {data.suppressed && (
                <div className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2 text-xs text-fg-3">
                    Metrics suppressed: this selection contains fewer than{' '}
                    {data.minimum_compilations} compilations or includes a hidden template/plan
                    group. Complementary suppression prevents isolating hidden groups. Widen the
                    date range or change the plan or template filter.
                </div>
            )}

            <div className="mt-4 grid gap-2 md:grid-cols-2 xl:grid-cols-4">
                <Distribution
                    title="Tagging"
                    entries={[
                        { label: 'Yes', value: totals.tagged.yes },
                        { label: 'No', value: totals.tagged.no },
                        { label: 'Unknown', value: totals.tagged.unknown },
                    ]}
                />
                <Distribution
                    title="Structure tree"
                    entries={[
                        { label: 'Present', value: totals.structure_tree.present },
                        { label: 'Missing', value: totals.structure_tree.missing },
                        { label: 'Unknown', value: totals.structure_tree.unknown },
                    ]}
                />
                <Distribution
                    title="PDF/UA validator result"
                    entries={[
                        { label: 'Pass', value: totals.pdfua_status.pass },
                        { label: 'Fail', value: totals.pdfua_status.fail },
                        { label: 'Not validated', value: totals.pdfua_status.not_validated },
                        { label: 'Unavailable', value: totals.pdfua_status.unavailable },
                        { label: 'Validator: veraPDF', value: totals.validator.verapdf },
                        { label: 'Validator: none', value: totals.validator.none },
                    ]}
                />
                <Distribution
                    title="Language metadata"
                    entries={[
                        { label: 'Present', value: totals.language.present },
                        { label: 'Missing', value: totals.language.missing },
                        ...totals.language.languages.map(item => ({
                            label: item.label || item.language,
                            value: item.compilations,
                        })),
                    ]}
                />
                <Distribution
                    title="Tagging status"
                    entries={[
                        { label: 'Applied', value: totals.tagging_status.applied },
                        { label: 'Fallback', value: totals.tagging_status.fallback },
                        { label: 'Not requested', value: totals.tagging_status.not_requested },
                    ]}
                />
            </div>

            <div className="mt-4 grid gap-2 rounded-[var(--radius-md)] border border-line bg-surface-2/30 px-3 py-2.5 text-[10px] text-fg-3 md:grid-cols-2">
                <div>
                    <p className="font-semibold uppercase tracking-wider text-fg-3">
                        Failure reasons
                    </p>
                    {totals.failure_reasons.length === 0 ? (
                        <p className="mt-1">No failure reasons recorded for visible compilations.</p>
                    ) : (
                        <ul className="mt-1 space-y-0.5">
                            {totals.failure_reasons.map(item => (
                                <li key={item.reason}>
                                    {item.reason}: {formatNumber(item.count)} — {item.label}
                                </li>
                            ))}
                        </ul>
                    )}
                </div>
                <div>
                    <p className="font-semibold uppercase tracking-wider text-fg-3">
                        Tagging fallback reasons
                    </p>
                    {totals.tagging_fallback_reasons.length === 0 ? (
                        <p className="mt-1">No tagging fallback reasons recorded for visible compilations.</p>
                    ) : (
                        <ul className="mt-1 space-y-0.5">
                            {totals.tagging_fallback_reasons.map(item => (
                                <li key={item.reason}>
                                    {item.reason}: {formatNumber(item.count)} — {item.label}
                                </li>
                            ))}
                        </ul>
                    )}
                </div>
                <div>
                    <p className="font-semibold uppercase tracking-wider text-fg-3">
                        Compiler / version / engine fingerprint
                    </p>
                    {totals.compiler_versions.length === 0 ? (
                        <p className="mt-1">No compiler identity recorded.</p>
                    ) : (
                        <ul className="mt-1 space-y-0.5">
                            {totals.compiler_versions.map(item => (
                                <li key={`${item.compiler}|${item.compiler_version}|${item.engine_fingerprint}`}>
                                    {item.compiler === 'other'
                                        ? item.label || 'Other (folded buckets under 5)'
                                        : item.compiler}
                                    {item.compiler !== 'other' && item.compiler_version
                                        ? ` v${item.compiler_version}`
                                        : ''}
                                    : {formatNumber(item.compilations)} compile(s)
                                    {item.compiler !== 'other' && item.engine_fingerprint
                                        ? ` — engine ${item.engine_fingerprint}`
                                        : ''}
                                </li>
                            ))}
                        </ul>
                    )}
                </div>
            </div>

            <div className="mt-6">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                    By template and plan
                </h4>
                <p className="mt-1 text-[10px] text-fg-3">
                    Template/plan groups with fewer than {data.minimum_compilations} compilations
                    are suppressed. Hidden groups: {formatNumber(data.suppression.hidden_groups)}.
                </p>
                <div className="mt-3">
                    <AccessibilityRowsTable
                        caption="PDF accessibility by template and plan."
                        rows={data.groups}
                        labelHeader="Template / plan"
                        rowLabel={row => `${row.template_label} · ${row.plan}`}
                    />
                </div>
            </div>

            <div className="mt-6">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                    By template
                </h4>
                {data.suppression.hidden_templates > 0 && (
                    <p className="mt-1 text-[10px] text-fg-3">
                        {formatNumber(data.suppression.hidden_templates)} template row(s) hidden
                        under the {data.minimum_compilations}-compilation rule.
                    </p>
                )}
                <div className="mt-3">
                    <AccessibilityRowsTable
                        caption="PDF accessibility by template."
                        rows={data.by_template}
                        labelHeader="Template"
                        rowLabel={row => row.template_label}
                    />
                </div>
            </div>

            <div className="mt-6">
                <h4 className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                    By plan
                </h4>
                {data.suppression.hidden_plans > 0 && (
                    <p className="mt-1 text-[10px] text-fg-3">
                        {formatNumber(data.suppression.hidden_plans)} plan row(s) hidden under the{' '}
                        {data.minimum_compilations}-compilation rule.
                    </p>
                )}
                <div className="mt-3">
                    <AccessibilityRowsTable
                        caption="PDF accessibility by plan."
                        rows={data.by_plan}
                        labelHeader="Plan"
                        rowLabel={row => row.plan}
                    />
                </div>
            </div>

            <div className="mt-4 grid gap-2 rounded-[var(--radius-md)] border border-line bg-surface-2/30 px-3 py-2.5 text-[10px] text-fg-3 md:grid-cols-2">
                <p>
                    Reconciliation: {formatMaybeNumber(data.reconciliation.rows_scanned)} rows
                    scanned, {formatMaybeNumber(data.reconciliation.missing_reports)} missing
                    reports, {formatMaybeNumber(data.reconciliation.invalid_reports)} invalid
                    reports. {data.reconciliation.source}. Language and compiler buckets under{' '}
                    {data.suppression.folded_bucket_threshold ?? data.minimum_compilations}{' '}
                    compilations are folded into an explicit other bucket.
                </p>
                <p>
                    {data.retention?.note ||
                        'Accessibility status is stored durably on compilation records; older compilations report unknown/missing.'}
                </p>
                <p>
                    Only aggregate counts are read. No PDF bytes, extracted text, résumé or LaTeX
                    content, per-user rows or document identifiers are stored or returned.
                </p>
                <p>
                    Tagging <strong>unknown</strong> is distinct from <strong>no</strong>, and
                    PDF/UA <strong>not validated</strong> or <strong>unavailable</strong> is
                    never treated as a pass.
                </p>
                <p className="md:col-span-2">
                    Definitions:{' '}
                    {Object.entries(data.definitions)
                        .map(([key, value]) => `${key}: ${value}`)
                        .join(' ')}
                </p>
                <ul className="space-y-0.5 md:col-span-2">
                    {data.notes.map(note => (
                        <li key={note}>{note}</li>
                    ))}
                </ul>
            </div>
        </section>
    )
}

export default function AdminPdfAccessibility() {
    const [days, setDays] = useState<number>(30)
    const [plan, setPlan] = useState<string>('')
    const [templateInput, setTemplateInput] = useState<string>('')
    const [templateId, setTemplateId] = useState<string>('')
    const [data, setData] = useState<AdminPdfAccessibilityResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
    const requestGeneration = useRef(0)

    const load = useCallback(async () => {
        const generation = ++requestGeneration.current
        setLoading(true)
        setError(null)
        try {
            const next = await apiClient.getAdminPdfAccessibility({
                days,
                plan: plan || undefined,
                template_id: templateId || undefined,
                include_internal: includeInternal,
            })
            if (requestGeneration.current === generation) setData(next)
        } catch (err) {
            if (requestGeneration.current === generation) {
                setError(err instanceof Error ? err.message : 'Failed to load PDF accessibility status')
            }
        } finally {
            if (requestGeneration.current === generation) setLoading(false)
        }
    }, [days, plan, templateId, includeInternal])

    useEffect(() => {
        void load()
        return () => {
            requestGeneration.current += 1
        }
    }, [load])

    return (
        <div className="space-y-3">
            <div className="flex flex-wrap items-end gap-2 rounded-[var(--radius-lg)] border border-line bg-surface px-4 py-3">
                <div
                    className="inline-flex rounded-[var(--radius-md)] border border-line bg-surface p-0.5"
                    role="group"
                    aria-label="PDF accessibility period"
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
                    Template ID
                    <input
                        value={templateInput}
                        onChange={event => setTemplateInput(event.target.value)}
                        maxLength={64}
                        placeholder="UUID"
                        className="mt-1 block w-48 rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                    />
                </label>
                <button
                    type="button"
                    onClick={() => setTemplateId(templateInput.trim())}
                    disabled={loading}
                    className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
                >
                    Apply
                </button>
                <button
                    type="button"
                    onClick={() => void load()}
                    disabled={loading}
                    className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
                >
                    {loading ? 'Refreshing…' : 'Refresh'}
                </button>
                <AdminCohortToggle
                    includeInternal={includeInternal}
                    onChange={setIncludeInternal}
                    cohort={data?.cohort}
                />
            </div>

            {error && (
                <div
                    role="alert"
                    className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
                >
                    {data ? 'Showing the last successful data. ' : ''}
                    {error}
                </div>
            )}

            {!data && loading ? (
                <div role="status" className="rounded-[var(--radius-lg)] border border-line bg-surface p-6 text-center text-xs text-fg-3">
                    Loading PDF accessibility status…
                </div>
            ) : data ? (
                <AdminPdfAccessibilityView data={data} />
            ) : null}
        </div>
    )
}
