'use client'

import { useCallback, useEffect, useState } from 'react'
import {
    apiClient,
    type AdminProviderStatusEntry,
    type AdminProviderStatusResponse,
    type AdminProviderStatusValue,
} from '@/lib/api-client'

const STATUS_TONE: Record<AdminProviderStatusValue, string> = {
    operational: 'border-ok/30 bg-ok/10 text-ok',
    degraded: 'border-warn/30 bg-warn/10 text-warn',
    outage: 'border-err/30 bg-err/10 text-err',
    maintenance: 'border-accent/30 bg-accent-soft text-accent-strong',
    unknown: 'border-line bg-surface-2 text-fg-3',
}

const STATUS_LABEL: Record<AdminProviderStatusValue, string> = {
    operational: 'Operational',
    degraded: 'Degraded',
    outage: 'Outage',
    maintenance: 'Maintenance',
    unknown: 'Unknown',
}

const DETAIL_LABEL: Record<string, string> = {
    feed_unavailable: 'No confirmed public feed',
    unavailable: 'Status feed unavailable',
    status_not_reported: 'Feed does not report current status',
}

export interface AdminProviderStatusProps {
    refreshKey?: number
    /** Testable override; production fetches the cached provider status snapshot. */
    snapshotOverride?: AdminProviderStatusResponse | null
}

function isMissingEndpoint(error: unknown): boolean {
    const message = error instanceof Error ? error.message : String(error)
    return /^HTTP 404\b/.test(message)
}

function formatAge(iso: string | null | undefined): string {
    if (!iso) return 'unknown age'
    const value = new Date(iso).getTime()
    if (!Number.isFinite(value)) return 'unknown age'
    const seconds = Math.max(0, Math.round((Date.now() - value) / 1000))
    if (seconds < 60) return 'just now'
    const minutes = Math.round(seconds / 60)
    if (minutes < 60) return `${minutes}m ago`
    const hours = Math.round(minutes / 60)
    if (hours < 48) return `${hours}h ago`
    return `${Math.round(hours / 24)}d ago`
}

