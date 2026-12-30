import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminProviderStatus from '@/components/admin/AdminProviderStatus'
import type { AdminProviderStatusEntry, AdminProviderStatusResponse } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

function provider(
    overrides: Partial<AdminProviderStatusEntry> &
        Pick<AdminProviderStatusEntry, 'key' | 'name' | 'status'>
): AdminProviderStatusEntry {
    return {
        last_checked: '2026-12-30T00:00:00+00:00',
        last_success: '2026-12-30T00:00:00+00:00',
        source_url: `https://status.example/${overrides.key}/`,
        incidents: [],
        scheduled_maintenances: [],
        ...overrides,
    }
}

function snapshot(providers: AdminProviderStatusEntry[]): AdminProviderStatusResponse {
    return {
        generated_at: '2026-12-30T00:00:00+00:00',
        cached: false,
        providers,
    }
}

function render(data: AdminProviderStatusResponse): string {
    return renderToStaticMarkup(createElement(AdminProviderStatus, { snapshotOverride: data }))
}

describe('admin provider status feeds', () => {
    const component = read('../components/admin/AdminProviderStatus.tsx')
    const operations = read('../components/admin/AdminOperations.tsx')
    const adminPage = read('../app/admin/page.tsx')
    const apiClient = read('../lib/api-client.ts')

    it('wires the cached provider status endpoint through the API client and operations UI', () => {
        expect(apiClient).toContain('AdminProviderStatusValue')
        expect(apiClient).toContain('AdminProviderIncident')
        expect(apiClient).toContain('AdminProviderStatusEntry')
        expect(apiClient).toContain('AdminProviderStatusResponse')
        expect(apiClient).toContain('scheduled_maintenances')
        expect(apiClient).toContain('getAdminProviderStatuses')
        expect(apiClient).toContain("'/admin/operations/providers'")
        expect(component).toContain('getAdminProviderStatuses')
        expect(operations).toContain(
            "import AdminProviderStatus from '@/components/admin/AdminProviderStatus'"
        )
        expect(operations).toContain('<AdminProviderStatus refreshKey={refreshKey} />')
        expect(adminPage).toContain(
            "import AdminProviderStatus from '@/components/admin/AdminProviderStatus'"
        )
        expect(adminPage).toContain('<AdminProviderStatus />')
    })

    it('renders all-operational providers as healthy with incident links', () => {
        const html = render(
            snapshot([
                provider({
                    key: 'upstash',
                    name: 'Upstash',
                    status: 'operational',
                    incidents: [
                        {
                            title: 'Monitoring Redis latency',
                            url: 'https://status.upstash.com/incidents/ok',
                            status: 'monitoring',
                            updated_at: '2026-12-29T23:00:00+00:00',
                        },
                    ],
                }),
                provider({ key: 'resend', name: 'Resend', status: 'operational' }),
            ])
        )
        expect(html).toContain('Provider status')
        expect(html).toContain('All reported providers healthy')
        expect(html).toContain('Operational')
        expect(html).toContain('Last checked')
        expect(html).toContain('Last success')
        expect(html).toContain('Monitoring Redis latency')
        expect(html).toContain('href="https://status.upstash.com/incidents/ok"')
        expect(html).toContain('target="_blank"')
        expect(html).toContain('rel="noreferrer"')
        expect(html).not.toContain('need attention')
        expect(html).not.toContain('unknown')
    })

    it('counts only degraded and outage as needing attention and separates unknown and maintenance', () => {
        const html = render(
            snapshot([
                provider({
                    key: 'upstash',
                    name: 'Upstash',
                    status: 'degraded',
                    incidents: [
                        {
                            title: 'Elevated Redis latency',
                            url: 'https://status.upstash.com/incidents/latency',
                            status: 'investigating',
                            updated_at: null,
                        },
                    ],
                }),
                provider({
                    key: 'resend',
                    name: 'Resend',
                    status: 'outage',
                    incidents: [
                        {
                            title: 'Email delivery outage',
                            url: 'javascript:alert(1)',
                            status: 'monitoring',
                            updated_at: null,
                        },
                    ],
                }),
                provider({
                    key: 'dodo',
                    name: 'Dodo Payments',
                    status: 'unknown',
                    last_success: null,
                    detail: 'status_not_reported',
                    incidents: [
                        {
                            title: 'Checkout is offline',
                            url: 'https://status.dodopayments.com/incidents/checkout',
                            status: 'reported',
                            updated_at: null,
                        },
                    ],
                }),
                provider({
                    key: 'neon',
                    name: 'Neon',
                    status: 'unknown',
                    last_success: null,
                    detail: 'unavailable',
                }),
                provider({ key: 'modal', name: 'Modal', status: 'maintenance' }),
            ])
        )
        expect(html).toContain('2 need attention')
        expect(html).toContain('2 unknown')
        expect(html).toContain('1 maintenance')
        expect(html).not.toContain('All reported providers healthy')
        expect(html).toContain('Degraded')
        expect(html).toContain('Outage')
        expect(html).toContain('Unknown')
        expect(html).toContain('Maintenance')
        expect(html).toContain('Feed does not report current status')
        expect(html).toContain('Status feed unavailable')
        expect(html).toContain('status unknown')
        expect(html).toContain('Elevated Redis latency')
        expect(html).toContain('Checkout is offline')
        // Unsafe incident URLs fall back to the provider status page.
        expect(html).toContain('href="https://status.example/resend/"')
        expect(html).not.toContain('javascript:alert(1)')
        expect(html).not.toContain('href="javascript:')
    })

    it('does not claim healthy when providers are unknown or in maintenance', () => {
        const unknownOnly = render(
            snapshot([provider({ key: 'dodo', name: 'Dodo Payments', status: 'unknown' })])
        )
        expect(unknownOnly).toContain('1 unknown')
        expect(unknownOnly).not.toContain('All reported providers healthy')
        expect(unknownOnly).not.toContain('need attention')

        const maintenanceOnly = render(
            snapshot([provider({ key: 'modal', name: 'Modal', status: 'maintenance' })])
        )
        expect(maintenanceOnly).toContain('1 maintenance')
        expect(maintenanceOnly).not.toContain('All reported providers healthy')
        expect(maintenanceOnly).not.toContain('need attention')

        const empty = render(snapshot([]))
        expect(empty).toContain('No provider status feeds configured.')
        expect(empty).not.toContain('All reported providers healthy')
    })

    it('renders scheduled maintenance separately from active incidents without contradicting status', () => {
        const html = render(
            snapshot([
                provider({
                    key: 'upstash',
                    name: 'Upstash',
                    status: 'operational',
                    scheduled_maintenances: [
                        {
                            title: 'Database upgrade window',
                            url: 'https://status.upstash.com/maintenance/db-upgrade',
                            status: 'scheduled',
                            updated_at: '2027-01-05T10:00:00+00:00',
                        },
                    ],
                }),
            ])
        )
        expect(html).toContain('All reported providers healthy')
        expect(html).toContain('Scheduled maintenance')
        expect(html).toContain('Database upgrade window')
        expect(html).toContain('Scheduled')
        expect(html).toContain('href="https://status.upstash.com/maintenance/db-upgrade"')
        expect(html).not.toContain('Incidents')
        expect(html).not.toContain('Maintenance</span>')
    })

    it('keeps provider status read-only with no credentials or customer data', () => {
        const html = render(
            snapshot([
                provider({
                    key: 'dodo',
                    name: 'Dodo Payments',
                    status: 'unknown',
                    detail: 'status_not_reported',
                }),
            ])
        )
        for (const forbidden of [
            'REDIS_PASSWORD',
            'CELERY_BROKER_URL',
            'MINIO_SECRET_KEY',
            'DODO_API_KEY',
            'RESEND_API_KEY',
            'DATABASE_URL',
            'dodo-secret-sentinel',
            'resend-secret-sentinel',
            'latex_content',
            'customer_email',
            'localStorage',
            'sessionStorage',
            'document.cookie',
        ]) {
            expect(html).not.toContain(forbidden)
            expect(component).not.toContain(forbidden)
        }
        expect(operations).toContain('<AdminProviderStatus refreshKey={refreshKey} />')
    })
})
