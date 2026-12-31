import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminPostHogEmbeds, {
    isPostHogEmbedsNotConfiguredError,
} from '@/components/admin/AdminPostHogEmbeds'
import type { AdminPostHogEmbedsResponse } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
const repoRead = (path: string) => read(`../../../${path}`)

const readyResult: AdminPostHogEmbedsResponse = {
    status: 'ok',
    enabled: true,
    generated_at: '2026-12-30T00:00:00+00:00',
    dashboard_count: 1,
    dashboards: [
        {
            key: 'activation',
            dashboard_id: '12345',
            label: 'Activation overview',
            description: 'Aggregate onboarding funnel',
            name: 'Activation overview',
            created_at: '2026-12-01T00:00:00Z',
            updated_at: '2026-12-02T00:00:00Z',
            insights: [
                {
                    id: '99',
                    short_id: 'abc_1',
                    name: 'Activation trend',
                    description: 'Daily signup trend',
                    type: 'trends',
                    updated_at: '2026-12-02T00:00:00Z',
                    last_refresh: '2026-12-02T00:00:00Z',
                    chart: {
                        status: 'ok',
                        kind: 'series',
                        series: [
                            {
                                name: 'Series 1',
                                points: [
                                    { label: '2026-12-01', value: 3 },
                                    { label: '2026-12-02', value: 5 },
                                ],
                                last: 5,
                                total: 8,
                            },
                        ],
                        truncated: false,
                    },
                },
                {
                    id: '100',
                    short_id: 'abc_2',
                    name: 'Weekly active',
                    description: null,
                    type: 'number',
                    updated_at: '2026-12-02T00:00:00Z',
                    last_refresh: '2026-12-02T00:00:00Z',
                    chart: { status: 'ok', kind: 'metric', value: 42 },
                },
                {
                    id: '101',
                    short_id: 'abc_3',
                    name: 'Plan mix',
                    description: null,
                    type: 'bar',
                    updated_at: '2026-12-02T00:00:00Z',
                    last_refresh: '2026-12-02T00:00:00Z',
                    chart: {
                        status: 'ok',
                        kind: 'bar',
                        items: [
                            { label: 'Item 1', value: 7 },
                            { label: 'Item 2', value: 2 },
                        ],
                        truncated: false,
                    },
                },
                {
                    id: '102',
                    short_id: 'abc_4',
                    name: 'Funnel metadata',
                    description: null,
                    type: 'funnels',
                    updated_at: '2026-12-02T00:00:00Z',
                    last_refresh: '2026-12-02T00:00:00Z',
                    chart: { status: 'unsupported_type' },
                },
                {
                    id: '103',
                    short_id: 'abc_5',
                    name: 'Unavailable chart',
                    description: null,
                    type: 'trends',
                    updated_at: '2026-12-02T00:00:00Z',
                    last_refresh: '2026-12-02T00:00:00Z',
                    chart: { status: 'unavailable', error_code: 'upstream_error' },
                },
            ],
            insight_count: 5,
            total_insights: 5,
            insights_truncated: false,
            chart_insights_limit: 6,
            chart_insights_truncated: false,
            posthog_url: 'https://us.posthog.com/project/756020/dashboard/12345',
            fallback_url: 'https://us.posthog.com/project/756020/dashboard/12345',
            native_panel: true,
        },
    ],
    embed_policy: {
        native_only: true,
        public_sharing_used: false,
        iframe_allowed: false,
        posthog_js_used: false,
        personal_api_key_exposed: false,
        pii_fields_accepted: [],
        csp_frame_src_changed: false,
        charts_native: true,
        chart_data_projected_server_side: true,
        chart_raw_labels_included: false,
        chart_queries_included: false,
        chart_insights_limit: 6,
    },
}