function isSafeHttpsUrl(raw: string): boolean {
    if (!/^https:\/\//i.test(raw)) return false
    if (/[\s\u0000-\u001f\u007f]/.test(raw)) return false
    try {
        const parsed = new URL(raw)
        return parsed.protocol === 'https:' && !parsed.username && !parsed.password
    } catch {
        return false
    }
}

function safeHttpsUrl(value: string | null | undefined, fallback: string): string {
    const candidate = typeof value === 'string' ? value.trim() : ''
    if (candidate && isSafeHttpsUrl(candidate)) return candidate
    const fallbackValue = typeof fallback === 'string' ? fallback.trim() : ''
    if (fallbackValue && isSafeHttpsUrl(fallbackValue)) return fallbackValue
    return '#'
}

function statusClass(status: AdminProviderStatusValue): string {
    return STATUS_TONE[status] ?? STATUS_TONE.unknown
}

function IncidentList({
    incidents,
    scheduled,
    fallbackUrl,
}: {
    incidents: AdminProviderStatusEntry['incidents']
    scheduled?: boolean
    fallbackUrl: string
}) {
    if (incidents.length === 0) return null
    return (
        <div className="mt-2 border-t border-line pt-2">
            <p className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                {scheduled ? 'Scheduled maintenance' : 'Incidents'}
            </p>
            <ul className="mt-1 space-y-1">
                {incidents.map(incident => (
                    <li key={`${incident.title}:${incident.url}`} className="text-[11px]">
                        <a
                            href={safeHttpsUrl(incident.url, fallbackUrl)}
                            target="_blank"
                            rel="noreferrer"
                            className="font-medium text-accent-strong hover:underline"
                        >
                            {incident.title} ↗
                        </a>
                        {scheduled ? (
                            <span className="ml-1 rounded-full border border-accent/30 bg-accent-soft px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wider text-accent-strong">
                                Scheduled
                            </span>
                        ) : (
                            <span className="ml-1 text-fg-3">{incident.status}</span>
                        )}
                        {incident.updated_at ? (
                            <span className="ml-1 text-fg-3">
                                · {formatAge(incident.updated_at)}
                            </span>
                        ) : null}
                    </li>
                ))}
            </ul>
        </div>
    )
}

function ProviderCard({ provider }: { provider: AdminProviderStatusEntry }) {
    const pageUrl = safeHttpsUrl(provider.source_url, '#')
    const incidents = Array.isArray(provider.incidents) ? provider.incidents : []
    const scheduledMaintenances = Array.isArray(provider.scheduled_maintenances)
        ? provider.scheduled_maintenances
        : []
    const detail = provider.detail ? (DETAIL_LABEL[provider.detail] ?? 'Status unavailable') : null
    return (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-3">
            <div className="flex flex-wrap items-start justify-between gap-2">
                <div className="min-w-0">
                    <p className="truncate text-sm font-semibold text-fg">{provider.name}</p>
                    <a
                        href={pageUrl}
                        target="_blank"
                        rel="noreferrer"
                        className="text-[10px] font-medium text-accent-strong hover:underline"
                    >
                        Public status page ↗
                    </a>
                </div>
                <span
                    className={`rounded-full border px-2 py-0.5 text-[9px] font-semibold uppercase tracking-wider ${statusClass(provider.status)}`}
                >
                    {STATUS_LABEL[provider.status] ?? provider.status}
                </span>
            </div>

            <dl className="mt-2 grid grid-cols-2 gap-x-3 gap-y-1 text-[11px]">
                <div>
                    <dt className="text-fg-3">Last checked</dt>
                    <dd className="font-semibold text-fg">
                        <span title={provider.last_checked}>
                            {formatAge(provider.last_checked)}
                        </span>
                    </dd>
                </div>
                <div>
                    <dt className="text-fg-3">Last success</dt>
                    <dd className="font-semibold text-fg">
                        {provider.last_success ? (
                            <span title={provider.last_success}>
                                {formatAge(provider.last_success)}
                            </span>
                        ) : (
                            'never'
                        )}
                    </dd>
                </div>
            </dl>

            {detail && (
                <p className="mt-2 text-[11px] text-fg-3">
                    {detail}
                    {provider.status === 'unknown' ? ' · status unknown' : ''}
                </p>
            )}

            <IncidentList incidents={incidents} fallbackUrl={pageUrl} />
            <IncidentList incidents={scheduledMaintenances} scheduled fallbackUrl={pageUrl} />
        </div>
    )
}

export default function AdminProviderStatus({
    refreshKey = 0,
    snapshotOverride,
}: AdminProviderStatusProps) {
    const hasOverride = snapshotOverride !== undefined
    const [data, setData] = useState<AdminProviderStatusResponse | null>(snapshotOverride ?? null)
    const [error, setError] = useState<string | null>(null)
    const [loading, setLoading] = useState(!hasOverride)
    const [unavailable, setUnavailable] = useState(false)

    const load = useCallback(async () => {
        if (snapshotOverride !== undefined) {
            setData(snapshotOverride)
            setLoading(false)
            return
        }
        setLoading(true)
        setError(null)
        setUnavailable(false)
        try {
            setData(await apiClient.getAdminProviderStatuses())
        } catch (err) {
            if (isMissingEndpoint(err)) {
                setUnavailable(true)
            } else {
                setError(
                    err instanceof Error ? err.message : 'Provider statuses could not be loaded'
                )
            }
        } finally {
            setLoading(false)
        }
    }, [snapshotOverride])

    useEffect(() => {
        void load()
    }, [load, refreshKey])

    if (unavailable) return null

    const providers = Array.isArray(data?.providers) ? data.providers : []
    const needsAttention = providers.filter(
        provider => provider.status === 'degraded' || provider.status === 'outage'
    ).length
    const unknownCount = providers.filter(provider => provider.status === 'unknown').length
    const maintenanceCount = providers.filter(provider => provider.status === 'maintenance').length
    const allOperational =
        providers.length > 0 && providers.every(provider => provider.status === 'operational')

    return (
        <section
            aria-labelledby="admin-provider-status-heading"
            className="rounded-[var(--radius-lg)] border border-line bg-surface p-4"
        >
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <h3
                        id="admin-provider-status-heading"
                        className="text-sm font-semibold text-fg"
                    >
                        Provider status
                    </h3>
                    <p className="mt-1 text-xs text-fg-3">
                        Cached read-only public status feeds for Dodo, Modal, Neon, Upstash and
                        Resend. No credentials or customer data are sent.
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {data && (
                        <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-[10px] font-medium text-fg-3">
                            {data.cached ? 'Cached' : 'Fresh'} · {formatAge(data.generated_at)}
                        </span>
                    )}
                    {data && providers.length > 0 && needsAttention > 0 && (
                        <span className="rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn">
                            {needsAttention} need attention
                        </span>
                    )}
                    {data && providers.length > 0 && unknownCount > 0 && (
                        <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-fg-3">
                            {unknownCount} unknown
                        </span>
                    )}
                    {data && providers.length > 0 && maintenanceCount > 0 && (
                        <span className="rounded-full border border-accent/30 bg-accent-soft px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-accent-strong">
                            {maintenanceCount} maintenance
                        </span>
                    )}
                    {data && allOperational && (
                        <span className="rounded-full border border-ok/30 bg-ok/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-ok">
                            All reported providers healthy
                        </span>
                    )}
                </div>
            </div>

            {loading && !data && (
                <p role="status" className="mt-4 text-xs text-fg-3">
                    Loading provider statuses…
                </p>
            )}
            {error && (
                <div
                    role="alert"
                    className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
                >
                    {error}
                    {data ? ' Showing the last successful data.' : ''}
                </div>
            )}
            {data && providers.length === 0 && !error && (
                <p className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-3 text-xs text-fg-3">
                    No provider status feeds configured.
                </p>
            )}
            {providers.length > 0 && (
                <div className="mt-4 grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
                    {providers.map(provider => (
                        <ProviderCard key={provider.key} provider={provider} />
                    ))}
                </div>
            )}
        </section>
    )
}
