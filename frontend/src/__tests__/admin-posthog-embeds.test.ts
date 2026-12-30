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
                },
            ],
            insight_count: 1,
            total_insights: 1,
            insights_truncated: false,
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
        expect(route).toContain('admin.posthog.embeds.read')
        expect(route).toContain('Cache-Control')
        expect(service).toContain('public_sharing_used')
        expect(service).not.toContain('/embedded/')
        expect(service).not.toContain('share_token')
        expect(docs).toContain('Native admin dashboards (issue #2171)')
        expect(docs.toLowerCase()).toContain('public-token caveat')
        expect(docs).toContain('no `frame-src` exception')
        expect(nextConfig).not.toContain('frame-src')
    })
})
