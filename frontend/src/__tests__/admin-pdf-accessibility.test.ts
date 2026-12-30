import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AdminPdfAccessibilityView } from '@/components/admin/AdminPdfAccessibility'
import { apiClient, type AdminPdfAccessibilityResponse } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

function metrics(overrides: Partial<AdminPdfAccessibilityResponse['totals']> = {}) {
    const base: AdminPdfAccessibilityResponse['totals'] = {
        compilations: 5,
        tagged: { yes: 3, no: 1, unknown: 1 },
        structure_tree: { present: 3, missing: 1, unknown: 1 },
        pdfua_status: { pass: 1, fail: 1, not_validated: 2, unavailable: 1 },
        validator: { verapdf: 2, none: 3 },
        language: {
            present: 3,
            missing: 2,
            languages: [{ language: 'en-US', compilations: 3 }],
        },
        failure_reasons: [
            { reason: 'untagged_pdf', label: 'The PDF catalog does not declare tagged structure.', count: 1 },
            { reason: 'verapdf_failed', label: 'PDF/UA validation reported failures.', count: 1 },
        ],
        tagging_status: { not_requested: 3, applied: 1, fallback: 1 },
        tagging_fallback_reasons: [
            {
                reason: 'feature_disabled',
                label: 'Tagged PDF is disabled by the server rollout flag.',
                count: 1,
            },
        ],
        compiler_versions: [
            {
                compiler: 'pdflatex',
                compiler_version: '3.14159265',
                engine_fingerprint: 'oci:sha256:abc',
                compilations: 5,
            },
        ],
    }
    return { ...base, ...overrides }
}

function fixture(
    overrides: Partial<AdminPdfAccessibilityResponse> = {},
): AdminPdfAccessibilityResponse {
    const totals = metrics()
    return {
        schema_version: 1,
        days: 30,
        period: {
            start: '2035-01-01T00:00:00+00:00',
            end: '2035-01-31T00:00:00+00:00',
            days: 30,
            timezone: 'UTC',
            half_open: true,
        },
        filters: {
            days: 30,
            start_date: null,
            end_date: null,
            template_id: null,
            plan: null,
            include_internal: false,
        },
        minimum_compilations: 5,
        suppressed: false,
        suppression: {
            minimum_compilations: 5,
            rule: 'Hide template/plan groups with fewer than 5 compilations.',
            filtered_suppressed: false,
            complementary_suppressed: false,
            folded_bucket_threshold: 5,
            folded_bucket_label: 'Other (folded buckets under 5)',
            hidden_groups: 0,
            hidden_templates: 0,
            hidden_plans: 0,
            by_dimension: { template: 0, plan: 0, template_plan: 0 },
        },
        experimental: true,
        pdfua_compliance_claimed: false,
        pdfua_validator_evidence_required: true,
        issue_url: 'https://github.com/sanskarpan/Latexy/issues/1288',
        issue_reference: '#1288',
        disclosure:
            'PDF accessibility and tagging metadata is experimental diagnostic telemetry, not a PDF/UA compliance claim.',
        labels: {
            experimental: 'Experimental',
            unvalidated: 'Experimental — not validated as PDF/UA',
            not_validated: 'Not validated as PDF/UA',
        },
        definitions: {
            tagged: 'yes = catalog declares /Marked true; unknown = unparseable.',
            pdfua_status: 'pass/fail only with persisted validator evidence.',
        },
        retention: {
            source: 'compilations.pdf_accessibility (migration 0115)',
            durable_with_compilation: true,
            max_query_days: 366,
            pre_migration_rows: 'missing/unknown',
            note: 'Accessibility metadata is stored durably on the compilation row.',
        },
        totals,
        groups: [
            {
                template_id: '11111111-1111-1111-1111-111111111111',
                template_label: 'Classic',
                plan: 'pro',
                ...totals,
            },
        ],
        by_template: [
            {
                template_id: '11111111-1111-1111-1111-111111111111',
                template_label: 'Classic',
                ...totals,
            },
        ],
        by_plan: [{ plan: 'pro', ...totals }],
        reconciliation: {
            rows_scanned: 5,
            rows_truncated: false,
            joined_finalizations: 5,
            missing_reports: 0,
            invalid_reports: 0,
            missing_or_invalid_reports: 0,
            invalid_records: 0,
            hidden_by_suppression: false,
            source: 'compilations.pdf_accessibility durable compilation metadata (0115)',
        },
        privacy: {
            aggregate_only: true,
            per_user_rows: false,
            document_content_stored: false,
            content_fields_read: ['compilation template/plan/compiler dimensions'],
            content_fields_excluded: ['PDF bytes and extracted PDF text', 'LaTeX source'],
        },
        notes: [
            'PDF accessibility metadata is experimental diagnostic telemetry, not a PDF/UA compliance claim.',
            'Tracking issue: https://github.com/sanskarpan/Latexy/issues/1288',
        ],
        generated_at: '2035-02-01T00:00:00+00:00',
        ...overrides,
    }
}

