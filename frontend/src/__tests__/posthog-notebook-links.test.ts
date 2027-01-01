import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminNotebookLinks from '@/components/admin/AdminNotebookLinks'
import { analyticsNotebookLinkConfig, sanitizeAnalyticsProperties } from '@/lib/analytics/posthog'
import {
    buildNotebookUrl,
    buildProjectNotebooksUrl,
    NOTEBOOK_CATALOG,
    normalizeNotebookId,
    normalizeNotebookProjectId,
    notebookCatalogState,
    POSTHOG_NOTEBOOK_EMBED_POLICY,
    POSTHOG_NOTEBOOK_GUARDRAILS,
    resolveNotebookCatalog,
    resolveNotebookLink,
    type NotebookLinkConfig,
} from '@/lib/analytics/notebook-links'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
const repoRead = (path: string) =>
    readFileSync(new URL(`../../../${path}`, import.meta.url), 'utf8')

const fullIds = {
    signup_drop: 'nb_signup_01',
    compile_failure: 'nb_compile-02',
    checkout_failure: 'nb_checkout03',
    ai_cost_spike: 'nb_ai_04',
} as const

const config: NotebookLinkConfig = {
    projectId: '756020',
    uiHost: 'https://us.posthog.com/',
    notebookIds: fullIds,
}

function render(props: { configOverride?: NotebookLinkConfig | null }): string {
    return renderToStaticMarkup(createElement(AdminNotebookLinks, props))
}

function descriptor(id: (typeof NOTEBOOK_CATALOG)[number]['id']) {
    const found = NOTEBOOK_CATALOG.find(item => item.id === id)
    if (!found) throw new Error(`Missing notebook descriptor: ${id}`)
    return found
}

function hrefs(html: string): string[] {
    return [...html.matchAll(/href="([^"]+)"/g)].map(match => match[1])
}

describe('PostHog investigation notebook catalog', () => {
    it('covers the four reusable investigations with references and env vars', () => {
        expect(NOTEBOOK_CATALOG.map(item => item.id)).toEqual([
            'signup_drop',
            'compile_failure',
            'checkout_failure',
            'ai_cost_spike',
        ])
        for (const item of NOTEBOOK_CATALOG) {
            expect(item.title.length).toBeGreaterThan(0)
            expect(item.description.length).toBeGreaterThan(20)
            expect(item.events.length).toBeGreaterThan(0)
            expect(item.dimensions.length).toBeGreaterThan(0)
            expect(item.references.length).toBeGreaterThan(0)
            expect(item.notebookEnvVar).toMatch(/^NEXT_PUBLIC_POSTHOG_NOTEBOOK_[A-Z_]+_ID$/)
            expect(item.refreshExpectation.length).toBeGreaterThan(0)
            expect(item.references.some(ref => ref.kind === 'saved_insight')).toBe(true)
            expect(item.references.some(ref => ref.kind === 'saved_query')).toBe(true)
        }

        expect(descriptor('signup_drop').events).toEqual(
            expect.arrayContaining(['$pageview', 'backend_signup'])
        )
        expect(descriptor('signup_drop').notebookEnvVar).toBe(
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID'
        )

        expect(descriptor('compile_failure').events).toEqual(
            expect.arrayContaining(['compilation_tracked', 'backend_compile'])
        )
        expect(descriptor('compile_failure').events).not.toContain('$exception')
        expect(descriptor('compile_failure').dimensions).toEqual(
            expect.arrayContaining(['route', 'status', '$release_id'])
        )
        expect(descriptor('compile_failure').dimensions).not.toContain('error_type')
        expect(descriptor('compile_failure').notebookEnvVar).toBe(
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID'
        )

        expect(descriptor('checkout_failure').events).toEqual(
            expect.arrayContaining(['checkout_started', 'checkout_failed'])
        )
        expect(descriptor('checkout_failure').dimensions).toEqual(
            expect.arrayContaining(['plan_key', 'billing_period', 'failure_code', 'provider'])
        )
        expect(descriptor('checkout_failure').dimensions).not.toContain('status')
        expect(
            descriptor('checkout_failure').references.some(
                ref => ref.kind === 'saved_query' && ref.label.includes('backend_checkout_failed')
            )
        ).toBe(true)
        expect(descriptor('checkout_failure').notebookEnvVar).toBe(
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID'
        )

        expect(descriptor('ai_cost_spike').events).toEqual(
            expect.arrayContaining([
                'optimization_tracked',
                'backend_optimize',
                'backend_feature_usage',
            ])
        )
        expect(descriptor('ai_cost_spike').dimensions).toEqual(
            expect.arrayContaining(['provider', 'model', 'feature', '$release_id'])
        )
        expect(descriptor('ai_cost_spike').dimensions).not.toContain('plan')
        expect(descriptor('ai_cost_spike').dimensions).not.toContain('tokens_used')
        expect(JSON.stringify(descriptor('ai_cost_spike'))).not.toContain('tokens_used')
        expect(descriptor('ai_cost_spike').notebookEnvVar).toBe(
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID'
        )
    })

    it('keeps saved query references free of PII, tokens, and payment data', () => {
        const serialized = JSON.stringify(
            NOTEBOOK_CATALOG.map(item => ({
                events: item.events,
                dimensions: item.dimensions,
                references: item.references,
            }))
        ).toLowerCase()
        for (const forbidden of [
            'email',
            'user_id',
            'distinct_id',
            'person_id',
            'password',
            'card_number',
            'credit_card',
            'cvv',
            'phx_',
            'phc_',
            'sk-',
            'personal_api',
        ]) {
            expect(serialized).not.toContain(forbidden)
        }
    })

    it('does not resolve notebook config when the public project id is unset', () => {
        expect(analyticsNotebookLinkConfig()).toBeNull()
    })
})

