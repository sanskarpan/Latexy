/**
 * Pure catalog and URL contract for the admin PostHog investigation notebooks.
 *
 * PostHog owns notebooks, their cells, and the saved insights/queries inside
 * them. This module never fetches or embeds notebook content: it describes the
 * four reusable investigations an admin can open for the configured project
 * and builds the matching authenticated project URL. The admin Analytics tab
 * renders the resolved links next to the saved-insight catalog.
 *
 * Guardrails encoded here:
 *  - Every link targets `{UI_HOST}/project/{PROJECT_ID}/notebooks/{SHORT_ID}`
 *    for the configured project. No public share link, sharing token, or
 *    iframe embed URL is generated.
 *  - Notebook short ids are strictly validated allowlisted identifiers. URLs,
 *    tokens, paths, whitespace, and overly long values are rejected rather than
 *    reflected into a link or an error message.
 *  - Saved query references use aggregate events and low-cardinality
 *    dimensions only. Emails, names, person/distinct ids, document content,
 *    prompts, payment credentials, and personal API keys are excluded.
 *  - Missing project or notebook configuration is an explicit unavailable
 *    state. When only a notebook id is missing, the panel still links to the
 *    configured project's notebooks home so an admin can create/configure it.
 */

import { DEFAULT_POSTHOG_UI_HOST } from './replay-links'

export type NotebookInvestigationId =
    'signup_drop' | 'compile_failure' | 'checkout_failure' | 'ai_cost_spike'

export type NotebookReferenceKind = 'saved_insight' | 'saved_query'

export interface NotebookReference {
    kind: NotebookReferenceKind
    label: string
}

export interface NotebookDescriptor {
    id: NotebookInvestigationId
    title: string
    shortLabel: string
    description: string
    /** Bounded event names used by the saved queries and insights. */
    events: readonly string[]
    /** Allowlisted aggregate dimensions used by the saved queries (no PII). */
    dimensions: readonly string[]
    /** Saved insight/query names the notebook cells are expected to reference. */
    references: readonly NotebookReference[]
    /** Env var that carries the optional PostHog notebook short id. */
    notebookEnvVar: string
    /** Cadence for reviewing the notebook narrative and saved queries. */
    refreshExpectation: string
}

/**
 * The four reusable investigation notebooks surfaced from the admin Analytics
 * tab. The event names match the PostHog taxonomy in docs/POSTHOG.md. The
 * catalog is intentionally static and typed: a notebook short id is a
 * deployment configuration detail, not a reason to mirror PostHog data into
 * Latexy.
 */
export const NOTEBOOK_CATALOG: ReadonlyArray<NotebookDescriptor> = [
    {
        id: 'signup_drop',
        title: 'Signup drop investigation',
        shortLabel: 'Signup drop',
        description:
            'Where visitors abandon the signup flow. Compares sanitized signup and login pageviews with backend_signup and the activation milestones using aggregate cohorts only; no person or email filters.',
        events: ['$pageview', 'backend_signup', 'backend_resume_created'],
        dimensions: ['route', '$release_id'],
        references: [
            { kind: 'saved_insight', label: 'Activation funnel' },
            { kind: 'saved_insight', label: 'Navigation paths' },
            {
                kind: 'saved_query',
                label: 'Signup pageviews to backend_signup conversion by sanitized route',
            },
        ],
        notebookEnvVar: 'NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID',
        refreshExpectation: 'Review monthly and whenever signup or onboarding events change.',
    },
    {
        id: 'compile_failure',
        title: 'Compile failure investigation',
        shortLabel: 'Compile failure',
        description:
            'Compilation failures grouped by browser-reported status and sanitized route. backend_compile mirrors compile status but has no route and may reflect the first-emitted status rather than the terminal outcome; use compilation_tracked for terminal status and route. LaTeX source and document text are never queried.',
        events: ['compilation_tracked', 'backend_compile'],
        dimensions: ['route', 'status', '$release_id'],
        references: [
            { kind: 'saved_insight', label: 'Compile health' },
            { kind: 'saved_insight', label: 'Product event trends' },
            {
                kind: 'saved_query',
                label: 'Compile failures by sanitized route and status on compilation_tracked',
            },
        ],
        notebookEnvVar: 'NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID',
        refreshExpectation:
            'Review monthly and after compile lifecycle statuses or release tagging changes.',
    },
    {
        id: 'checkout_failure',
        title: 'Checkout failure investigation',
        shortLabel: 'Checkout failure',
        description:
            'Checkout failures grouped by plan_key, billing_period, failure_code, and provider. failure_code and provider come from the backend_checkout_failed event; the browser checkout_failed event carries plan_key and billing_period only. Aggregate only; payment credentials, card data, and customer emails are never queried.',
        events: [
            'checkout_started',
            'checkout_failed',
            'backend_checkout_created',
            'backend_checkout_failed',
            'backend_payment_succeeded',
        ],
        dimensions: ['plan_key', 'billing_period', 'failure_code', 'provider'],
        references: [
            { kind: 'saved_insight', label: 'Billing funnel' },
            {
                kind: 'saved_query',
                label: 'Checkout failures on backend_checkout_failed by plan_key and failure_code',
            },
        ],
        notebookEnvVar: 'NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID',
        refreshExpectation:
            'Review monthly and after billing provider or checkout failure-code changes.',
    },
    {
        id: 'ai_cost_spike',
        title: 'AI cost spike investigation',
        shortLabel: 'AI cost spike',
        description:
            'AI usage drivers grouped by caller-reported provider and model on optimization events plus feature usage from backend_feature_usage. Token counts and dollar cost are not emitted to PostHog (token-named properties are dropped by the privacy sanitizers); use first-party admin usage data or the optimizations database table for cost reconciliation. Browser call sites currently send provider openai and often model gpt-4o-mini, so treat provider and model as routing hints. Prompts, document content, and person histories are never queried.',
        events: ['optimization_tracked', 'backend_optimize', 'backend_feature_usage'],
        dimensions: ['provider', 'model', 'feature', '$release_id'],
        references: [
            { kind: 'saved_insight', label: 'AI adoption and cost' },
            { kind: 'saved_insight', label: 'Product event trends' },
            {
                kind: 'saved_query',
                label: 'Daily optimization_tracked and backend_optimize counts by provider and model, with backend_feature_usage by feature',
            },
        ],
        notebookEnvVar: 'NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID',
        refreshExpectation:
            'Review weekly and after model/provider routing or token pricing changes.',
    },
]

