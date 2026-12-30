'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
    apiClient,
    type AdminTenantBrandingBucket,
    type AdminTenantBrandingResponse,
    type TenantBrandingFieldKey,
} from '@/lib/api-client'
import { formatNumber } from './admin-format'

const FIELD_ORDER: TenantBrandingFieldKey[] = ['logo_url', 'primary_color', 'custom_domain']
const FIELD_LABELS: Record<TenantBrandingFieldKey, string> = {
    logo_url: 'Logo',
    primary_color: 'Primary color',
    custom_domain: 'Custom domain',
}

function formatPercent(value: number | null | undefined): string {
    if (value == null || !Number.isFinite(value)) return '—'
    return `${value.toFixed(1)}%`
}

function Metric({ label, value, detail }: { label: string; value: string; detail?: string }) {
    return (
        <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
            <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
                {label}
            </p>
            <p className="mt-2 text-2xl font-semibold tracking-tight text-fg">{value}</p>
            {detail && <p className="mt-1 text-[11px] leading-relaxed text-fg-3">{detail}</p>}
        </div>
    )
}

function FieldTable({ bucket }: { bucket: AdminTenantBrandingBucket }) {
    return (
        <div className="overflow-x-auto rounded border border-line">
            <table className="w-full min-w-[640px] border-collapse text-xs">
                <caption className="sr-only">Branding completion by field</caption>
                <thead className="bg-surface-2 text-[10px] uppercase tracking-[0.14em] text-fg-3">
                    <tr>
                        <th scope="col" className="px-3 py-2 text-left font-semibold">Field</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Complete</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Incomplete</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Completion</th>
                        <th scope="col" className="px-3 py-2 text-left font-semibold">Definition</th>
                    </tr>
                </thead>
                <tbody className="divide-y divide-line">
                    {FIELD_ORDER.map(field => {
                        const stats = bucket.fields[field]
                        return (
                            <tr key={field}>
                                <th scope="row" className="px-3 py-2 text-left font-medium text-fg">
                                    {FIELD_LABELS[field]}
                                </th>
                                <td className="px-3 py-2 text-right tabular-nums text-fg">
                                    {formatNumber(stats.complete)}
                                </td>
                                <td className="px-3 py-2 text-right tabular-nums text-fg-2">
                                    {formatNumber(stats.incomplete)}
                                </td>
                                <td className="px-3 py-2 text-right tabular-nums font-semibold text-fg">
                                    {formatPercent(stats.complete_percent)}
                                </td>
                                <td className="px-3 py-2 text-left text-[10px] text-fg-3">
                                    {field === 'custom_domain' && stats.configured != null && (
                                        <span className="block">
                                            Configured {formatNumber(stats.configured)} ({formatPercent(stats.configured_percent)})
                                            {' · '}
                                            Verified {formatNumber(stats.verified ?? 0)} ({formatPercent(stats.verified_percent)})
                                        </span>
                                    )}
                                    {field === 'custom_domain'
                                        ? 'Requires a configured hostname and DNS verification'
                                        : 'Non-empty value stored'}
                                </td>
                            </tr>
                        )
                    })}
                </tbody>
            </table>
        </div>
    )
}

function PlanTable({ plans }: { plans: AdminTenantBrandingResponse['plans'] }) {
    if (!plans.length) {
        return (
            <div className="rounded-[var(--radius-md)] border border-dashed border-line px-4 py-8 text-center text-xs text-fg-3">
                No plan groups are visible under the current suppression rules.
            </div>
        )
    }
    return (
        <div className="overflow-x-auto rounded border border-line">
            <table className="w-full min-w-[860px] border-collapse text-xs">
                <caption className="sr-only">Branding completion by plan</caption>
                <thead className="bg-surface-2 text-[10px] uppercase tracking-[0.14em] text-fg-3">
                    <tr>
                        <th scope="col" className="px-3 py-2 text-left font-semibold">Plan</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Tenants</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Logo</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Primary color</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Custom domain</th>
                        <th scope="col" className="px-3 py-2 text-right font-semibold">Fully complete</th>
                    </tr>
                </thead>
                <tbody className="divide-y divide-line">
                    {plans.map(plan => (
                        <tr key={plan.plan_id}>
                            <th scope="row" className="px-3 py-2 text-left font-medium text-fg">
                                {plan.plan_id}
                            </th>
                            <td className="px-3 py-2 text-right tabular-nums text-fg-2">
                                {formatNumber(plan.tenants)}
                            </td>
                            {FIELD_ORDER.map(field => (
                                <td key={field} className="px-3 py-2 text-right tabular-nums text-fg-2">
                                    {formatPercent(plan.fields[field].complete_percent)}
                                    <span className="block text-[10px] text-fg-3">
                                        {formatNumber(plan.fields[field].complete)} / {formatNumber(plan.tenants)}
                                    </span>
                                </td>
                            ))}
                            <td className="px-3 py-2 text-right tabular-nums font-semibold text-fg">
                                {formatPercent(plan.fully_complete_percent)}
                                <span className="block text-[10px] font-normal text-fg-3">
                                    {formatNumber(plan.fully_complete)} of {formatNumber(plan.tenants)}
                                </span>
                            </td>
                        </tr>
                    ))}
                </tbody>
            </table>
        </div>
    )
}

