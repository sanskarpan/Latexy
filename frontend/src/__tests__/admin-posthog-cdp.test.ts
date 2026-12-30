import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminPostHogCdp, {
    isPostHogCdpNotConfiguredError,
} from '@/components/admin/AdminPostHogCdp'
import type { AdminPostHogCdpStatus } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
const repoRead = (path: string) => read(`../../../${path}`)

const readyResult: AdminPostHogCdpStatus = {
    status: 'configured',
    enabled: true,
    configured: true,
    privacy_api_key_configured: true,
    project_id: '756020',
    api_host: 'https://us.posthog.com',
    approved_destination_ids: ['11111111-1111-4111-8111-111111111111'],
    approved_destination_count: 1,
    approved_destinations_valid: true,
    config_error: null,
    missing: [],
    required_env: [
        'POSTHOG_CDP_ENABLED',
        'POSTHOG_PRIVACY_API_KEY',
        'POSTHOG_CDP_APPROVED_DESTINATION_IDS',
    ],
    privacy_key_repr_hidden: true,
    broad_admin_key_used_for_writes: false,
    destinations_status: 'ok',
    destinations_error_code: null,
    destinations: [
        {
            id: '11111111-1111-4111-8111-111111111111',
            name: 'Warehouse',
            type: 'destination',
            enabled: true,
            approved: true,
            updated_at: '2026-12-02T00:00:00Z',
            delivery: {
                status: 'ok',
                series: [{ name: 'success', points: 2, total: 7, last: 4 }],
                total: 7,
                points: 2,
            },
        },
        {
            id: '22222222-2222-4222-8222-222222222222',
            name: 'Unreviewed CRM',
            type: 'destination',
            enabled: false,
            approved: false,
            updated_at: null,
            delivery: { status: 'unknown', series: [], total: null, points: 0 },
        },
    ],
    fallback_url: 'https://us.posthog.com/project/756020/pipeline/destinations',
    lifecycle_events: [
        { event: 'backend_signup', properties: ['provider', 'surface'] },
        {
            event: 'backend_payment_succeeded',
            properties: ['amount', 'currency', 'plan_key', 'provider', 'surface'],
        },
        { event: 'backend_account_deletion_completed', properties: [] },
    ],
    queue: {
        pending: 2,
        processing: 1,
        completed: 8,
        failed: 1,
        total: 12,
        oldest_pending_age_seconds: 120,
        oldest_processing_age_seconds: 45,
        oldest_failed_age_seconds: 3600,
        last_error_code: 'upstream_error',
    },
    generated_at: '2026-12-30T00:00:00+00:00',
    read_only: true,
    destination_setup: 'operator_only',
    secrets_exposed: false,
}

describe('admin PostHog CDP status panel (#2172)', () => {
    it('renders read-only config, destinations, lifecycle taxonomy, metrics and queue', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: { status: 'ready', result: readyResult },
            }),
        )
        expect(html).toContain('PostHog CDP propagation')
        expect(html).toContain('Configured')
        expect(html).toContain('Warehouse')
        expect(html).toContain('Approved')
        expect(html).toContain('Unreviewed CRM')
        expect(html).toContain('Unapproved')
        expect(html).toContain('2 points')
        expect(html).toContain('Unknown')
        expect(html).toContain('backend_signup')
        expect(html).toContain('upstream_error')
        expect(html).toContain('Oldest pending')
        expect(html).toContain(
            'href="https://us.posthog.com/project/756020/pipeline/destinations"',
        )
        expect(html).toContain('Operator-only boundary')
        expect(html).not.toContain('<input')
        expect(html).not.toContain('<form')
        expect(html).not.toContain('type="url"')
        expect(html).not.toContain('<iframe')
    })

    it('renders disabled/not-configured and retryable error states', () => {
        const disabled = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: {
                    status: 'ready',
                    result: {
                        ...readyResult,
                        status: 'disabled',
                        enabled: false,
                        configured: false,
                        privacy_api_key_configured: false,
                        approved_destination_count: 0,
                        approved_destinations_valid: true,
                        missing: ['POSTHOG_CDP_ENABLED', 'POSTHOG_PRIVACY_API_KEY'],
                        destinations_status: 'not_configured',
                        destinations: [],
                    },
                },
            }),
        )
        expect(disabled).toContain('CDP propagation is disabled')
        expect(disabled).toContain('POSTHOG_CDP_ENABLED')
        expect(disabled).toContain('Destination projection')

        const notConfigured = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: { status: 'not_configured' },
            }),
        )
        expect(notConfigured).toContain('PostHog CDP propagation is not configured')
        expect(
            isPostHogCdpNotConfiguredError({ detail: { code: 'not_configured' } }),
        ).toBe(true)
        expect(isPostHogCdpNotConfiguredError(new Error('HTTP 502: upstream_error'))).toBe(
            false,
        )

        const error = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: { status: 'error', error: 'HTTP 502: status failed' },
            }),
        )
        expect(error).toContain('CDP status unavailable')
        expect(error).toContain('Retry')
        expect(error).toContain('HTTP 502: status failed')
    })

    it('wires the admin operations surface, API client and docs without credential inputs', () => {
        const page = read('../app/admin/page.tsx')
        const component = read('../components/admin/AdminPostHogCdp.tsx')
        const apiClient = read('../lib/api-client.ts')
        const route = repoRead('backend/app/api/admin_posthog_controls_routes.py')
        const service = repoRead('backend/app/services/posthog_cdp_service.py')
        const docs = repoRead('docs/POSTHOG.md')

        expect(page).toContain("import AdminPostHogCdp from '@/components/admin/AdminPostHogCdp'")
        expect(page).toContain('{canAdmin && <AdminPostHogCdp />}')
        expect(apiClient).toContain('getAdminPostHogCdpStatus')
        expect(apiClient).toContain('/admin/posthog/cdp/status')
        expect(component).toContain('getAdminPostHogCdpStatus')
        expect(component).not.toContain('<input')
        expect(component).not.toContain('<textarea')
        expect(component).not.toContain('<form')
        expect(component).not.toContain('dangerouslySetInnerHTML')
        expect(component).not.toContain('api_key =')
        expect(route).toContain('admin.posthog.cdp.status')
        expect(route).toContain('Cache-Control')
        expect(service).toContain('CDP_LIFECYCLE_EVENTS')
        expect(service).toContain('POSTHOG_PRIVACY_API_KEY')
        expect(service).not.toContain('POSTHOG_PERSONAL_API_KEY')
        expect(docs).toContain('Lifecycle-only CDP exports and privacy propagation (issue #2172)')
        expect(docs).toContain('Operator destination-side deletion caveat')
        expect(docs).toContain('posthog.cdp_propagation')
    })
})
