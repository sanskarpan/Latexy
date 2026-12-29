'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
    apiClient,
    type AdminCredentialHealthResponse,
    type AdminCredentialHealthStatus,
    type AdminCredentialMode,
    type AdminCredentialProviderHealth,
    type AdminCredentialRotationStatus,
    type AdminCredentialWebhookStatus,
} from '@/lib/api-client'
import { formatDateTime, formatNumber } from './admin-format'

const STATUS_COPY: Record<
    AdminCredentialHealthStatus,
    { label: string; tone: string }
> = {
    ok: { label: 'Healthy', tone: 'border-ok/30 bg-ok/10 text-ok' },
    configured_unverified: {
        label: 'Configured, unverified',
        tone: 'border-line bg-surface-2 text-fg-2',
    },
    missing: { label: 'Missing', tone: 'border-err/30 bg-err/10 text-err' },
    incomplete: {
        label: 'Incomplete',
        tone: 'border-warn/30 bg-warn/10 text-warn',
    },
    validation_failed: {
        label: 'Validation failed',
        tone: 'border-err/30 bg-err/10 text-err',
    },
    rotation_due: {
        label: 'Rotation due',
        tone: 'border-warn/30 bg-warn/10 text-warn',
    },
    expired: { label: 'Expired', tone: 'border-err/30 bg-err/10 text-err' },
    unknown: { label: 'Unknown', tone: 'border-line bg-surface-2 text-fg-3' },
}

const MODE_LABEL: Record<AdminCredentialMode, string> = {
    test: 'Test',
    live: 'Live',
    not_applicable: 'Not applicable',
}

const WEBHOOK_COPY: Record<AdminCredentialWebhookStatus, string> = {
    configured: 'Configured, unverified',
    unconfigured: 'Unconfigured',
    verified: 'Verified',
    not_applicable: 'Not applicable',
}

const ROTATION_COPY: Record<AdminCredentialRotationStatus, string> = {
    ok: 'Current',
    rotation_due: 'Rotation due',
    expired: 'Expired',
    unknown: 'Unknown',
}

function Metric({ label, value, detail }: { label: string; value: string; detail?: string }) {
    return (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
            <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">
                {label}
            </p>
            <p className="mt-1 text-xl font-semibold text-fg">{value}</p>
            {detail && <p className="mt-0.5 text-[10px] text-fg-3">{detail}</p>}
        </div>
    )
}

