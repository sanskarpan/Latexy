'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
    apiClient,
    type AdminChangelogAdoptionResponse,
    type AdminChangelogEntryRow,
} from '@/lib/api-client'
import { formatDateTime, formatNumber } from '@/components/admin/admin-format'

const RANGES = [7, 30, 90, 365] as const

function formatPercent(value: number | null | undefined): string {
    if (value == null || !Number.isFinite(value)) return '—'
    return `${value.toFixed(1)}%`
}

function featureAdoptionLabel(row: AdminChangelogEntryRow): string {
    const adoption = row.feature_adoption
    if (adoption.status === 'not_mapped') return 'Not mapped to a feature'
    if (adoption.status === 'not_instrumented') return 'Not instrumented'
    if (row.suppressed) return 'Suppressed (small cohort)'
    if (adoption.suppressed) return 'Suppressed (<5 adopters)'
    if (!row.feature_labels.length) return 'Not mapped to a feature'
    return `${formatNumber(adoption.adopted_visitors)} signed-in viewers · ${formatPercent(
        adoption.adoption_rate
    )}`
}

function SummaryCard({
    label,
    value,
    detail,
    tone,
}: {
    label: string
    value: string
    detail: string
    tone?: string
}) {
    return (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
            <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">{label}</p>
            <p className={`mt-1 text-lg font-semibold ${tone ?? 'text-fg'}`}>{value}</p>
            <p className="text-[10px] text-fg-3">{detail}</p>
        </div>
    )
}