export type NotebookIdMap = Partial<Record<NotebookInvestigationId, string>>

export interface NotebookLinkConfig {
    /** PostHog numeric project id (e.g. `756020`). */
    projectId: string
    /** PostHog app host, without a trailing slash. */
    uiHost?: string
    /** Optional PostHog notebook short ids, keyed by investigation id. */
    notebookIds?: NotebookIdMap
}

const NOTEBOOK_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
const PROJECT_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$/
const TOKEN_PREFIX_PATTERN = /^(?:phc_|phx_|sk-|bearer)/i

/** Accept a bounded PostHog notebook short id or reject it. */
export function normalizeNotebookId(value: unknown): string | null {
    if (typeof value !== 'string') return null
    const id = value.trim()
    if (!id || id.length > 64) return null
    if (TOKEN_PREFIX_PATTERN.test(id)) return null
    return NOTEBOOK_ID_PATTERN.test(id) ? id : null
}

/** Accept a bounded PostHog project id or reject it rather than building a URL. */
export function normalizeNotebookProjectId(value: unknown): string | null {
    if (typeof value !== 'string') return null
    const id = value.trim()
    if (!id || id.length > 32) return null
    if (TOKEN_PREFIX_PATTERN.test(id)) return null
    return PROJECT_ID_PATTERN.test(id) ? id : null
}

function postHogHost(uiHost?: string): string {
    const raw = (uiHost ?? DEFAULT_POSTHOG_UI_HOST).trim().replace(/\/+$/, '')
    if (!raw) return DEFAULT_POSTHOG_UI_HOST
    try {
        const url = new URL(raw)
        if (url.protocol !== 'https:' && url.protocol !== 'http:') return DEFAULT_POSTHOG_UI_HOST
        // Userinfo could smuggle a token into the URL; query/hash would change the
        // target route. Fall back to the known UI host instead of linking them.
        if (url.username || url.password || url.search || url.hash) return DEFAULT_POSTHOG_UI_HOST
        const path = url.pathname.replace(/\/+$/, '')
        return `${url.origin}${path}`
    } catch {
        return DEFAULT_POSTHOG_UI_HOST
    }
}

/**
 * Authenticated notebook URL for the configured project. Returns null unless
 * both the project id and notebook short id are valid allowlisted values.
 */
export function buildNotebookUrl(
    config: NotebookLinkConfig,
    notebookId?: string | null
): string | null {
    const projectId = normalizeNotebookProjectId(config.projectId)
    if (!projectId) return null
    const id = normalizeNotebookId(notebookId)
    if (!id) return null
    return `${postHogHost(config.uiHost)}/project/${encodeURIComponent(projectId)}/notebooks/${encodeURIComponent(id)}`
}