export function ProviderRow({ row }: { row: AdminCredentialProviderHealth }) {
    const statusCopy = STATUS_COPY[row.status]
    const rotation = row.rotation
    const webhook = row.webhook_verification
    const usage = row.usage_evidence
    return (
        <tr className="border-t border-line align-top">
            <th scope="row" className="px-3 py-2 text-left font-medium text-fg">
                <span className="block">{row.display_name}</span>
                <span className="mt-0.5 block font-mono text-[10px] font-normal text-fg-3">
                    {row.provider} · {row.category}
                </span>
                {row.missing_components.length > 0 && (
                    <span className="mt-1 block text-[10px] font-normal text-warn">
                        Missing: {row.missing_components.join(', ')}
                    </span>
                )}
            </th>
            <td className="px-3 py-2 text-fg-2">
                {row.configured ? 'Yes' : 'No'}
                <span className="mt-1 block text-[10px] text-fg-3">
                    {row.components
                        .map(component =>
                            `${component.name}: ${component.configured ? 'yes' : 'no'}`,
                        )
                        .join(' · ')}
                </span>
            </td>
            <td className="px-3 py-2 text-fg-2">{MODE_LABEL[row.mode]}</td>
            <td className="px-3 py-2">
                <span
                    className={`inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${statusCopy.tone}`}
                >
                    {statusCopy.label}
                </span>
            </td>
            <td className="px-3 py-2 text-[11px] text-fg-3">
                <span className="block text-fg-2">
                    {row.last_successful_validation
                        ? formatDateTime(row.last_successful_validation)
                        : 'Never validated'}
                </span>
                <span className="mt-0.5 block">
                    Source: {row.last_validation_source}
                </span>
                {row.last_validation_failure && (
                    <span className="mt-0.5 block">
                        Last failure: {formatDateTime(row.last_validation_failure)}
                    </span>
                )}
                {row.recent_failure_count > 0 && (
                    <span className="mt-0.5 block">
                        {formatNumber(row.recent_failure_count)} failure
                        {row.recent_failure_count === 1 ? '' : 's'}
                        {row.failure_classes.length > 0
                            ? ` · ${row.failure_classes
                                  .map(item => `${item.class}: ${item.count}`)
                                  .join(', ')}`
                            : ''}
                    </span>
                )}
                <span className="mt-1 block border-t border-line pt-1">
                    Usage evidence ({formatNumber(usage.window_days)}d, informational
                    only): {formatNumber(usage.success_count)} ok ·{' '}
                    {formatNumber(usage.error_count)} errors
                </span>
                {usage.error_classes.length > 0 && (
                    <span className="mt-0.5 block">
                        {usage.error_classes
                            .map(item => `${item.class}: ${item.count}`)
                            .join(', ')}
                    </span>
                )}
                <span className="mt-0.5 block text-[10px]">{usage.note}</span>
            </td>
            <td className="px-3 py-2 text-[11px] text-fg-3">
                <span className="block text-fg-2">
                    {ROTATION_COPY[rotation.rotation_status]}
                    {rotation.key_age_days != null
                        ? ` · ${formatNumber(rotation.key_age_days)}d old`
                        : ' · age unknown'}
                </span>
                <span className="mt-0.5 block">
                    Max {rotation.max_age_days}d · {rotation.rotation_source}
                </span>
                {rotation.rotation_due_at && (
                    <span className="mt-0.5 block">
                        Due: {formatDateTime(rotation.rotation_due_at)}
                    </span>
                )}
                {rotation.expires_at && (
                    <span className="mt-0.5 block">
                        Expires: {formatDateTime(rotation.expires_at)}
                    </span>
                )}
                {(row.invalid_rotation_metadata || row.invalid_expiry_metadata) && (
                    <span className="mt-0.5 block text-warn">
                        Invalid{' '}
                        {row.invalid_rotation_metadata && row.invalid_expiry_metadata
                            ? 'rotation and expiry'
                            : row.invalid_rotation_metadata
                              ? 'rotation'
                              : 'expiry'}{' '}
                        metadata ignored
                    </span>
                )}
            </td>
            <td className="px-3 py-2 text-[11px] text-fg-3">
                <span className="block text-fg-2">
                    {WEBHOOK_COPY[webhook.status]}
                </span>
                {webhook.last_verified_at && (
                    <span className="mt-0.5 block">
                        Last verified: {formatDateTime(webhook.last_verified_at)}
                    </span>
                )}
            </td>
        </tr>
    )
}

