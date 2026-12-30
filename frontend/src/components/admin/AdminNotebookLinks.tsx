'use client'

import { useMemo, type ReactNode } from 'react'
import { analyticsNotebookLinkConfig } from '@/lib/analytics/posthog'
import {
    NOTEBOOK_CATALOG,
    notebookCatalogState,
    POSTHOG_NOTEBOOK_EMBED_POLICY,
    POSTHOG_NOTEBOOK_GUARDRAILS,
    resolveNotebookCatalog,
    type NotebookLinkConfig,
    type NotebookLinkStatus,
} from '@/lib/analytics/notebook-links'

export interface AdminNotebookLinksProps {
    /** Testable override; production resolves the configured PostHog project. */
    configOverride?: NotebookLinkConfig | null
}

function statusLabel(status: NotebookLinkStatus): string {
    switch (status) {
        case 'linked':
            return 'Linked'
        case 'missing':
            return 'Notebook id missing'
        case 'invalid':
            return 'Notebook id invalid'
        default:
            return 'Project not configured'
    }
}

function ExternalLink({
    href,
    children,
    primary = false,
}: {
    href: string
    children: ReactNode
    primary?: boolean
}) {
    return (
        <a
            href={href}
            target="_blank"
            rel="noreferrer"
            className={
                primary
                    ? 'inline-flex items-center justify-center rounded-[var(--radius-md)] bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:brightness-110'
                    : 'inline-flex items-center justify-center rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2'
            }
        >
            {children}
        </a>
    )
}