/** Project notebooks home used as the fallback when an id is not configured. */
export function buildProjectNotebooksUrl(config: NotebookLinkConfig): string | null {
    const projectId = normalizeNotebookProjectId(config.projectId)
    if (!projectId) return null
    return `${postHogHost(config.uiHost)}/project/${encodeURIComponent(projectId)}/notebooks`
}

export type NotebookLinkStatus = 'linked' | 'missing' | 'invalid' | 'unconfigured'

export interface ResolvedNotebookLink {
    id: NotebookInvestigationId
    title: string
    shortLabel: string
    description: string
    events: readonly string[]
    dimensions: readonly string[]
    references: readonly NotebookReference[]
    notebookEnvVar: string
    refreshExpectation: string
    notebookId: string | null
    href: string | null
    status: NotebookLinkStatus
    detail: string
}

function resolvedBase(descriptor: NotebookDescriptor) {
    return {
        id: descriptor.id,
        title: descriptor.title,
        shortLabel: descriptor.shortLabel,
        description: descriptor.description,
        events: descriptor.events,
        dimensions: descriptor.dimensions,
        references: descriptor.references,
        notebookEnvVar: descriptor.notebookEnvVar,
        refreshExpectation: descriptor.refreshExpectation,
    }
}

/** Resolve one descriptor against the configured project and notebook id. */
export function resolveNotebookLink(
    config: NotebookLinkConfig | null,
    descriptor: NotebookDescriptor
): ResolvedNotebookLink {
    const base = resolvedBase(descriptor)
    const projectId = config ? normalizeNotebookProjectId(config.projectId) : null
    if (!config || !projectId) {
        return {
            ...base,
            notebookId: null,
            href: null,
            status: 'unconfigured',
            detail: 'Set NEXT_PUBLIC_POSTHOG_PROJECT_ID to link the configured PostHog project.',
        }
    }

    const rawId = config.notebookIds?.[descriptor.id]
    const trimmed = typeof rawId === 'string' ? rawId.trim() : ''
    if (!trimmed) {
        return {
            ...base,
            notebookId: null,
            href: null,
            status: 'missing',
            detail: `Set ${descriptor.notebookEnvVar} to the notebook short id from the configured PostHog project.`,
        }
    }

    const notebookId = normalizeNotebookId(trimmed)
    const href = notebookId ? buildNotebookUrl(config, notebookId) : null
    if (!notebookId || !href) {
        return {
            ...base,
            notebookId: null,
            href: null,
            status: 'invalid',
            detail: `${descriptor.notebookEnvVar} is not a valid PostHog notebook short id and was ignored. Use only the short id from the notebook URL.`,
        }
    }

    return {
        ...base,
        notebookId,
        href,
        status: 'linked',
        detail: `Opens the saved notebook in PostHog project ${projectId}.`,
    }
}

/** Resolve every catalog entry for the admin Analytics tab. */
export function resolveNotebookCatalog(config: NotebookLinkConfig | null): ResolvedNotebookLink[] {
    return NOTEBOOK_CATALOG.map(descriptor => resolveNotebookLink(config, descriptor))
}

export type NotebookCatalogStatus = 'configured' | 'incomplete' | 'not_configured'

export interface NotebookCatalogState {
    status: NotebookCatalogStatus
    configured: boolean
    projectConfigured: boolean
    label: string
    detail: string
    fallbackLabel: string
    notebooksUrl: string | null
    linkedCount: number
    missingCount: number
    invalidCount: number
    totalCount: number
}

