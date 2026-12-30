import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const hoisted = vi.hoisted(() => ({
    record: vi.fn(),
    consent: 'granted' as 'granted' | 'denied' | null,
}))

vi.mock('@/lib/api-client', () => ({
    apiClient: {
        recordPostHogSurveyExperimentEvent: hoisted.record,
    },
}))

vi.mock('@/lib/analytics/posthog', () => ({
    readAnalyticsConsent: () => hoisted.consent,
}))

vi.mock('@/lib/analytics/consent', () => ({
    consentAnonymousId: () => '550e8400-e29b-41d4-a716-446655440000',
    normalizeConsentIdentifier: (value: unknown) =>
        typeof value === 'string' &&
        /^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$/.test(value.trim())
            ? value.trim()
            : null,
}))

import {
    PRODUCT_FEEDBACK_SURVEY,
    recordSurveyCompletion,
    recordSurveyDismissal,
    recordSurveyExposure,
    recordSurveyExperimentEvent,
    resolveSurveySurface,
} from '@/lib/analytics/surveys-experiments'

function setPath(pathname: string) {
    vi.stubGlobal('window', { location: { pathname } })
}

describe('survey UI transport callers', () => {
    beforeEach(() => {
        hoisted.record.mockReset()
        hoisted.record.mockResolvedValue({ accepted: 1, duplicate: 0, window: '2026-12-30' })
        hoisted.consent = 'granted'
        delete process.env.NEXT_PUBLIC_PLAYWRIGHT_TEST
        setPath('/dashboard')
    })

    afterEach(() => {
        vi.unstubAllGlobals()
    })

    it('records exposure, dismissal and completion through the authenticated API client', () => {
        expect(recordSurveyExposure(PRODUCT_FEEDBACK_SURVEY, '/dashboard')).toBe(true)
        expect(recordSurveyDismissal(PRODUCT_FEEDBACK_SURVEY, '/dashboard')).toBe(true)
        expect(recordSurveyCompletion(PRODUCT_FEEDBACK_SURVEY, '/dashboard', 9)).toBe(true)
        expect(hoisted.record).toHaveBeenNthCalledWith(1, {
            anonymous_id: '550e8400-e29b-41d4-a716-446655440000',
            item_type: 'survey',
            item_id: 'latexy-product-feedback',
            event: 'exposure',
            surface: 'dashboard',
        })
        expect(hoisted.record).toHaveBeenNthCalledWith(2, {
            anonymous_id: '550e8400-e29b-41d4-a716-446655440000',
            item_type: 'survey',
            item_id: 'latexy-product-feedback',
            event: 'dismissal',
            surface: 'dashboard',
        })
        expect(hoisted.record).toHaveBeenNthCalledWith(3, {
            anonymous_id: '550e8400-e29b-41d4-a716-446655440000',
            item_type: 'survey',
            item_id: 'latexy-product-feedback',
            event: 'completion',
            surface: 'dashboard',
            score: 9,
        })
    })

    it('drops out-of-range scores and respects consent and blocked surfaces', () => {
        expect(recordSurveyCompletion(PRODUCT_FEEDBACK_SURVEY, '/dashboard', 11)).toBe(true)
        const calls = hoisted.record.mock.calls
        const completionPayload = calls[calls.length - 1]?.[0]
        expect(completionPayload).not.toHaveProperty('score')

        setPath('/workspace/abc/edit')
        expect(resolveSurveySurface('/workspace/abc/edit')).toBeNull()
        expect(recordSurveyExposure(PRODUCT_FEEDBACK_SURVEY, '/workspace/abc/edit')).toBe(false)
        setPath('/share/secret')
        expect(recordSurveyDismissal(PRODUCT_FEEDBACK_SURVEY, '/share/secret')).toBe(false)
        setPath('/dashboard')
        hoisted.consent = 'denied'
        expect(
            recordSurveyExperimentEvent({
                itemType: 'survey',
                itemId: PRODUCT_FEEDBACK_SURVEY.itemId,
                event: 'exposure',
            })
        ).toBe(false)
        expect(hoisted.record).toHaveBeenCalledTimes(1)
    })

    it('maps product routes to allowlisted surfaces only', () => {
        expect(resolveSurveySurface('/dashboard')).toBe('dashboard')
        expect(resolveSurveySurface('/settings/privacy')).toBe('settings')
        expect(resolveSurveySurface('/templates')).toBe('templates')
        expect(resolveSurveySurface('/pricing')).toBe('pricing')
        expect(resolveSurveySurface('/portfolio/person')).toBeNull()
        expect(resolveSurveySurface('/u/person')).toBeNull()
        expect(resolveSurveySurface('/try')).toBeNull()
    })
})