describe('PostHog notebook short id validation', () => {
    it('accepts bounded safe PostHog short ids', () => {
        expect(normalizeNotebookId('abc123')).toBe('abc123')
        expect(normalizeNotebookId('nb_signup_01')).toBe('nb_signup_01')
        expect(normalizeNotebookId('A-b_C')).toBe('A-b_C')
        expect(normalizeNotebookId('  padded_id  ')).toBe('padded_id')
        expect(normalizeNotebookId('a'.repeat(64))).toBe('a'.repeat(64))
    })

    it('rejects blank, long, URL, token, path, and whitespace values', () => {
        for (const invalid of [
            '',
            '   ',
            null,
            undefined,
            42,
            'a'.repeat(65),
            'https://us.posthog.com/project/756020/notebooks/abc',
            'http://evil.example/nb',
            'phx_secret_token',
            'PHC_public_key',
            'sk-live-123',
            'Bearer token',
            'nb/extra',
            'nb with space',
            'nb?x=1',
            'nb#fragment',
            '../escape',
            'nb.extra',
            'a:b',
            'name=value',
        ]) {
            expect(normalizeNotebookId(invalid), String(invalid)).toBeNull()
        }
    })

    it('validates project ids before building any URL', () => {
        expect(normalizeNotebookProjectId('756020')).toBe('756020')
        expect(normalizeNotebookProjectId('42')).toBe('42')
        expect(normalizeNotebookProjectId('project_1')).toBe('project_1')
        for (const invalid of [
            '',
            '   ',
            '../other',
            '756020/insights',
            'phx_token',
            'https://us.posthog.com',
            'project id',
            null,
        ]) {
            expect(normalizeNotebookProjectId(invalid), String(invalid)).toBeNull()
        }
    })
})