const fetchMock = vi.fn<typeof fetch>(async () => {
    return new Response('{}', {
        status: 200,
        headers: { 'content-type': 'application/json' },
    })
})

beforeEach(() => {
    fetchMock.mockClear()
    vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
    vi.unstubAllGlobals()
})

describe('admin PDF accessibility API transport', () => {
    it('calls the aggregate endpoint with filters and cohort query handling', async () => {
        await apiClient.getAdminPdfAccessibility({
            days: 30,
            start_date: '2035-01-01',
            end_date: '2035-01-31',
            template_id: '11111111-1111-1111-1111-111111111111',
            plan: 'pro',
        })

        expect(fetchMock).toHaveBeenCalledTimes(1)
        const defaultUrl = new URL(String(fetchMock.mock.calls[0]?.[0]))
        expect(defaultUrl.pathname).toBe('/admin/analytics/pdf-accessibility')
        expect(defaultUrl.searchParams.get('days')).toBe('30')
        expect(defaultUrl.searchParams.get('start_date')).toBe('2035-01-01')
        expect(defaultUrl.searchParams.get('end_date')).toBe('2035-01-31')
        expect(defaultUrl.searchParams.get('template_id')).toBe(
            '11111111-1111-1111-1111-111111111111',
        )
        expect(defaultUrl.searchParams.get('plan')).toBe('pro')
        expect(defaultUrl.searchParams.has('include_internal')).toBe(false)

        fetchMock.mockClear()
        await apiClient.getAdminPdfAccessibility({ days: 7, include_internal: true })
        const includedUrl = new URL(String(fetchMock.mock.calls[0]?.[0]))
        expect(includedUrl.pathname).toBe('/admin/analytics/pdf-accessibility')
        expect(includedUrl.searchParams.get('include_internal')).toBe('true')
        expect(includedUrl.searchParams.get('days')).toBe('7')
    })
})