export function TenantBrandingReport({
    data,
    loading,
    error,
    onRefresh,
}: {
    data: AdminTenantBrandingResponse | null
    loading: boolean
    error: string | null
    onRefresh: () => void
}) {
    return (
        <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <h2 className="text-sm font-semibold text-fg">Tenant branding adoption</h2>
                    <p className="mt-1 text-xs text-fg-3">
                        Aggregate completion by field and plan across active tenants. Defined as logo
                        set, primary color set, and custom domain configured plus verified.
                    </p>
                </div>
                <button
                    type="button"
                    onClick={onRefresh}
                    disabled={loading}
                    className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs text-fg-2 transition hover:text-fg disabled:opacity-40"
                >
                    {loading ? 'Loading…' : 'Refresh'}
                </button>
            </div>

            {error && (
                <div role="alert" className="mt-4 rounded-[var(--radius-md)] border border-err/30 bg-err/5 px-4 py-3 text-xs text-err">
                    {error || 'Failed to load tenant branding adoption'}
                </div>
            )}

            {!data && !error && loading && (
                <p className="mt-4 text-xs text-fg-3">Loading tenant branding adoption…</p>
            )}

            {data && (
                <div className="mt-4 space-y-4">
                    {data.suppressed && (
                        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-4 py-3 text-xs text-fg-2">
                            Overall totals are withheld because fewer than {data.minimum_group_size} active
                            tenants match this report. Small plan groups are withheld, and additional groups may
                            be withheld for complementary suppression so totals cannot be used to recover them.
                        </div>
                    )}

                    {data.totals && (
                        <>
                            <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                                <Metric
                                    label="Active tenants"
                                    value={formatNumber(data.totals.tenants)}
                                    detail={`minimum group size ${data.minimum_group_size}`}
                                />
                                <Metric
                                    label="Fully complete"
                                    value={formatPercent(data.totals.fully_complete_percent)}
                                    detail={`${formatNumber(data.totals.fully_complete)} of ${formatNumber(data.totals.tenants)} tenants`}
                                />
                                <Metric
                                    label="Logo complete"
                                    value={formatPercent(data.totals.fields.logo_url.complete_percent)}
                                    detail={`${formatNumber(data.totals.fields.logo_url.complete)} tenants`}
                                />
                                <Metric
                                    label="Domain verified"
                                    value={formatPercent(data.totals.fields.custom_domain.complete_percent)}
                                    detail={`${formatNumber(data.totals.fields.custom_domain.complete)} tenants`}
                                />
                            </div>
                            <FieldTable bucket={data.totals} />
                        </>
                    )}

                    <div>
                        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                            <h3 className="text-xs font-semibold uppercase tracking-[0.14em] text-fg-3">
                                By plan
                            </h3>
                            <span className="text-[11px] text-fg-3">
                                {formatNumber(data.suppressed_plan_groups)} plan group
                                {data.suppressed_plan_groups === 1 ? '' : 's'} withheld for privacy
                                (minimum group size {data.minimum_group_size})
                            </span>
                        </div>
                        <PlanTable plans={data.plans} />
                    </div>

                    <dl className="grid grid-cols-1 gap-2 rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-3 text-[11px] text-fg-3 md:grid-cols-3">
                        {FIELD_ORDER.map(field => (
                            <div key={field}>
                                <dt className="font-semibold text-fg-2">{FIELD_LABELS[field]}</dt>
                                <dd className="mt-0.5">{data.definitions[field]}</dd>
                            </div>
                        ))}
                    </dl>

                    <p className="text-[11px] leading-relaxed text-fg-3">
                        Aggregate only: tenant ids, names, emails, slugs, logo URLs and custom domains
                        are never returned by this report. Counts update as tenants save branding.
                        Last updated follows tenant creation or an actual logo, color or domain change.
                    </p>
                </div>
            )}
        </section>
    )
}

export default function AdminTenantBranding() {
    const [data, setData] = useState<AdminTenantBrandingResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const requestGeneration = useRef(0)

    const load = useCallback(async () => {
        const generation = ++requestGeneration.current
        setLoading(true)
        setError(null)
        try {
            const next = await apiClient.getAdminTenantBranding()
            if (generation === requestGeneration.current) setData(next)
        } catch (err) {
            if (generation === requestGeneration.current) {
                setError(err instanceof Error ? err.message : String(err))
            }
        } finally {
            if (generation === requestGeneration.current) setLoading(false)
        }
    }, [])

    useEffect(() => {
        void load()
    }, [load])

    return (
        <TenantBrandingReport
            data={data}
            loading={loading}
            error={error}
            onRefresh={() => void load()}
        />
    )
}
