import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import AdminTenantBranding, {
    TenantBrandingReport,
} from '@/components/admin/AdminTenantBranding'
import { BrandingCompletionChecklist } from '@/components/admin/BrandingCompletionChecklist'
import type {
    AdminTenantBrandingResponse,
    TenantBrandingSummary,
} from '@/lib/api-client'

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
            suppressed_plan_groups: 2,
            rule: 'Plan groups below five active tenants are withheld.',
        },
        totals: {
            tenants: 10,
            fields: {
                logo_url: {
                    complete: 6,
                    incomplete: 4,
                    complete_percent: 60,
                    incomplete_percent: 40,
                },
                primary_color: {
                    complete: 7,
                    incomplete: 3,
                    complete_percent: 70,
                    incomplete_percent: 30,
                },
                custom_domain: {
                    complete: 4,
                    incomplete: 6,
                    complete_percent: 40,
                    incomplete_percent: 60,
                    configured: 5,
                    configured_percent: 50,
                    verified: 4,
                    verified_percent: 40,
                },
            },
            fully_complete: 3,
            fully_complete_percent: 30,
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
        suppressed_plan_groups: 2,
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
    const checklistSource = read('../components/admin/BrandingCompletionChecklist.tsx')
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
        expect(html).toContain('40.0%')
        expect(html).toContain('agency')
        expect(html).toContain('60.0%')
        expect(html).toContain('70.0%')
        expect(html).toContain('Custom domain is configured and DNS ownership is verified.')
        expect(html).toContain('2 plan groups withheld for privacy')
        expect(html).toContain('minimum group size 5')
        expect(html).toContain('tenant ids, names, emails, slugs, logo URLs and custom domains')
        expect(html).toContain('never returned')
        expect(html).toContain('Last updated follows tenant creation or an actual logo')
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
        expect(html).toContain('No plan groups are visible under the current suppression rules.')
        expect(html).toContain('2 plan groups withheld for privacy')
        expect(html).not.toContain('Active tenants')
    })

    it('documents suppression neutrally and never renders tenant-identifying fields', () => {
        expect(componentSource).toContain('minimum_group_size')
        expect(componentSource).toContain('suppressed_plan_groups')
        expect(componentSource).toContain('withheld for privacy')
        expect(componentSource).toContain('complementary')
        expect(componentSource).not.toContain('suppressed (&lt;')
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

    it('moves the tenant checklist out of the Next.js page module', () => {
        expect(tenantPage).toContain(
            "import { BrandingCompletionChecklist } from '@/components/admin/BrandingCompletionChecklist'",
        )
        expect(tenantPage).toContain('<BrandingCompletionChecklist branding={selected.branding} />')
        expect(tenantPage).toContain('info.branding')
        expect(tenantPage).not.toMatch(/^export\s+(?!default)/m)
        expect(tenantPage).not.toContain("'use client'\n\nexport function BrandingCompletionChecklist")
        expect(checklistSource).toContain('Branding completion')
        expect(checklistSource).toContain('Completed:')
        expect(checklistSource).toContain('Missing:')
        expect(checklistSource).toContain('Last updated:')
        expect(checklistSource).toContain('branding.definitions')
        expect(checklistSource).toContain('branding.completion_percent')
        expect(checklistSource).toContain('Configured, not verified')
        expect(checklistSource).toContain('branding.notes')
        expect(apiClient).toContain('TenantResponse')
        expect(apiClient).toContain('branding?: TenantBrandingSummary | null')
    })

    it('renders the tenant-admin completion checklist with definitions and timestamps', () => {
        const branding: TenantBrandingSummary = {
            definitions,
            fields: {
                logo_url: { complete: true, configured: true },
                primary_color: { complete: true, configured: true },
                custom_domain: { complete: false, configured: true, verified: false },
            },
            completed_fields: ['logo_url', 'primary_color'],
            missing_fields: ['custom_domain'],
            completed_count: 2,
            total_fields: 3,
            completion_percent: 66.67,
            fully_complete: false,
            last_updated: '2026-12-30T00:00:00Z',
            notes: [
                'last_updated records tenant creation or an actual logo, color or domain change.',
            ],
            generated_at: '2026-12-30T00:00:00Z',
        }
        const html = renderToStaticMarkup(
            createElement(BrandingCompletionChecklist, { branding }),
        )
        expect(html).toContain('Branding completion')
        expect(html).toContain('67% complete')
        expect(html).toContain('2 of 3 fields complete')
        expect(html).toContain('Configured, not verified')
        expect(html).toContain('Completed: </span>Logo, Primary color')
        expect(html).toContain('Missing: </span>Custom domain')
        expect(html).toContain('Last updated: ')
        expect(html).toContain('last_updated records tenant creation')
        expect(renderToStaticMarkup(createElement(BrandingCompletionChecklist, {}))).toBe('')
    })
})
