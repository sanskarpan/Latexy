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