export default function AdminChangelogAdoption() {
    const [days, setDays] = useState(30)
    const [from, setFrom] = useState('')
    const [to, setTo] = useState('')
    const [includeInternal, setIncludeInternal] = useState(false)
    const [data, setData] = useState<AdminChangelogAdoptionResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const requestGeneration = useRef(0)

    const params = useMemo(
        () => ({
            days,
            start_date: from || undefined,
            end_date: to || undefined,
            include_internal: includeInternal,
        }),
        [days, from, to, includeInternal]
    )

    const load = useCallback(async () => {
        const generation = ++requestGeneration.current
        setLoading(true)
        setError(null)
        try {
            const next = await apiClient.getAdminChangelogAdoption(params)
            if (generation === requestGeneration.current) setData(next)
        } catch (err) {
            if (generation === requestGeneration.current) {
                setError(
                    err instanceof Error ? err.message : 'Failed to load changelog adoption'
                )
            }
        } finally {
            if (generation === requestGeneration.current) setLoading(false)
        }
    }, [params])

    useEffect(() => {
        void load()
        return () => {
            requestGeneration.current += 1
        }
    }, [load])

    return (
        <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="flex flex-wrap items-start justify-between gap-4">
                <div>
                    <h3 className="text-sm font-semibold text-fg">Changelog adoption</h3>
                    <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
                        Consent-gated views, unique visitors and entry-link click-through on
                        /updates. Only aggregate counts from allowlisted entry ids are returned:
                        no user id, device fingerprint, email, IP address, user agent, title,
                        release-note text or URL is stored or shown. Entries with one to four
                        unique visitors, and click-only entries with no viewers, are suppressed.
                        For visible entries, click metrics are withheld for one to four clickers
                        and feature adoption is withheld for one to four adopting signed-in
                        viewers. Feature adoption is a same-window correlation among signed-in
                        viewers (anonymous viewers are excluded from both numerator and
                        denominator because first-party feature events carry only account
                        identity), not causal attribution; entries with no first-party feature
                        event are labelled explicitly. Accepted approximation: a visitor who
                        views anonymously and later signs in can count as two identities in the
                        same window.
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    <div
                        className="inline-flex rounded-[var(--radius-md)] border border-line bg-surface p-0.5"
                        role="group"
                        aria-label="Changelog adoption period"
                    >
                        {RANGES.map(range => (
                            <button
                                key={range}
                                type="button"
                                aria-pressed={days === range && !from && !to}
                                onClick={() => {
                                    setDays(range)
                                    setFrom('')
                                    setTo('')
                                }}
                                className={`rounded px-2.5 py-1.5 text-xs font-medium transition ${
                                    days === range && !from && !to
                                        ? 'bg-accent-soft text-accent-strong'
                                        : 'text-fg-3 hover:text-fg'
                                }`}
                            >
                                {range}d
                            </button>
                        ))}
                    </div>
                    <button
                        type="button"
                        onClick={() => void load()}
                        disabled={loading}
                        className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
                    >
                        {loading ? 'Refreshing…' : 'Refresh'}
                    </button>
                </div>
            </div>

            <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-5">
                <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                    From
                    <input
                        type="date"
                        value={from}
                        onChange={event => setFrom(event.target.value)}
                        className="mt-1 block w-full rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                    />
                </label>
                <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                    To
                    <input
                        type="date"
                        value={to}
                        onChange={event => setTo(event.target.value)}
                        className="mt-1 block w-full rounded-[var(--radius-md)] border border-line bg-surface px-2.5 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
                    />
                </label>
                <label className="flex items-end gap-2 pb-1.5 text-xs text-fg-2">
                    <input
                        type="checkbox"
                        checked={includeInternal}
                        onChange={event => setIncludeInternal(event.target.checked)}
                        className="h-3.5 w-3.5 rounded border-line"
                    />
                    Include internal/test accounts
                </label>
                <div className="self-end text-[10px] text-fg-3 sm:col-span-2">
                    {data ? `${data.start_date} → ${data.end_date} (UTC)` : 'Loading window…'}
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
                    Loading changelog adoption…
                </div>
            ) : data ? (
                <>
                    <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
                        <SummaryCard
                            label="Reported entries"
                            value={formatNumber(data.totals.reported_entries)}
                            detail={`${formatNumber(data.totals.entries)} in catalog`}
                        />
                        <SummaryCard
                            label="Views in range"
                            value={formatNumber(data.totals.views)}
                            detail="Reported entries only"
                        />
                        <SummaryCard
                            label="Link clicks in range"
                            value={formatNumber(data.totals.clicks)}
                            detail="Reported entries only"
                        />
                        <SummaryCard
                            label="Suppressed entries"
                            value={formatNumber(data.totals.suppressed_entries)}
                            detail={`Floor ${data.minimum_cohort_size} viewers/clickers`}
                            tone={data.totals.suppressed_entries > 0 ? 'text-warn' : undefined}
                        />
                    </div>

                    {data.suppressed && (
                        <div className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2 text-xs text-fg-3">
                            {data.suppressed_entries} entr{data.suppressed_entries === 1 ? 'y has' : 'ies have'}{' '}
                            a small cohort or click-only activity and {data.suppressed_entries === 1 ? 'its' : 'their'}{' '}
                            metrics are withheld. Withheld metrics are excluded from reported totals.
                        </div>
                    )}

                    <div className="mt-6 overflow-x-auto">
                        <table className="w-full min-w-[980px] border-collapse text-sm">
                            <caption className="sr-only">
                                Per-entry changelog views, unique visitors, click-through and
                                feature adoption for the selected UTC date range.
                            </caption>
                            <thead>
                                <tr className="border-b border-line text-left text-[10px] uppercase tracking-wider text-fg-3">
                                    <th scope="col" className="px-2 py-2">
                                        Entry
                                    </th>
                                    <th scope="col" className="px-2 py-2 text-right">
                                        Views
                                    </th>
                                    <th scope="col" className="px-2 py-2 text-right">
                                        Unique visitors
                                    </th>
                                    <th scope="col" className="px-2 py-2 text-right">
                                        Clicks
                                    </th>
                                    <th scope="col" className="px-2 py-2 text-right">
                                        Click-through
                                    </th>
                                    <th scope="col" className="px-2 py-2">
                                        Feature adoption (signed-in viewers)
                                    </th>
                                    <th scope="col" className="px-2 py-2">
                                        Last event
                                    </th>
                                </tr>
                            </thead>
                            <tbody>
                                {data.entries.map(row => (
                                    <tr
                                        key={row.entry_id}
                                        className="border-b border-line/60 align-top"
                                    >
                                        <td className="px-2 py-2.5">
                                            <div className="flex flex-wrap items-center gap-1.5">
                                                <span className="text-sm font-medium text-fg">
                                                    {row.title}
                                                </span>
                                                {row.state === 'suppressed' && (
                                                    <span className="rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-warn">
                                                        Suppressed
                                                    </span>
                                                )}
                                                {row.state === 'no_activity' && (
                                                    <span className="rounded-full border border-line bg-surface-2/40 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                                                        No activity
                                                    </span>
                                                )}
                                            </div>
                                            <p className="mt-0.5 text-[10px] text-fg-3">
                                                {row.release_date} · {row.entry_id}
                                            </p>
                                        </td>
                                        <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                            {row.views == null ? '—' : formatNumber(row.views)}
                                        </td>
                                        <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                            {row.unique_visitors == null
                                                ? '—'
                                                : formatNumber(row.unique_visitors)}
                                        </td>
                                        <td className="px-2 py-2.5 text-right text-xs text-fg-2">
                                            {row.clicks == null ? '—' : formatNumber(row.clicks)}
                                        </td>
                                        <td className="px-2 py-2.5 text-right text-xs font-semibold text-fg">
                                            {formatPercent(row.click_through_rate)}
                                        </td>
                                        <td className="px-2 py-2.5 text-xs text-fg-2">
                                            <div className="font-medium text-fg">
                                                {featureAdoptionLabel(row)}
                                            </div>
                                            <p className="mt-0.5 text-[10px] text-fg-3">
                                                {row.feature_adoption.status === 'instrumented' &&
                                                row.feature_labels.length
                                                    ? row.feature_labels.join(', ')
                                                    : row.feature_adoption.reason ??
                                                      (row.feature_labels.length
                                                          ? row.feature_labels.join(', ')
                                                          : row.feature_keys.length
                                                            ? row.feature_keys.join(', ')
                                                            : 'No mapped feature')}
                                            </p>
                                        </td>
                                        <td className="px-2 py-2.5 text-xs text-fg-2">
                                            {row.last_event_at
                                                ? formatDateTime(row.last_event_at)
                                                : '—'}
                                        </td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>

                    <p className="mt-4 text-[10px] leading-relaxed text-fg-3">
                        Aggregates only. Views are recorded at most once per entry per page load
                        and clicks once per linked entry per page load. Click-through is unique
                        clickers divided by unique visitors and is withheld for one to four
                        clickers. Feature adoption is limited to signed-in viewers. Source rows
                        exclude IP address and user agent; suppressed and withheld metrics are
                        excluded from reported totals so suppressed cohort numbers cannot be
                        derived from them.
                    </p>
                </>
            ) : null}
        </section>
    )
}
