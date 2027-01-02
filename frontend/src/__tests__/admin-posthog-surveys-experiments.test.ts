import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminPostHogSurveysExperiments from '@/components/admin/AdminPostHogSurveysExperiments'
import {
    POSTHOG_SURVEY_EXPERIMENT_EVENT_PATH,
    SURVEY_EXPERIMENT_EVENT_TYPES,
    SURVEY_EXPERIMENT_PLAN_FAMILIES,
    buildSurveyExperimentEventPayload,
    isBlockedSurveySurface,
} from '@/lib/analytics/surveys-experiments'
import { sanitizeAnalyticsEvent } from '@/lib/analytics/posthog'

describe('survey/experiment event payload boundary', () => {
    it('publishes the consent endpoint and exact allowlists', () => {
        expect(POSTHOG_SURVEY_EXPERIMENT_EVENT_PATH).toBe('/analytics/posthog/events')
        expect([...SURVEY_EXPERIMENT_EVENT_TYPES]).toEqual([
            'exposure',
            'completion',
            'dismissal',
        ])
        expect([...SURVEY_EXPERIMENT_PLAN_FAMILIES]).toEqual([
            'free',
            'basic',
            'pro',
            'byok',
            'team',
        ])
    })

    it('builds only allowlisted fields and drops unknown or PII-shaped input', () => {
        const payload = buildSurveyExperimentEventPayload({
            itemType: 'survey',
            itemId: '0199-survey',
            event: 'completion',
            anonymousId: '550e8400-e29b-41d4-a716-446655440000',
            featureKey: 'compile',
            surface: 'dashboard',
            score: 9,
            ...({
                email: 'person@example.com',
                free_text: 'private comment',
                document: 'latex',
                replay_token: 'secret',
            } as Record<string, unknown>),
        } as Parameters<typeof buildSurveyExperimentEventPayload>[0])

        expect(payload).toEqual({
            anonymous_id: '550e8400-e29b-41d4-a716-446655440000',
            item_type: 'survey',
            item_id: '0199-survey',
            event: 'completion',
            feature_key: 'compile',
            surface: 'dashboard',
            score: 9,
        })
        const serialized = JSON.stringify(payload)
        expect(serialized).not.toContain('person@example.com')
        expect(serialized).not.toContain('private comment')
        expect(serialized).not.toContain('replay')
        expect(serialized).not.toContain('document')
    })

    it('rejects invalid ids, email-like anonymous ids, experiments dismissal and bad scores', () => {
        const base = {
            itemType: 'survey' as const,
            itemId: 'survey-1',
            event: 'exposure' as const,
            anonymousId: 'anon-1',
        }
        expect(buildSurveyExperimentEventPayload({ ...base, itemId: '../secret' })).toBeNull()
        expect(
            buildSurveyExperimentEventPayload({ ...base, anonymousId: 'person@example.com' })
        ).toBeNull()
        expect(
            buildSurveyExperimentEventPayload({
                ...base,
                itemType: 'experiment',
                event: 'dismissal',
            })
        ).toBeNull()
        expect(
            buildSurveyExperimentEventPayload({ ...base, event: 'completion', score: 11 })
        )?.not.toHaveProperty('score')
        expect(
            buildSurveyExperimentEventPayload({
                ...base,
                event: 'completion',
                score: 5.5,
            })
        )?.not.toHaveProperty('score')
        expect(
            buildSurveyExperimentEventPayload({ ...base, featureKey: 'free text!' })
        ).not.toHaveProperty('feature_key')
    })

    it('blocks document, share, portfolio and guest-editor surfaces', () => {
        expect(isBlockedSurveySurface('/workspace/abc')).toBe(true)
        expect(isBlockedSurveySurface('/workspaces/123')).toBe(true)
        expect(isBlockedSurveySurface('/try')).toBe(true)
        expect(isBlockedSurveySurface('/r/token')).toBe(true)
        expect(isBlockedSurveySurface('/u/person')).toBe(true)
        expect(isBlockedSurveySurface('/share/token')).toBe(true)
        expect(isBlockedSurveySurface('/portfolio/person')).toBe(true)
        expect(isBlockedSurveySurface('https://evil.example/workspace')).toBe(true)
        expect(isBlockedSurveySurface('/dashboard')).toBe(false)
        expect(isBlockedSurveySurface('/billing')).toBe(false)
    })

    it('sets PostHog guardrails for native surveys and strips response events', () => {
        const responseOnDocument = sanitizeAnalyticsEvent({
            event: '$survey_response',
            properties: {
                $current_url: 'https://latexy.xyz/workspace/abc/edit',
                $survey_response_private: 'my private answer',
            },
        })
        expect(responseOnDocument).toBeNull()
        expect(
            sanitizeAnalyticsEvent({
                event: '$survey_response_q1',
                properties: { $pathname: '/try' },
            })
        ).toBeNull()
        const stripped = sanitizeAnalyticsEvent({
            event: '$pageview',
            properties: {
                $current_url: 'https://latexy.xyz/dashboard',
                $survey_response_q1: 'private answer',
                $survey_response: 'private answer',
            },
        })
        expect(stripped).not.toBeNull()
        expect(stripped?.properties?.$survey_response_q1).toBeUndefined()
        expect(stripped?.properties?.$survey_response).toBeUndefined()
    })
})

describe('admin PostHog surveys and experiments surface', () => {
    it('renders the admin panel and explains configured-state, targeting and guardrails', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogSurveysExperiments)
        )
        expect(html).toContain('PostHog surveys and experiments')
        expect(html).toContain('Not configured')
    })
})
