import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin revenue geography breakdown', () => {
    const billing = read('../components/admin/AdminBilling.tsx')
    const geo = read('../components/admin/AdminRevenueGeoBreakdown.tsx')
    const apiClient = read('../lib/api-client.ts')

    it('wires the dedicated geography component into the billing screen', () => {
        expect(billing).toContain("import AdminRevenueGeoBreakdown from './AdminRevenueGeoBreakdown'")
        expect(billing).toContain('<AdminRevenueGeoBreakdown')
        expect(billing).toContain('start={dateBoundary(windowStart)}')
        expect(billing).toContain('end={dateBoundary(windowEnd, true)}')
        expect(billing).toContain('refreshKey={refreshKey}')
    })

    it('renders filters, per-currency summaries, tables, suppression, badges and CSV export', () => {
        expect(geo).toContain('Revenue by country, currency &amp; payment method')
        expect(geo).toContain('Currency filter')
        expect(geo).toContain('Country filter')
        expect(geo).toContain('Payment method filter')
        expect(geo).toContain('AdminCohortToggle')
        expect(geo).toContain('include_internal')
        expect(geo).toContain('by_currency')
        expect(geo).toContain('by_country')
        expect(geo).toContain('by_payment_method')
        expect(geo).toContain('Unknown country')
        expect(geo).toContain('suppressed_rows')
        expect(geo).toContain('suppressed_net_minor')
        expect(geo).toContain('caveats')
        expect(geo).toContain('Reconciled')
        expect(geo).toContain('Needs review')
        expect(geo).toContain('Export CSV')
        expect(geo).toContain('formatMoney')
    })

    it('exposes typed JSON and CSV API methods', () => {
        expect(apiClient).toContain('AdminRevenueGeoBreakdown')
        expect(apiClient).toContain('getAdminRevenueGeoBreakdown')
        expect(apiClient).toContain('downloadAdminRevenueGeoBreakdownCsv')
        expect(apiClient).toContain('/admin/billing/revenue-breakdown?')
        expect(apiClient).toContain('/admin/billing/revenue-breakdown/export.csv?')
        expect(apiClient).toContain("qs.set('payment_method', params.payment_method)")
    })

    it('never renders customer identifiers, provider payment ids or payloads', () => {
        expect(geo).not.toContain('email')
        expect(geo).not.toContain('user_id')
        expect(geo).not.toContain('provider_payment_id')
        expect(geo).not.toContain('payload')
        expect(geo).not.toContain('card')
    })
})
