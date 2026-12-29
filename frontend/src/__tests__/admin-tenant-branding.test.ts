import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import AdminTenantBranding, {
    TenantBrandingReport,
} from '@/components/admin/AdminTenantBranding'
import type { AdminTenantBrandingResponse } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const definitions = {
    logo_url: 'Logo URL is set to a non-empty public HTTPS URL.',
    primary_color: 'Primary brand color is set.',
    custom_domain: 'Custom domain is configured and DNS ownership is verified.',
}

function report(
    overrides: Partial<AdminTenantBrandingResponse> = {},
): AdminTenantBrandingResponse {
    return {
        minimum_group_size: 5,
        generated_at: '2026-12-30T00:00:00Z',
        definitions,
        suppressed: false,
        suppression: {
            minimum_group_size: 5,
            totals_suppressed: false,
            suppressed_plan_groups: 1,
            rule: 'Plan groups below five active tenants are withheld.',
        },
        totals: {
            tenants: 9,
            fields: {
                logo_url: {
                    complete: 6,
                    incomplete: 3,
                    complete_percent: 66.67,
                    incomplete_percent: 33.33,
                },
                primary_color: {
                    complete: 7,
                    incomplete: 2,
                    complete_percent: 77.78,
                    incomplete_percent: 22.22,
                },
                custom_domain: {
                    complete: 4,
                    incomplete: 5,
                    complete_percent: 44.44,
                    incomplete_percent: 55.56,
                    configured: 5,
                    configured_percent: 55.56,
                    verified: 4,
                    verified_percent: 44.44,
                },
            },
            fully_complete: 3,
            fully_complete_percent: 33.33,
        },
        plans: [
            {
                plan_id: 'agency',
                suppressed: false,
                tenants: 5,
                fields: {
                    logo_url: {
                        complete: 4,
                        incomplete: 1,
                        complete_percent: 80,
                        incomplete_percent: 20,
                    },
                    primary_color: {
                        complete: 4,
                        incomplete: 1,
                        complete_percent: 80,
                        incomplete_percent: 20,
                    },
                    custom_domain: {
                        complete: 2,
                        incomplete: 3,
                        complete_percent: 40,
                        incomplete_percent: 60,
                        configured: 3,
                        configured_percent: 60,
                        verified: 2,
                        verified_percent: 40,
                    },
                },
                fully_complete: 2,
                fully_complete_percent: 40,
            },
        ],
        suppressed_plan_groups: 1,
        privacy: {
            aggregate_only: true,
            tenant_identifiers_included: false,
            tenant_branding_values_included: false,
            fields_excluded: ['tenant id', 'tenant name', 'tenant email'],
        },
        notes: [],
        ...overrides,
    }
}

describe('admin tenant branding adoption', () => {
    const page = read('../app/admin/page.tsx')
    const componentSource = read('../components/admin/AdminTenantBranding.tsx')
    const apiClient = read('../lib/api-client.ts')
    const tenantPage = read('../app/admin/tenant/page.tsx')

    it('is wired into the product section from a dedicated component', () => {
        expect(page).toContain(
            "import AdminTenantBranding from '@/components/admin/AdminTenantBranding'",
        )
        expect(page).toContain('<AdminTenantBranding />')
        expect(componentSource).toContain('Tenant branding adoption')
        expect(componentSource).toContain('getAdminTenantBranding')
        expect(apiClient).toContain('/admin/tenants/branding')
        expect(apiClient).toContain('AdminTenantBrandingResponse')
    })

    it('adds a typed API client method for the admin-only aggregate', () => {
        expect(apiClient).toContain('getAdminTenantBranding(params?: {')
        expect(apiClient).toContain('applyCohortQuery(qs, params?.include_internal)')
        expect(apiClient).toContain('return this.request<AdminTenantBrandingResponse>(`/admin/tenants/branding${suffix}`)')
        expect(apiClient).toContain('AdminTenantBrandingPlan')
        expect(apiClient).toContain('TenantBrandingSummary')
    })

    it('mounts the component and renders loading state', () => {
        const html = renderToStaticMarkup(createElement(AdminTenantBranding))
        expect(html).toContain('Tenant branding adoption')
        expect(html).toContain('Loading tenant branding adoption')
    })

    it('renders totals, field definitions, plan rows and privacy copy', () => {
        const html = renderToStaticMarkup(
            createElement(TenantBrandingReport, {
                data: report(),
                loading: false,
                error: null,
                onRefresh: () => undefined,
            }),
        )
        expect(html).toContain('Active tenants')
        expect(html).toContain('Fully complete')
        expect(html).toContain('Domain verified')
        expect(html).toContain('Logo')
        expect(html).toContain('Primary color')
        expect(html).toContain('Custom domain')
        expect(html).toContain('Configured')
        expect(html).toContain('Verified')
        expect(html).toContain('44.4%')
        expect(html).toContain('agency')
        expect(html).toContain('66.7%')
        expect(html).toContain('Custom domain is configured and DNS ownership is verified.')
        expect(html).toContain('1 plan group suppressed')
        expect(html).toContain('tenant ids, names, emails, slugs, logo URLs and custom domains')
        expect(html).toContain('never returned')
    })

    it('withholds overall totals and plan rows below the five-tenant floor', () => {
        const html = renderToStaticMarkup(
            createElement(TenantBrandingReport, {
                data: report({
                    suppressed: true,
                    totals: null,
                    plans: [],
                    suppressed_plan_groups: 2,
                }),
                loading: false,
                error: null,
                onRefresh: () => undefined,
            }),
        )
        expect(html).toContain('Overall totals are withheld because fewer than 5 active')
        expect(html).toContain('No plan group has reached five active tenants yet.')
        expect(html).toContain('2 plan groups suppressed')
        expect(html).not.toContain('Active tenants')
    })

    it('documents five-tenant suppression and never renders tenant-identifying fields', () => {
        expect(componentSource).toContain('minimum_group_size')
        expect(componentSource).toContain('suppressed_plan_groups')
        expect(componentSource).toContain('five active tenants')
        for (const forbidden of [
            'tenant_name',
            'tenant_id',
            'tenant_slug',
            'owner_email',
            'logo_url: string',
            'custom_domain: string',
            'dangerouslySetInnerHTML',
        ]) {
            expect(componentSource).not.toContain(forbidden)
        }
    })

    it('shows the tenant-admin completion checklist with definitions and timestamps', () => {
        expect(tenantPage).toContain('Branding completion')
        expect(tenantPage).toContain('BrandingCompletionChecklist')
        expect(tenantPage).toContain('selected.branding')
        expect(tenantPage).toContain('Completed:')
        expect(tenantPage).toContain('Missing:')
        expect(tenantPage).toContain('Last updated:')
        expect(tenantPage).toContain('branding.definitions')
        expect(tenantPage).toContain('branding.completion_percent')
        expect(tenantPage).toContain('Configured, not verified')
        expect(tenantPage).toContain('info.branding')
        expect(apiClient).toContain('TenantResponse')
        expect(apiClient).toContain('branding?: TenantBrandingSummary | null')
    })
})