describe('admin native PostHog dashboards panel (#2171)', () => {
    it('renders allowlisted native panels, table and authenticated fallback links', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogEmbeds, {
                initialState: { status: 'ready', result: readyResult },
            }),
        )
        expect(html).toContain('PostHog dashboards (native)')
        expect(html).toContain('Enabled')
        expect(html).toContain('Activation overview')
        expect(html).toContain('Aggregate onboarding funnel')
        expect(html).toContain('Activation trend')
        expect(html).toContain('Trends'.toLowerCase())
        expect(html).toContain('Native panel')
        expect(html).toContain(
            'href="https://us.posthog.com/project/756020/dashboard/12345"',
        )
        expect(html).not.toContain('<iframe')
        expect(html).not.toContain('embed/')
        expect(html).not.toContain('share_token')
        expect(html).not.toContain('phx_')
        expect(html).toContain('No PII')
        expect(html).toContain('Native insight charts')
    })

    it('renders native SVG sparklines, bars and metrics with generic labels only', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogEmbeds, {
                initialState: { status: 'ready', result: readyResult },
            }),
        )
        expect(html).toContain('<svg')
        expect(html).toContain('polyline')
        expect(html).toContain(
            'aria-label="Activation trend Series 1 trend chart, 2 points, latest 5"',
        )
        expect(html).toContain('Series 1')
        expect(html).toContain('2026-12-01')
        expect(html).toContain('2026-12-02')
        expect(html).toContain('Weekly active metric value:')
        expect(html).toContain('42')
        expect(html).toContain('Sum of points')
        expect(html).toContain('Metadata only')
        expect(html).toContain('Item 1')
        expect(html).toContain('Item 2')
        expect(html).toContain('aria-label="Plan mix bar chart"')
        expect(html).toContain('bg-accent')
        expect(html).toContain('tabular-nums')
        expect(html).not.toContain('person@example.com')
        expect(html).not.toContain('SELECT')
        expect(html).not.toContain('<iframe')
        expect(html).not.toContain('posthog-js')
        expect(html).not.toContain('gradient')
        expect(html).toContain('projected server-side')
        expect(html).toContain('upstream labels')
        expect(html).toContain('no share tokens')
        expect(html).toContain('iframes')
    })

    it('shows safe unavailable, unsupported and not-fetched chart notes', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogEmbeds, {
                initialState: { status: 'ready', result: readyResult },
            }),
        )
        expect(html).toContain(
            'Chart unavailable: this insight type is metadata-only in the native view.',
        )
        expect(html).toContain(
            'Chart unavailable: safe numeric chart data could not be projected for this insight.',
        )

        const degraded: AdminPostHogEmbedsResponse = {
            ...readyResult,
            dashboards: [
                {
                    ...readyResult.dashboards[0],
                    chart_insights_limit: 4,
                    chart_insights_truncated: true,
                    insights: [
                        readyResult.dashboards[0].insights[3],
                        readyResult.dashboards[0].insights[4],
                        {
                            ...readyResult.dashboards[0].insights[0],
                            id: '104',
                            short_id: 'abc_6',
                            name: 'Deferred chart',
                            chart: { status: 'not_fetched' },
                        },
                    ],
                },
            ],
        }
        const degradedHtml = renderToStaticMarkup(
            createElement(AdminPostHogEmbeds, {
                initialState: { status: 'ready', result: degraded },
            }),
        )
        expect(degradedHtml).not.toContain('<svg')
        expect(degradedHtml).toContain('metadata-only')
        expect(degradedHtml).toContain('Chart unavailable')
        expect(degradedHtml).toContain('Chart not loaded')
        expect(degradedHtml).toContain('limited to the first 4 insights')
    })

    it('shows explicit not-configured and retryable error states', () => {
        const notConfigured = renderToStaticMarkup(
            createElement(AdminPostHogEmbeds, {
                initialState: { status: 'not_configured' },
            }),
        )
        expect(notConfigured).toContain('Native PostHog dashboards are not configured')
        expect(notConfigured).toContain('Not configured')
        expect(notConfigured).toContain('Public share links, embed')
        expect(notConfigured).toContain('iframe')
        expect(
            isPostHogEmbedsNotConfiguredError(
                Object.assign(new Error('HTTP 503'), {
                    code: 'not_configured',
                    status: 'not_configured',
                }),
            ),
        ).toBe(true)
        expect(isPostHogEmbedsNotConfiguredError(new Error('HTTP 502: upstream_error'))).toBe(
            false,
        )

        const error = renderToStaticMarkup(
            createElement(AdminPostHogEmbeds, {
                initialState: { status: 'error', error: 'HTTP 502: PostHog request failed.' },
            }),
        )
        expect(error).toContain('Dashboard projection unavailable')
        expect(error).toContain('Retry')
        expect(error).not.toContain('not configured')
    })

    it('wires the admin-only Analytics tab and API client without iframe or public tokens', () => {
        const page = read('../app/admin/page.tsx')
        const component = read('../components/admin/AdminPostHogEmbeds.tsx')
        const apiClient = read('../lib/api-client.ts')
        const route = repoRead('backend/app/api/admin_posthog_controls_routes.py')
        const service = repoRead('backend/app/services/posthog_embed_service.py')
        const docs = repoRead('docs/POSTHOG.md')
        const nextConfig = repoRead('frontend/next.config.js')

        expect(page).toContain("import AdminPostHogEmbeds from '@/components/admin/AdminPostHogEmbeds'")
        expect(page).toContain('<AdminPostHogEmbeds />')
        expect(apiClient).toContain('getAdminPostHogEmbeds')
        expect(apiClient).toContain('/admin/posthog/embeds')
        expect(component).toContain('getAdminPostHogEmbeds')
        expect(component).not.toContain('<iframe')
        expect(component).not.toContain('dangerouslySetInnerHTML')
        expect(component).not.toContain('posthog-js')
        expect(component).not.toContain('/embedded/')
        expect(component).not.toContain('linearGradient')
        expect(component).toContain('Native insight charts')
        expect(service).toContain('MAX_CHART_INSIGHTS_PER_DASHBOARD')
        expect(route).toContain('admin.posthog.embeds.read')
        expect(route).toContain('Cache-Control')
        expect(service).toContain('public_sharing_used')
        expect(service).not.toContain('/embedded/')
        expect(service).not.toContain('share_token')
        expect(docs).toContain('Native admin dashboards (issue #2171)')
        expect(docs.toLowerCase()).toContain('public-token caveat')
        expect(docs).toContain('no `frame-src` exception')
        expect(docs).toContain('Native numeric charts')
        expect(docs).toContain('MAX_CHART_INSIGHTS_PER_DASHBOARD = 6')
        expect(docs).toContain('`Series 1`')
        expect(docs).toContain('no CSP change')
        expect(docs).toContain('remains tracked on #2171')
        expect(nextConfig).not.toContain('frame-src')
    })
})