describe('admin PDF accessibility surface', () => {
    const page = read('../app/admin/page.tsx')
    const component = read('../components/admin/AdminPdfAccessibility.tsx')
    const apiClientSource = read('../lib/api-client.ts')

    it('is mounted in the admin Quality tab and uses the dedicated client method', () => {
        expect(page).toContain(
            "import AdminPdfAccessibility from '@/components/admin/AdminPdfAccessibility'",
        )
        expect(page).toContain('<AdminPdfAccessibility />')
        expect(page).toContain("{tab === 'quality' && (")
        expect(component).toContain('getAdminPdfAccessibility')
        expect(apiClientSource).toContain('/admin/analytics/pdf-accessibility')
        expect(apiClientSource).toContain('getAdminPdfAccessibility')
        expect(apiClientSource).toContain('AdminPdfAccessibilityResponse')
    })

    it('labels unvalidated status experimental and links to issue #1288', () => {
        expect(component).toContain('Experimental — not validated as PDF/UA')
        expect(component).toContain('PDF/UA pass')
        expect(component).toContain('PDF/UA fail')
        expect(component).toContain('Not validated')
        expect(component).toContain('https://github.com/sanskarpan/Latexy/issues/1288')
        expect(component).toContain('{issueReference}')
        expect(component).toContain('Metrics suppressed')
        expect(component).toContain('hidden under the')
        expect(component).toContain('Tagged unknown')
        expect(component).toContain('failure_reasons')
        expect(component).toContain('compiler_versions')
        expect(component).toContain('language')
    })

    it('makes no compliance or ATS claims', () => {
        expect(component).toContain('not a PDF/UA compliance claim')
        expect(component).not.toMatch(/\bATS\b/)
        expect(component.toLowerCase()).not.toContain('is pdf/ua compliant')
        expect(component.toLowerCase()).not.toContain('guarantees pdf/ua')
        expect(component.toLowerCase()).not.toContain('100% compliant')
        expect(component).toContain('never treated as a pass')
        expect(component).not.toContain('user_id')
        expect(component).not.toContain('job_id')
        expect(component).not.toContain('pdf_sha256')
        expect(component).not.toContain('latex_content')
    })

    it('renders experimental disclosure, issue link, stats and suppression states', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPdfAccessibilityView, { data: fixture() }),
        )
        expect(html).toContain('PDF accessibility and tagging status')
        expect(html).toContain('Experimental')
        expect(html).toContain('not validated as PDF/UA')
        expect(html).toContain('href="https://github.com/sanskarpan/Latexy/issues/1288"')
        expect(html).toContain('>#1288</a>')
        expect(html).toContain('Tagged yes')
        expect(html).toContain('Tagged no')
        expect(html).toContain('Tagged unknown')
        expect(html).toContain('Structure tree')
        expect(html).toContain('PDF/UA validator result')
        expect(html).toContain('Language metadata')
        expect(html).toContain('Failure reasons')
        expect(html).toContain('Tagging applied')
        expect(html).toContain('Tagging fallback')
        expect(html).toContain('Tagging status')
        expect(html).toContain('Tagging fallback reasons')
        expect(html).toContain('feature_disabled')
        expect(html).toContain('untagged_pdf')
        expect(html).toContain('pdflatex')
        expect(html).toContain('Classic · pro')
        expect(html).toContain('Reconciliation:')
        expect(html).toContain('stored durably on the compilation row')
        expect(html).toContain('not a PDF/UA compliance claim')
        expect(html).not.toMatch(/\bATS\b/)
        expect(html.toLowerCase()).not.toContain('is pdf/ua compliant')

        const suppressed = renderToStaticMarkup(
            createElement(AdminPdfAccessibilityView, {
                data: fixture({
                    suppressed: true,
                    totals: metrics({
                        compilations: 0,
                        tagged: { yes: 0, no: 0, unknown: 0 },
                        structure_tree: { present: 0, missing: 0, unknown: 0 },
                        pdfua_status: { pass: 0, fail: 0, not_validated: 0, unavailable: 0 },
                        validator: { verapdf: 0, none: 0 },
                        language: { present: 0, missing: 0, languages: [] },
                        failure_reasons: [],
                        tagging_status: { not_requested: 0, applied: 0, fallback: 0 },
                        tagging_fallback_reasons: [],
                        compiler_versions: [],
                    }),
                    groups: [],
                    by_template: [],
                    by_plan: [],
                    reconciliation: {
                        rows_scanned: null,
                        rows_truncated: false,
                        joined_finalizations: null,
                        missing_reports: null,
                        invalid_reports: null,
                        missing_or_invalid_reports: null,
                        invalid_records: null,
                        hidden_by_suppression: true,
                        source: 'compilations.pdf_accessibility durable compilation metadata (0115)',
                    },
                    suppression: {
                        minimum_compilations: 5,
                        rule: 'Hide template/plan groups with fewer than 5 compilations.',
                        filtered_suppressed: true,
                        complementary_suppressed: false,
                        folded_bucket_threshold: 5,
                        folded_bucket_label: 'Other (folded buckets under 5)',
                        hidden_groups: 1,
                        hidden_templates: 1,
                        hidden_plans: 1,
                        by_dimension: { template: 1, plan: 1, template_plan: 1 },
                    },
                }),
            }),
        )
        expect(suppressed).toContain('Metrics suppressed')
        expect(suppressed).toContain('Complementary suppression')
        expect(suppressed).toContain('No visible aggregate rows')
        expect(suppressed).toContain('Withheld')
    })
})