export default function AdminCredentialHealth() {
    const [data, setData] = useState<AdminCredentialHealthResponse | null>(null)
    const [loading, setLoading] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const requestId = useRef(0)

    const load = useCallback(async () => {
        const id = ++requestId.current
        setLoading(true)
        setError(null)
        try {
            const next = await apiClient.getAdminCredentialHealth()
            if (requestId.current === id) setData(next)
        } catch (err) {
            if (requestId.current === id) {
                setError(
                    err instanceof Error
                        ? err.message
                        : 'Failed to load credential health.',
                )
            }
        } finally {
            if (requestId.current === id) setLoading(false)
        }
    }, [])

    useEffect(() => {
        void load()
        return () => {
            requestId.current += 1
        }
    }, [load])

    return (
        <section
            aria-labelledby="admin-credential-health-heading"
            className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface"
        >
            <div className="flex flex-wrap items-start justify-between gap-3 border-b border-line px-5 py-4">
                <div>
                    <h3
                        id="admin-credential-health-heading"
                        className="text-sm font-semibold text-fg"
                    >
                        Credential health
                    </h3>
                    <p className="mt-1 max-w-3xl text-[11px] leading-relaxed text-fg-3">
                        Read-only credential presence, provider mode, validation evidence,
                        rotation status and webhook verification. Never shows secret values,
                        prefixes, ciphertext, fingerprints, tokens or raw provider errors —
                        only presence booleans, timestamps and aggregate counts.
                    </p>
                </div>
                <div className="flex flex-wrap items-center gap-2">
                    {data && (
                        <span className="text-[10px] text-fg-3">
                            {formatDateTime(data.generated_at)}
                        </span>
                    )}
                    <button
                        type="button"
                        onClick={() => void load()}
                        disabled={loading}
                        className="rounded border border-line px-2.5 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                    >
                        {loading ? 'Refreshing…' : 'Refresh'}
                    </button>
                </div>
            </div>

            {error && (
                <p
                    role="alert"
                    className="mx-5 mt-4 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err"
                >
                    {error}
                </p>
            )}

            {data &&
                (data.invalid_rotation_metadata || data.invalid_expiry_metadata) && (
                    <p
                        role="status"
                        className="mx-5 mt-4 rounded border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
                    >
                        Invalid{' '}
                        {data.invalid_rotation_metadata && data.invalid_expiry_metadata
                            ? 'rotation and expiry'
                            : data.invalid_rotation_metadata
                              ? 'rotation'
                              : 'expiry'}{' '}
                        metadata ignores malformed or unknown entries. Raw values are never
                        echoed.
                    </p>
                )}

            {data ? (
                <div className="space-y-5 px-5 py-4">
                    <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
                        <Metric
                            label="Providers"
                            value={formatNumber(data.summary.total_providers)}
                            detail={`${formatNumber(data.summary.configured)} configured`}
                        />
                        <Metric
                            label="Missing"
                            value={formatNumber(data.summary.missing)}
                            detail={`${formatNumber(data.summary.incomplete)} incomplete`}
                        />
                        <Metric
                            label="Failed validation"
                            value={formatNumber(data.summary.validation_failed)}
                            detail={`${formatNumber(data.summary.configured_unverified)} unverified`}
                        />
                        <Metric
                            label="Rotation due"
                            value={formatNumber(data.summary.rotation_due)}
                            detail={`${formatNumber(data.summary.expired)} expired`}
                        />
                        <Metric
                            label="Healthy"
                            value={formatNumber(data.summary.ok)}
                            detail={`Minimum cohort ${data.minimum_cohort_size}`}
                        />
                    </div>

                    {data.providers.length === 0 ? (
                        <p
                            role="status"
                            className="rounded-md border border-line bg-surface-2/40 px-3 py-5 text-center text-xs text-fg-3"
                        >
                            No credential health rows are available.
                        </p>
                    ) : (
                        <div className="overflow-x-auto rounded-md border border-line">
                            <table className="w-full min-w-[1040px] border-collapse text-xs">
                                <caption className="sr-only">
                                    Credential presence, validation, rotation and webhook
                                    verification by provider
                                </caption>
                                <thead>
                                    <tr className="border-b border-line bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Provider
                                        </th>
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Configured
                                        </th>
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Mode
                                        </th>
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Status
                                        </th>
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Last validation
                                        </th>
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Rotation
                                        </th>
                                        <th scope="col" className="px-3 py-2 text-left font-semibold">
                                            Webhook verification
                                        </th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {data.providers.map(row => (
                                        <ProviderRow key={row.provider} row={row} />
                                    ))}
                                </tbody>
                            </table>
                        </div>
                    )}

                    <div className="rounded-md border border-line p-3">
                        <div className="flex flex-wrap items-start justify-between gap-2">
                            <div>
                                <h4 className="text-xs font-semibold text-fg">
                                    BYOK key hygiene
                                </h4>
                                <p className="mt-0.5 text-[10px] text-fg-3">
                                    Aggregate counts only; provider groups under{' '}
                                    {data.byok.minimum_cohort_size} distinct users are
                                    suppressed.
                                </p>
                            </div>
                            <span className="rounded-full border border-line bg-surface-2 px-2 py-1 text-[10px] text-fg-3">
                                {formatNumber(data.byok.suppressed_provider_groups)} suppressed
                            </span>
                        </div>
                        <div className="mt-3 overflow-x-auto">
                            <table className="w-full min-w-[720px] border-collapse text-xs">
                                <caption className="sr-only">
                                    Aggregate BYOK key hygiene by provider
                                </caption>
                                <thead>
                                    <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                                        <th scope="col" className="px-2 py-1.5 text-left font-semibold">
                                            Provider
                                        </th>
                                        <th scope="col" className="px-2 py-1.5 text-right font-semibold">
                                            Active keys
                                        </th>
                                        <th scope="col" className="px-2 py-1.5 text-right font-semibold">
                                            Validated
                                        </th>
                                        <th scope="col" className="px-2 py-1.5 text-right font-semibold">
                                            Never validated
                                        </th>
                                        <th scope="col" className="px-2 py-1.5 text-right font-semibold">
                                            Rotation due
                                        </th>
                                        <th scope="col" className="px-2 py-1.5 text-right font-semibold">
                                            Stale
                                        </th>
                                        <th scope="col" className="px-2 py-1.5 text-right font-semibold">
                                            Users
                                        </th>
                                    </tr>
                                </thead>
                                <tbody>
                                    {data.byok.providers.map(row => (
                                        <tr key={row.provider} className="border-t border-line">
                                            <th
                                                scope="row"
                                                className="px-2 py-1.5 text-left font-medium text-fg-2"
                                            >
                                                {row.provider}
                                            </th>
                                            <td className="px-2 py-1.5 text-right tabular-nums text-fg">
                                                {formatNumber(row.active_keys)}
                                            </td>
                                            <td className="px-2 py-1.5 text-right tabular-nums text-fg-2">
                                                {formatNumber(row.validated_keys)}
                                            </td>
                                            <td className="px-2 py-1.5 text-right tabular-nums text-fg-2">
                                                {formatNumber(row.never_validated_keys)}
                                            </td>
                                            <td className="px-2 py-1.5 text-right tabular-nums text-warn">
                                                {formatNumber(row.rotation_due_keys)}
                                            </td>
                                            <td className="px-2 py-1.5 text-right tabular-nums text-warn">
                                                {formatNumber(row.stale_keys)}
                                            </td>
                                            <td className="px-2 py-1.5 text-right tabular-nums text-fg-2">
                                                {formatNumber(row.users)}
                                            </td>
                                        </tr>
                                    ))}
                                    {data.byok.providers.length === 0 && (
                                        <tr>
                                            <td
                                                colSpan={7}
                                                className="px-2 py-4 text-center text-fg-3"
                                            >
                                                No BYOK provider group meets the{' '}
                                                {data.byok.minimum_cohort_size}-user minimum
                                                cohort.
                                            </td>
                                        </tr>
                                    )}
                                </tbody>
                            </table>
                        </div>
                        <p className="mt-2 text-[10px] leading-relaxed text-fg-3">
                            {data.byok.note}
                        </p>
                    </div>

                    <div className="rounded-md border border-line px-3 py-2 text-[10px] leading-relaxed text-fg-3">
                        {data.notes.map(note => (
                            <p key={note}>{note}</p>
                        ))}
                    </div>
                </div>
            ) : (
                !error && (
                    <p role="status" className="px-5 py-6 text-xs text-fg-3">
                        {loading
                            ? 'Loading credential health…'
                            : 'No credential health metadata is available.'}
                    </p>
                )
            )}
        </section>
    )
}
