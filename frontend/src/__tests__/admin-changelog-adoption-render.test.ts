// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
    getAdminChangelogAdoption: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminChangelogAdoption from '@/components/admin/AdminChangelogAdoption'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const payload = {
    days: 7,
    start_date: '2026-01-01',
    end_date: '2026-01-07',
    timezone: 'UTC',
    date_range: { start: '2026-01-01T00:00:00+00:00', end: '2026-01-08T00:00:00+00:00', days: 7, timezone: 'UTC' },
    filters: {
        days: 7,
        start_date: '2026-01-01',
        end_date: '2026-01-07',
        include_internal: false,
        timezone: 'UTC',
    },
    cohort: { include_test_accounts: false, excluded_test_accounts: 0, filter: 'internal excluded' },
    minimum_cohort_size: 5,
    minimum_users: 5,
    suppressed: true,
    suppressed_entries: 1,
    entries: [
        {
            entry_id: 'premium-frontend-system',
            title: 'New Premium Frontend System',
            release_date: 'March 06, 2026',
            feature_keys: ['compile'],
            feature_labels: ['LaTeX Compilation'],
            state: 'suppressed',
            suppressed: true,
            suppression_reason: 'minimum_cohort',
            views: null,
            unique_visitors: null,
            clicks: null,
            unique_clickers: null,
            click_through_rate: null,
            last_event_at: null,
            feature_adoption: {
                status: 'instrumented',
                adopted_visitors: null,
                adoption_rate: null,
                suppressed: true,
                reason: 'minimum_cohort',
            },
        },
        {
            entry_id: 'overleaf-style-studio-rebuild',
            title: 'Overleaf-Style Studio Rebuild',
            release_date: 'August 08, 2026',
            feature_keys: ['compile'],
            feature_labels: ['LaTeX Compilation'],
            state: 'visible',
            suppressed: false,
            suppression_reason: null,
            views: 5,
            unique_visitors: 5,
            clicks: null,
            unique_clickers: null,
            click_through_rate: null,
            last_event_at: '2026-01-03T12:00:00+00:00',
            feature_adoption: {
                status: 'instrumented',
                adopted_visitors: null,
                adoption_rate: null,
                suppressed: true,
                reason: 'minimum_cohort',
            },
        },
        {
            entry_id: 'ats-score-card-page-count',
            title: 'ATS Score Card & Page-Count Guidance',
            release_date: 'August 24, 2026',
            feature_keys: ['ats_score'],
            feature_labels: ['ATS Scoring'],
            state: 'no_activity',
            suppressed: false,
            suppression_reason: null,
            views: 0,
            unique_visitors: 0,
            clicks: 0,
            unique_clickers: 0,
            click_through_rate: 0,
            last_event_at: null,
            feature_adoption: {
                status: 'not_instrumented',
                adopted_visitors: null,
                adoption_rate: null,
                suppressed: false,
                reason: 'ATS scoring is emitted to PostHog only and has no first-party usage_analytics feature event.',
            },
        },
    ],
    totals: {
        entries: 3,
        reported_entries: 2,
        suppressed_entries: 1,
        no_activity_entries: 1,
        views: 5,
        clicks: 0,
    },
    reconciliation: {
        source: 'usage_analytics',
        actions: ['changelog_viewed', 'changelog_item_clicked'],
        candidate_entries: 3,
        reported_entries: 2,
        suppressed_entries: 1,
        reported_views: 5,
        reported_clicks: 0,
        unmatched_views: 0,
        unmatched_clicks: 0,
    },
    definitions: {},
    privacy: {
        aggregate_only: true,
        pii_returned: false,
        stored_event_fields: ['action', 'entry_id', 'visitor_dedup_identity', 'created_at'],
        stores_network_metadata: false,
        stores_browser_agent: false,
        stores_free_form_text: false,
    },
    generated_at: '2026-01-08T00:00:00+00:00',
}

let container: HTMLDivElement
let root: Root

beforeEach(() => {
    api.getAdminChangelogAdoption.mockResolvedValue(payload)
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
})

afterEach(async () => {
    await act(async () => {
        root.unmount()
    })
    container.remove()
    vi.clearAllMocks()
})

describe('AdminChangelogAdoption rendered behavior', () => {
    it('renders suppressed, withheld and not-instrumented states without reversible totals', async () => {
        await act(async () => {
            root.render(createElement(AdminChangelogAdoption))
        })

        const text = container.textContent ?? ''
        expect(text).toContain('Suppressed (small cohort)')
        expect(text).toContain('Suppressed (<5 adopters)')
        expect(text).toContain('Not instrumented')
        expect(text).toContain('PostHog only')
        expect(text).toContain('LaTeX Compilation')
        expect(text).toContain('small cohort or click-only activity')
        expect(text).toContain('Withheld metrics are excluded from reported totals.')
        expect(text).toContain('suppressed and withheld metrics are excluded from reported totals')
        expect(text).toContain('cannot be derived')
        expect(text).not.toContain('Reconciled.')
        expect(text).not.toContain('Reconciliation mismatch.')
        expect(text).not.toContain('source_views')
        expect(text).not.toContain('suppressed_views')
        expect(text).not.toContain('device_fingerprint')
    })

    it('renders signed-in adopter rates when adoption is visible', async () => {
        api.getAdminChangelogAdoption.mockResolvedValue({
            ...payload,
            entries: [
                {
                    ...payload.entries[1],
                    feature_adoption: {
                        status: 'instrumented',
                        adopted_visitors: 5,
                        adoption_rate: 100,
                        suppressed: false,
                        reason: null,
                    },
                },
            ],
        })

        await act(async () => {
            root.render(createElement(AdminChangelogAdoption))
        })

        expect(container.textContent).toContain('5 signed-in viewers · 100.0%')
    })
})