describe('PostHog notebook URL builder', () => {
    it('builds the authenticated project notebook URL for all four investigations', () => {
        for (const item of NOTEBOOK_CATALOG) {
            const id = fullIds[item.id]
            const href = buildNotebookUrl(config, id)
            expect(href).toBe(`https://us.posthog.com/project/756020/notebooks/${id}`)
            expect(href).not.toMatch(/share|embed|token|\?|#/i)
        }
    })

    it('uses the configured UI host, strips trailing slashes, and defaults safely', () => {
        expect(buildNotebookUrl({ projectId: '756020' }, 'nb_1')).toBe(
            'https://us.posthog.com/project/756020/notebooks/nb_1'
        )
        expect(
            buildNotebookUrl({ projectId: '42', uiHost: 'https://eu.posthog.com/' }, 'nb_1')
        ).toBe('https://eu.posthog.com/project/42/notebooks/nb_1')
        expect(
            buildNotebookUrl({ projectId: '42', uiHost: 'https://user:pass@evil.example' }, 'nb_1')
        ).toBe('https://us.posthog.com/project/42/notebooks/nb_1')
        expect(buildNotebookUrl({ projectId: '42', uiHost: 'javascript:alert(1)' }, 'nb_1')).toBe(
            'https://us.posthog.com/project/42/notebooks/nb_1'
        )
        expect(buildProjectNotebooksUrl({ projectId: '756020' })).toBe(
            'https://us.posthog.com/project/756020/notebooks'
        )
    })

    it('returns null instead of fabricating a link for missing or invalid ids', () => {
        expect(buildNotebookUrl({ projectId: '' }, 'nb_1')).toBeNull()
        expect(buildNotebookUrl({ projectId: '756020' }, '')).toBeNull()
        expect(buildNotebookUrl({ projectId: '756020' }, 'https://evil.example/nb')).toBeNull()
        expect(buildNotebookUrl({ projectId: '756020' }, 'phx_secret')).toBeNull()
        expect(buildNotebookUrl({ projectId: '756020' }, 'nb/extra')).toBeNull()
        expect(buildProjectNotebooksUrl({ projectId: 'https://evil.example' })).toBeNull()
    })
})

describe('PostHog notebook catalog state', () => {
    it('reports an explicit unavailable state when no project is configured', () => {
        for (const missing of [null, { projectId: '' }, { projectId: 'https://evil.example' }]) {
            const state = notebookCatalogState({ config: missing })
            expect(state.status).toBe('not_configured')
            expect(state.configured).toBe(false)
            expect(state.projectConfigured).toBe(false)
            expect(state.label).toBe('PostHog not configured')
            expect(state.notebooksUrl).toBeNull()
            expect(state.detail).toMatch(/NEXT_PUBLIC_POSTHOG_PROJECT_ID/)
            expect(
                resolveNotebookCatalog(missing).every(item => item.status === 'unconfigured')
            ).toBe(true)
            expect(resolveNotebookCatalog(missing).every(item => item.href === null)).toBe(true)
        }
    })

    it('keeps the project notebooks home fallback when notebook ids are missing', () => {
        const partialConfig: NotebookLinkConfig = { projectId: '756020' }
        const state = notebookCatalogState({ config: partialConfig })
        expect(state.status).toBe('incomplete')
        expect(state.configured).toBe(false)
        expect(state.projectConfigured).toBe(true)
        expect(state.linkedCount).toBe(0)
        expect(state.missingCount).toBe(4)
        expect(state.invalidCount).toBe(0)
        expect(state.totalCount).toBe(4)
        expect(state.notebooksUrl).toBe('https://us.posthog.com/project/756020/notebooks')
        expect(state.label).toBe('PostHog notebooks need configuration')

        const notebooks = resolveNotebookCatalog(partialConfig)
        expect(notebooks.every(item => item.status === 'missing')).toBe(true)
        expect(notebooks.every(item => item.href === null)).toBe(true)
        for (const item of notebooks) {
            expect(item.detail).toContain(item.notebookEnvVar)
        }
    })

    it('links every investigation when all four valid ids are configured', () => {
        const state = notebookCatalogState({ config })
        expect(state.status).toBe('configured')
        expect(state.configured).toBe(true)
        expect(state.projectConfigured).toBe(true)
        expect(state.label).toBe('PostHog notebooks linked')
        expect(state.linkedCount).toBe(4)
        expect(state.missingCount).toBe(0)
        expect(state.invalidCount).toBe(0)
        expect(state.notebooksUrl).toBe('https://us.posthog.com/project/756020/notebooks')

        const notebooks = resolveNotebookCatalog(config)
        expect(notebooks.map(item => item.status)).toEqual(['linked', 'linked', 'linked', 'linked'])
        for (const item of notebooks) {
            expect(item.href).toBe(
                `https://us.posthog.com/project/756020/notebooks/${fullIds[item.id]}`
            )
            expect(item.notebookId).toBe(fullIds[item.id])
        }
    })

    it('reports invalid ids instead of claiming none are configured', () => {
        const allInvalidConfig: NotebookLinkConfig = {
            projectId: '756020',
            notebookIds: {
                signup_drop: 'https://evil.example/nb',
                compile_failure: 'phx_secret_token',
                checkout_failure: 'nb with space',
                ai_cost_spike: 'nb/extra',
            },
        }
        const allInvalid = notebookCatalogState({ config: allInvalidConfig })
        expect(allInvalid.status).toBe('incomplete')
        expect(allInvalid.linkedCount).toBe(0)
        expect(allInvalid.invalidCount).toBe(4)
        expect(allInvalid.missingCount).toBe(0)
        expect(allInvalid.detail).toContain('invalid and were ignored')
        expect(allInvalid.detail).not.toContain(
            'No investigation notebook short ids are configured'
        )
        expect(allInvalid.detail).not.toContain('evil.example')
        expect(allInvalid.detail).not.toContain('phx_secret')

        const mixed = notebookCatalogState({
            config: {
                projectId: '756020',
                notebookIds: {
                    signup_drop: '',
                    compile_failure: 'https://evil.example/nb',
                    checkout_failure: 'nb/extra',
                    ai_cost_spike: '   ',
                },
            },
        })
        expect(mixed.invalidCount).toBe(2)
        expect(mixed.missingCount).toBe(2)
        expect(mixed.detail).toContain(
            '2 of 4 investigation notebook short ids are invalid and were ignored; 2 are not configured.'
        )
        expect(mixed.detail).not.toContain('No investigation notebook short ids are configured')
    })

    it('rejects URL, token-like, and missing ids without echoing them', () => {
        const partialConfig: NotebookLinkConfig = {
            projectId: '756020',
            notebookIds: {
                signup_drop: 'nb_signup',
                compile_failure: 'https://evil.example/project/1/notebooks/nb',
                checkout_failure: 'phx_secret_token',
                ai_cost_spike: '',
            },
        }
        const state = notebookCatalogState({ config: partialConfig })
        expect(state.status).toBe('incomplete')
        expect(state.linkedCount).toBe(1)
        expect(state.invalidCount).toBe(2)
        expect(state.missingCount).toBe(1)
        expect(state.detail).toContain('1 of 4 investigation notebooks are linked.')
        expect(state.detail).toContain('2 ids are invalid and ignored.')
        expect(state.detail).toContain('1 short id is not configured.')
        expect(state.notebooksUrl).toBe('https://us.posthog.com/project/756020/notebooks')

        const notebooks = resolveNotebookCatalog(partialConfig)
        expect(notebooks.map(item => item.status)).toEqual([
            'linked',
            'invalid',
            'invalid',
            'missing',
        ])
        expect(notebooks[0].href).toBe('https://us.posthog.com/project/756020/notebooks/nb_signup')
        expect(notebooks.slice(1).every(item => item.href === null)).toBe(true)
        expect(notebooks[1].detail).toContain('NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID')
        expect(notebooks[2].detail).toContain('NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID')
        expect(notebooks[3].detail).toContain('NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID')

        const serialized = JSON.stringify(notebooks)
        expect(serialized).not.toContain('evil.example')
        expect(serialized).not.toContain('phx_secret')
    })

    it('resolves one descriptor at a time and documents no embed/public share policy', () => {
        const resolved = resolveNotebookLink(config, descriptor('ai_cost_spike'))
        expect(resolved.status).toBe('linked')
        expect(resolved.href).toBe('https://us.posthog.com/project/756020/notebooks/nb_ai_04')

        expect(POSTHOG_NOTEBOOK_EMBED_POLICY.enabled).toBe(false)
        expect(POSTHOG_NOTEBOOK_EMBED_POLICY.reason).toMatch(/public sharing token/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.adminOnly).toMatch(/admin/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.noPublicSharing).toMatch(/no posthog public share link/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.noPii).toMatch(/aggregate events/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.noPersonalApiKey).toMatch(/personal api key/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.ownership).toMatch(/owned by/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.ownership).toMatch(/monthly/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.ownership).toMatch(/weekly/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.ownership).toMatch(/AI cost spike/i)
        expect(POSTHOG_NOTEBOOK_GUARDRAILS.refresh).toMatch(/live against posthog/i)
    })
})

describe('admin PostHog investigation notebooks panel', () => {
    const page = read('../app/admin/page.tsx')
    const component = read('../components/admin/AdminNotebookLinks.tsx')
    const notebookModule = read('../lib/analytics/notebook-links.ts')
    const posthogModule = read('../lib/analytics/posthog.ts')
    const apiClient = read('../lib/api-client.ts')
    const docs = read('../../../docs/POSTHOG.md')
    const envExample = read('../../../.env.production.example')
    const frontendEnvExample = read('../../../frontend/.env.example')
    const frontendProdEnvExample = read('../../../frontend/.env.production.example')
    const dockerfile = read('../../../frontend/Dockerfile.prod')
    const compose = read('../../../docker-compose.prod.yml')
    const releaseWorkflow = read('../../../.github/workflows/release.yml')
    const sources = {
        posthog: posthogModule,
        apiClient,
        analyticsService: repoRead('backend/app/services/analytics_service.py'),
        analyticsRoutes: repoRead('backend/app/api/analytics_routes.py'),
        posthogService: repoRead('backend/app/services/posthog_service.py'),
        paymentService: repoRead('backend/app/services/payment_service.py'),
        signupFunnel: repoRead('backend/app/services/signup_funnel_service.py'),
        resumeRoutes: repoRead('backend/app/api/resume_routes.py'),
    }

    it('renders explicit unavailable states without links when PostHog is not configured', () => {
        const html = render({ configOverride: null })
        expect(html).toContain('PostHog investigation notebooks')
        expect(html).toContain('PostHog not configured')
        expect(html).toContain('PostHog investigation notebooks are unavailable.')
        expect(html).toContain('NEXT_PUBLIC_POSTHOG_PROJECT_ID')
        for (const item of NOTEBOOK_CATALOG) {
            expect(html).toContain(item.title)
            expect(html).toContain(`${item.title} · link unavailable`)
            expect(html).toContain('Notebook link unavailable')
        }
        expect(html).not.toContain('https://us.posthog.com')
        expect(html).not.toContain('<a ')
        expect(html).not.toContain('<iframe')
        expect(html).not.toContain('dangerouslySetInnerHTML')
    })

    it('links all four investigations to the configured project and shows references', () => {
        const html = render({ configOverride: config })
        expect(html).toContain('PostHog notebooks linked')
        expect(html).toContain('PostHog investigation notebooks')
        for (const item of NOTEBOOK_CATALOG) {
            const id = fullIds[item.id]
            expect(html).toContain(`/project/756020/notebooks/${id}`)
            expect(html).toContain(item.title)
            expect(html).toContain(item.refreshExpectation)
        }
        expect(html).toContain('target="_blank"')
        expect(html).toContain('rel="noreferrer"')
        expect(html).toContain('Activation funnel')
        expect(html).toContain('Compile health')
        expect(html).toContain('Billing funnel')
        expect(html).toContain('AI adoption and cost')
        expect(html).toContain('saved insight')
        expect(html).toContain('saved query')
        expect(html).toContain('href="https://us.posthog.com/project/756020/notebooks"')
        expect(html).not.toContain('<iframe')
        expect(html).not.toContain('dangerouslySetInnerHTML')

        for (const href of hrefs(html)) {
            expect(href.startsWith('https://us.posthog.com/project/756020/notebooks')).toBe(true)
            expect(href).not.toMatch(/share|embed|\?|#/i)
        }
    })

    it('shows missing and invalid notebook ids explicitly with the project fallback', () => {
        const html = render({
            configOverride: {
                projectId: '756020',
                notebookIds: {
                    signup_drop: 'nb_signup',
                    compile_failure: 'https://evil.example/nb',
                    checkout_failure: 'phx_secret',
                    ai_cost_spike: '',
                },
            },
        })
        expect(html).toContain('PostHog notebooks need configuration')
        expect(html).toContain('Some investigation notebooks are not configured.')
        expect(html).toContain('invalid id in NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID')
        expect(html).toContain('invalid id in NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID')
        expect(html).toContain('set NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID')
        expect(html).toContain('/project/756020/notebooks/nb_signup')
        expect(html).toContain('href="https://us.posthog.com/project/756020/notebooks"')
        expect(html).toContain('Open project notebooks')
        expect(html).not.toContain('evil.example')
        expect(html).not.toContain('phx_secret')
        expect(html).not.toContain('<iframe')

        for (const href of hrefs(html)) {
            expect(
                href === 'https://us.posthog.com/project/756020/notebooks' ||
                    href === 'https://us.posthog.com/project/756020/notebooks/nb_signup'
            ).toBe(true)
        }
    })

    it('renders the project notebooks home when the project is configured but no ids are set', () => {
        const html = render({ configOverride: { projectId: '756020' } })
        expect(html).toContain('PostHog notebooks need configuration')
        expect(html).toContain('No investigation notebook short ids are configured')
        expect(html).toContain('href="https://us.posthog.com/project/756020/notebooks"')
        expect(html).toContain('Open project notebooks')
        expect(hrefs(html)).toEqual(['https://us.posthog.com/project/756020/notebooks'])
    })

    it('is mounted only in the admin Analytics tab next to saved insights', () => {
        expect(page).toContain(
            "import AdminNotebookLinks from '@/components/admin/AdminNotebookLinks'"
        )
        expect(page).toContain("{ id: 'analytics', label: 'Analytics' }")
        expect(page).toContain('const tabs = canAdmin ? ADMIN_TABS : SUPPORT_TABS')
        const analyticsBlockStart = page.indexOf("tab === 'analytics'")
        expect(analyticsBlockStart).toBeGreaterThan(-1)
        const analyticsBlockEnd = page.indexOf("tab === 'operations'", analyticsBlockStart)
        expect(analyticsBlockEnd).toBeGreaterThan(analyticsBlockStart)
        const analyticsBlock = page.slice(analyticsBlockStart, analyticsBlockEnd)
        expect(analyticsBlock).toContain('<AdminPostHogInsights days={analyticsDays} />')
        expect(analyticsBlock).toContain('<AdminNotebookLinks />')
        expect(analyticsBlock).not.toContain('<AdminIncidentTimeline />')
        const supportBlock = page.slice(page.indexOf('const SUPPORT_TABS'))
        expect(supportBlock.slice(0, 250)).not.toContain("id: 'analytics'")
    })

    it('keeps the panel link-only with no embed, share token, or personal API key', () => {
        expect(component).not.toContain('<iframe')
        expect(component).not.toContain('dangerouslySetInnerHTML')
        expect(component).not.toContain('posthog-js')
        expect(component).not.toContain('console.')
        expect(component).toContain('POSTHOG_NOTEBOOK_EMBED_POLICY')
        expect(component).toContain('target="_blank"')
        expect(component).toContain('rel="noreferrer"')
        expect(component).not.toMatch(/phx_|phc_|sk-live|api[_-]?key\s*[:=]/i)

        expect(notebookModule).not.toContain('posthog-js')
        expect(notebookModule).not.toContain('<iframe')
        expect(notebookModule).not.toMatch(/sharedashboard|embed_token|public_token/i)

        expect(posthogModule).toContain('analyticsNotebookLinkConfig')
        expect(posthogModule).toContain('process.env.NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID')
        expect(posthogModule).toContain(
            'process.env.NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID'
        )
        expect(posthogModule).toContain(
            'process.env.NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID'
        )
        expect(posthogModule).toContain('process.env.NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID')
    })

    it('documents notebook env vars, ownership, refresh cadence, and privacy rules', () => {
        for (const envVar of [
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID',
        ]) {
            expect(docs).toContain(envVar)
            expect(envExample).toContain(envVar)
            expect(frontendEnvExample).toContain(envVar)
            expect(frontendProdEnvExample).toContain(envVar)
            expect(dockerfile).toContain(`ARG ${envVar}=`)
            expect(dockerfile).toContain(`${envVar}=$${envVar}`)
            expect(compose).toContain(`${envVar}: \${${envVar}:-}`)
            expect(releaseWorkflow).toContain(`${envVar}=\${{ vars.${envVar} || '' }}`)
        }
        expect(docs).toContain('Investigation notebooks (admin Analytics)')
        expect(docs).toContain('Signup drop investigation')
        expect(docs).toContain('Compile failure investigation')
        expect(docs).toContain('Checkout failure investigation')
        expect(docs).toContain('AI cost spike investigation')
        expect(docs).toContain('Ownership and refresh expectations')
        expect(docs).toContain('monthly')
        expect(docs).toContain('weekly')
        expect(docs).toContain('No public notebook links')
        expect(docs).toContain('No PII in saved queries')
        expect(docs).toContain('No personal API key exposed')
        expect(docs).toContain('Admin-only')
        expect(docs).toContain('project notebooks home')
        expect(envExample).not.toMatch(/phx_|phc_/)
        expect(frontendEnvExample).not.toMatch(/phx_|phc_/)
        expect(frontendProdEnvExample).not.toMatch(/phx_|phc_/)
    })

    it('wires every PostHog build-time variable through Docker, compose, release, and env examples', () => {
        const buildVars = [
            'NEXT_PUBLIC_POSTHOG_KEY',
            'NEXT_PUBLIC_POSTHOG_HOST',
            'NEXT_PUBLIC_POSTHOG_UI_HOST',
            'NEXT_PUBLIC_POSTHOG_PROJECT_ID',
            'NEXT_PUBLIC_POSTHOG_INSIGHT_FUNNEL_ID',
            'NEXT_PUBLIC_POSTHOG_INSIGHT_TRENDS_ID',
            'NEXT_PUBLIC_POSTHOG_INSIGHT_PATHS_ID',
            'NEXT_PUBLIC_POSTHOG_INSIGHT_RETENTION_ID',
            'NEXT_PUBLIC_POSTHOG_INSIGHT_STICKINESS_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID',
            'NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID',
        ]
        for (const envVar of buildVars) {
            expect(posthogModule, envVar).toContain(`process.env.${envVar}`)
            expect(dockerfile, envVar).toContain(`ARG ${envVar}=`)
            expect(dockerfile, envVar).toContain(`${envVar}=$${envVar}`)
            expect(compose, envVar).toContain(`${envVar}: \${${envVar}:-`)
            expect(releaseWorkflow, envVar).toContain(`${envVar}=\${{ vars.${envVar} ||`)
            expect(envExample, envVar).toContain(`${envVar}=`)
            expect(frontendEnvExample, envVar).toContain(`${envVar}=`)
            expect(frontendProdEnvExample, envVar).toContain(`${envVar}=`)
        }
    })

    it('maps every notebook event and dimension to emitted code and documented taxonomy', () => {
        const taxonomyStart = docs.indexOf('## Event taxonomy')
        const taxonomyEnd = docs.indexOf('## Admin surface')
        expect(taxonomyStart).toBeGreaterThan(-1)
        expect(taxonomyEnd).toBeGreaterThan(taxonomyStart)
        const taxonomy = docs.slice(taxonomyStart, taxonomyEnd)

        const eventEvidence: Record<string, Array<[keyof typeof sources, string]>> = {
            $pageview: [['posthog', "client.capture('$pageview'"]],
            backend_signup: [
                ['signupFunnel', 'event_type="signup"'],
                ['posthogService', '"signup"'],
            ],
            backend_resume_created: [
                ['resumeRoutes', 'event_type="resume_created"'],
                ['posthogService', '"resume_created"'],
            ],
            compilation_tracked: [
                ['apiClient', "captureAnalyticsEvent('compilation_tracked'"],
                ['apiClient', 'status: compilationStatus'],
            ],
            backend_compile: [
                ['analyticsService', 'event_type="compile"'],
                ['posthogService', '"compile"'],
            ],
            checkout_started: [['apiClient', "captureAnalyticsEvent('checkout_started'"]],
            checkout_failed: [['apiClient', "captureAnalyticsEvent('checkout_failed'"]],
            backend_checkout_created: [['paymentService', '"backend_checkout_created"']],
            backend_checkout_failed: [['paymentService', '"backend_checkout_failed"']],
            backend_payment_succeeded: [['paymentService', '"backend_payment_succeeded"']],
            optimization_tracked: [
                ['apiClient', "captureAnalyticsEvent('optimization_tracked'"],
                ['apiClient', 'provider,'],
                ['apiClient', 'model,'],
            ],
            backend_optimize: [
                ['analyticsService', 'event_type="optimize"'],
                ['posthogService', '"optimize"'],
            ],
            backend_feature_usage: [
                ['analyticsRoutes', 'event_type="feature_usage"'],
                ['posthogService', '"feature_usage"'],
            ],
        }
        const dimensionEvidence: Record<string, Array<[keyof typeof sources, string]>> = {
            route: [['posthog', 'properties.route = sanitizeAnalyticsPath(route)']],
            $release_id: [['posthog', 'properties.$release_id = POSTHOG_RELEASE']],
            status: [
                ['apiClient', 'status: compilationStatus'],
                ['analyticsService', '"status": normalized_status'],
            ],
            plan_key: [
                ['apiClient', 'plan_key: planId'],
                ['paymentService', '"plan_key": concrete'],
            ],
            billing_period: [
                ['apiClient', 'billing_period:'],
                ['paymentService', '"billing_period": billing_period'],
            ],
            failure_code: [
                ['paymentService', '"failure_code": getattr(exc, "code", "provider_error")'],
            ],
            provider: [
                ['apiClient', 'provider,'],
                ['paymentService', '"provider": "dodo"'],
            ],
            model: [['apiClient', 'model,']],
            feature: [['analyticsService', 'metadata["feature"] = feature']],
        }

        for (const item of NOTEBOOK_CATALOG) {
            for (const event of item.events) {
                expect(taxonomy, `${item.id}:${event}`).toContain(event)
                const evidence = eventEvidence[event]
                expect(evidence, `missing code evidence for ${event}`).toBeDefined()
                for (const [source, needle] of evidence) {
                    expect(sources[source], `${event} ${needle}`).toContain(needle)
                }
            }
            for (const dimension of item.dimensions) {
                expect(taxonomy, `${item.id}:${dimension}`).toContain(dimension)
                const evidence = dimensionEvidence[dimension]
                expect(evidence, `missing code evidence for ${dimension}`).toBeDefined()
                for (const [source, needle] of evidence) {
                    expect(sources[source], `${dimension} ${needle}`).toContain(needle)
                }
            }
        }

        expect(
            sanitizeAnalyticsProperties({
                tokens_used: 1234,
                provider: 'openai',
                model: 'gpt-4o-mini',
                feature: 'optimize',
            })
        ).toEqual({
            provider: 'openai',
            model: 'gpt-4o-mini',
            feature: 'optimize',
        })
    })

    it('documents the real notebook fields and caveats for compile, checkout, and AI cost', () => {
        expect(docs).toContain('backend_compile` carries no `route` or `error_type`')
        expect(docs).toContain('status` may not be terminal')
        expect(docs).toContain('backend_checkout_failed`, which')
        expect(docs).toContain('tokens_used`, `plan`, or any cost field')
        expect(docs).toContain('optimizations.tokens_used')
        expect(docs).toContain('for token/cost reconciliation')
        expect(docs).not.toContain('sum\n   `tokens_used`')
        expect(notebookModule).not.toContain('tokens_used')
        expect(notebookModule).not.toContain('error_type')
        expect(notebookModule).not.toContain(
            "dimensions: ['plan_key', 'billing_period', 'failure_code', 'provider', 'status']"
        )
    })
})