export default function AdminNotebookLinks({ configOverride }: AdminNotebookLinksProps) {
    const config = useMemo(
        () => (configOverride === undefined ? analyticsNotebookLinkConfig() : configOverride),
        [configOverride]
    )
    const state = useMemo(() => notebookCatalogState({ config }), [config])
    const notebooks = useMemo(() => resolveNotebookCatalog(config), [config])
    const unconfiguredNotebooks = notebooks.filter(
        notebook => notebook.status === 'missing' || notebook.status === 'invalid'
    )

    return (
        <section
            aria-labelledby="posthog-notebooks-heading"
            className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
        >
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <h3 id="posthog-notebooks-heading" className="text-sm font-semibold text-fg">
                        PostHog investigation notebooks
                    </h3>
                    <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
                        Reusable notebooks for signup drops, compile failures, checkout failures,
                        and AI cost spikes. Each notebook opens the configured PostHog project with
                        its saved queries and insight references. This panel is admin-only and
                        link-only; PostHog remains the source of truth for notebook cells.
                    </p>
                </div>
                <span
                    className={
                        state.configured
                            ? 'rounded-full border border-ok/30 bg-ok/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-ok'
                            : 'rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn'
                    }
                >
                    {state.label}
                </span>
            </div>

            {!state.projectConfigured && (
                <div
                    role="status"
                    className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
                >
                    <p className="font-semibold">
                        PostHog investigation notebooks are unavailable.
                    </p>
                    <p className="mt-1 leading-relaxed">{state.detail}</p>
                    <ul className="mt-2 grid gap-1 text-[11px] text-fg-2 sm:grid-cols-2">
                        {NOTEBOOK_CATALOG.map(descriptor => (
                            <li key={descriptor.id}>{descriptor.title} · link unavailable</li>
                        ))}
                    </ul>
                </div>
            )}

            {state.projectConfigured && !state.configured && (
                <div
                    role="status"
                    className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
                >
                    <p className="font-semibold">
                        Some investigation notebooks are not configured.
                    </p>
                    <p className="mt-1 leading-relaxed">{state.detail}</p>
                    {unconfiguredNotebooks.length > 0 && (
                        <ul className="mt-2 grid gap-1 text-[11px] text-fg-2 sm:grid-cols-2">
                            {unconfiguredNotebooks.map(notebook => (
                                <li key={notebook.id}>
                                    {notebook.title} ·{' '}
                                    {notebook.status === 'invalid'
                                        ? `invalid id in ${notebook.notebookEnvVar}`
                                        : `set ${notebook.notebookEnvVar}`}
                                </li>
                            ))}
                        </ul>
                    )}
                    {state.notebooksUrl && (
                        <div className="mt-3">
                            <ExternalLink href={state.notebooksUrl}>
                                Open project notebooks
                            </ExternalLink>
                        </div>
                    )}
                </div>
            )}

            <div className="mt-4 grid gap-3 sm:grid-cols-2">
                {notebooks.map(notebook => (
                    <article
                        key={notebook.id}
                        className="flex flex-col rounded-[var(--radius-md)] border border-line bg-surface-2/40 p-4"
                    >
                        <div className="flex flex-wrap items-start justify-between gap-2">
                            <div>
                                <h4 className="text-sm font-semibold text-fg">{notebook.title}</h4>
                                <p className="mt-1 text-[11px] leading-relaxed text-fg-3">
                                    {notebook.description}
                                </p>
                            </div>
                            <span
                                className={
                                    notebook.status === 'linked'
                                        ? 'shrink-0 rounded-full border border-ok/30 bg-ok/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-ok'
                                        : 'shrink-0 rounded-full border border-warn/30 bg-warn/10 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider text-warn'
                                }
                            >
                                {statusLabel(notebook.status)}
                            </span>
                        </div>

                        <dl className="mt-3 space-y-1.5 text-[10px] text-fg-3">
                            <div className="flex gap-1.5">
                                <dt className="shrink-0 font-semibold uppercase tracking-wider">
                                    Events
                                </dt>
                                <dd className="font-mono">{notebook.events.join(' · ')}</dd>
                            </div>
                            <div className="flex gap-1.5">
                                <dt className="shrink-0 font-semibold uppercase tracking-wider">
                                    Dimensions
                                </dt>
                                <dd className="font-mono">{notebook.dimensions.join(' · ')}</dd>
                            </div>
                            <div className="flex gap-1.5">
                                <dt className="shrink-0 font-semibold uppercase tracking-wider">
                                    References
                                </dt>
                                <dd>
                                    <ul className="space-y-0.5">
                                        {notebook.references.map(reference => (
                                            <li key={`${reference.kind}-${reference.label}`}>
                                                {reference.label}{' '}
                                                <span className="text-fg-3">
                                                    (
                                                    {reference.kind === 'saved_insight'
                                                        ? 'saved insight'
                                                        : 'saved query'}
                                                    )
                                                </span>
                                            </li>
                                        ))}
                                    </ul>
                                </dd>
                            </div>
                            <div className="flex gap-1.5">
                                <dt className="shrink-0 font-semibold uppercase tracking-wider">
                                    Refresh
                                </dt>
                                <dd>{notebook.refreshExpectation}</dd>
                            </div>
                        </dl>

                        <div className="mt-auto pt-3">
                            {notebook.href ? (
                                <ExternalLink href={notebook.href} primary>
                                    Open notebook
                                </ExternalLink>
                            ) : (
                                <div className="rounded-[var(--radius-md)] border border-dashed border-line px-3 py-2">
                                    <p className="text-[11px] font-medium text-fg-2">
                                        Notebook link unavailable
                                    </p>
                                    <p className="mt-1 text-[10px] leading-relaxed text-fg-3">
                                        {notebook.detail}
                                    </p>
                                </div>
                            )}
                        </div>
                    </article>
                ))}
            </div>

            <div className="mt-4 grid gap-3 border-t border-line pt-3 lg:grid-cols-2">
                <div>
                    <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
                        Guardrails
                    </p>
                    <ul className="mt-2 space-y-1.5 text-[11px] leading-relaxed text-fg-2">
                        <li>{POSTHOG_NOTEBOOK_GUARDRAILS.adminOnly}</li>
                        <li>{POSTHOG_NOTEBOOK_GUARDRAILS.noPublicSharing}</li>
                        <li>{POSTHOG_NOTEBOOK_GUARDRAILS.noPii}</li>
                        <li>{POSTHOG_NOTEBOOK_GUARDRAILS.noPersonalApiKey}</li>
                    </ul>
                </div>
                <div>
                    <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
                        Ownership and refresh
                    </p>
                    <p className="mt-2 text-[11px] leading-relaxed text-fg-2">
                        {POSTHOG_NOTEBOOK_GUARDRAILS.ownership}
                    </p>
                    <p className="mt-2 text-[10px] leading-relaxed text-fg-3">
                        {POSTHOG_NOTEBOOK_GUARDRAILS.refresh} {state.fallbackLabel}.
                    </p>
                    <p className="mt-2 text-[10px] leading-relaxed text-fg-3">
                        {POSTHOG_NOTEBOOK_EMBED_POLICY.reason}
                    </p>
                    {state.projectConfigured && state.notebooksUrl && state.configured && (
                        <div className="mt-3">
                            <ExternalLink href={state.notebooksUrl}>
                                Open project notebooks
                            </ExternalLink>
                        </div>
                    )}
                </div>
            </div>
        </section>
    )
}