export function notebookCatalogState(input: {
    config: NotebookLinkConfig | null
}): NotebookCatalogState {
    const totalCount = NOTEBOOK_CATALOG.length

    if (!input.config) {
        return {
            status: 'not_configured',
            configured: false,
            projectConfigured: false,
            label: 'PostHog not configured',
            detail: 'PostHog is not configured for this deployment. Set NEXT_PUBLIC_POSTHOG_PROJECT_ID (and optionally NEXT_PUBLIC_POSTHOG_UI_HOST) plus the notebook short ids to enable the investigation links. The first-party admin analytics above still load.',
            fallbackLabel: 'No project links generated',
            notebooksUrl: null,
            linkedCount: 0,
            missingCount: totalCount,
            invalidCount: 0,
            totalCount,
        }
    }

    const projectId = normalizeNotebookProjectId(input.config.projectId)
    if (!projectId) {
        return {
            status: 'not_configured',
            configured: false,
            projectConfigured: false,
            label: 'PostHog not configured',
            detail: 'NEXT_PUBLIC_POSTHOG_PROJECT_ID is missing or is not a valid PostHog project id. No notebook links are generated until a valid project id is configured.',
            fallbackLabel: 'No project links generated',
            notebooksUrl: null,
            linkedCount: 0,
            missingCount: totalCount,
            invalidCount: 0,
            totalCount,
        }
    }

    const notebooks = resolveNotebookCatalog(input.config)
    const linkedCount = notebooks.filter(item => item.status === 'linked').length
    const invalidCount = notebooks.filter(item => item.status === 'invalid').length
    const missingCount = notebooks.filter(item => item.status === 'missing').length
    const notebooksUrl = buildProjectNotebooksUrl(input.config)

    if (linkedCount === totalCount) {
        return {
            status: 'configured',
            configured: true,
            projectConfigured: true,
            label: 'PostHog notebooks linked',
            detail: 'All four investigation notebooks open the configured PostHog project. Notebook cells run live queries when opened; no public share link, embed token, or personal API key is used.',
            fallbackLabel: 'Notebooks run live in PostHog',
            notebooksUrl,
            linkedCount,
            missingCount,
            invalidCount,
            totalCount,
        }
    }

    if (linkedCount === 0 && invalidCount === 0) {
        return {
            status: 'incomplete',
            configured: false,
            projectConfigured: true,
            label: 'PostHog notebooks need configuration',
            detail: 'No investigation notebook short ids are configured for this project. Open the project notebooks home to create the notebooks, then set each notebook short id in deployment config.',
            fallbackLabel: 'Project notebooks home available',
            notebooksUrl,
            linkedCount,
            missingCount,
            invalidCount,
            totalCount,
        }
    }

    const detailParts: string[] = []
    if (linkedCount === 0) {
        if (missingCount === 0) {
            detailParts.push(
                `All ${totalCount} investigation notebook short ids are invalid and were ignored.`
            )
        } else {
            detailParts.push(
                `${invalidCount} of ${totalCount} investigation notebook short ids are invalid and were ignored; ${missingCount} are not configured.`
            )
        }
    } else {
        detailParts.push(`${linkedCount} of ${totalCount} investigation notebooks are linked.`)
        if (invalidCount > 0) {
            detailParts.push(
                `${invalidCount} ${invalidCount === 1 ? 'id is' : 'ids are'} invalid and ignored.`
            )
        }
        if (missingCount > 0) {
            detailParts.push(
                `${missingCount} ${missingCount === 1 ? 'short id is' : 'short ids are'} not configured.`
            )
        }
    }
    detailParts.push(
        'Open the project notebooks home to create or locate the notebooks, then set valid notebook short ids in deployment config.'
    )

    return {
        status: 'incomplete',
        configured: false,
        projectConfigured: true,
        label: 'PostHog notebooks need configuration',
        detail: detailParts.join(' '),
        fallbackLabel: 'Project notebooks home available',
        notebooksUrl,
        linkedCount,
        missingCount,
        invalidCount,
        totalCount,
    }
}

export const POSTHOG_NOTEBOOK_GUARDRAILS = {
    adminOnly:
        'Notebook links render only inside the admin Analytics tab, which is gated by the admin role. There is no public page or public share link.',
    noPublicSharing:
        'No PostHog public share link, sharing token, or iframe embed is generated. Every link opens the authenticated project notebook for the configured project id.',
    noPii: 'Saved notebook queries use aggregate events and allowlisted low-cardinality dimensions only. Emails, names, person or distinct ids, document content, prompts, and payment credentials are excluded.',
    noPersonalApiKey:
        'No PostHog personal API key is read, embedded, or exposed. Configuration uses only the public project id, UI host, and notebook short ids.',
    ownership:
        'Owned by the analytics/admin surface owner (the maintainer of AdminAnalytics and docs/POSTHOG.md). Review each notebook on the cadence listed on its card: monthly for Signup drop, Compile failure, and Checkout failure; weekly for AI cost spike; and whenever event taxonomy, billing providers, or model routing changes.',
    refresh:
        'Notebook cells run live against PostHog when opened. Narrative cells and saved query references are reviewed on the cadence documented in docs/POSTHOG.md.',
} as const

export const POSTHOG_NOTEBOOK_EMBED_POLICY = {
    enabled: false,
    reason: 'PostHog notebook embeds require a public sharing token and a CSP frame-src review. The admin Analytics tab deliberately links out to the authenticated project notebook instead.',
    cspReviewed: true,
} as const
