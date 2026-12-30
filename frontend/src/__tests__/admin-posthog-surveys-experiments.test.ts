import { readFileSync } from 'node:fs'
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

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
const repoRead = (path: string) =>
    readFileSync(new URL(`../../../${path}`, import.meta.url), 'utf8')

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

    it('is consent-gated and sends no cookies beyond credentials include and bounded fields', () => {
        const transport = read('../lib/analytics/surveys-experiments.ts')
        expect(transport).toContain("readAnalyticsConsent() !== 'granted'")
        expect(transport).toContain('isBlockedSurveySurface')
        expect(transport).toContain("credentials: 'include'")
        expect(transport).toContain('keepalive: true')
        expect(transport.toLowerCase()).not.toContain('localstorage')
        expect(transport).not.toContain('email:')
        expect(transport).not.toContain('user_agent:')
        expect(transport).not.toContain('ip_address:')
        expect(transport).not.toContain('document_text')
        expect(transport).not.toContain('free_text:')
        expect(transport).not.toContain('prompt:')
    })
})

describe('admin PostHog surveys and experiments surface', () => {
    const page = read('../app/admin/page.tsx')
    const component = read('../components/admin/AdminPostHogSurveysExperiments.tsx')
    const apiClient = read('../lib/api-client.ts')
    const backendRoutes = repoRead('backend/app/api/admin_posthog_controls_routes.py')
    const backendService = repoRead('backend/app/services/posthog_admin_service.py')
    const backendConfig = repoRead('backend/app/core/config.py')
    const eventsService = repoRead(
        'backend/app/services/survey_experiment_events_service.py'
    )
    const docs = repoRead('docs/POSTHOG.md')

    it('is wired into a dedicated admin tab with API client methods', () => {
        expect(page).toContain(
            "import AdminPostHogSurveysExperiments from '@/components/admin/AdminPostHogSurveysExperiments'"
        )
        expect(page).toContain("{ id: 'posthog-surveys', label: 'PostHog Surveys & Experiments' }")
        expect(page).toContain("tab === 'posthog-surveys' && <AdminPostHogSurveysExperiments />")
        for (const method of [
            'getAdminPostHogStatus',
            'getAdminPostHogSamples',
            'getAdminPostHogSurveys',
            'getAdminPostHogSurveyResponses',
            'pauseAdminPostHogSurvey',
            'stopAdminPostHogSurvey',
            'getAdminPostHogExperiments',
            'pauseAdminPostHogExperiment',
            'stopAdminPostHogExperiment',
        ]) {
            expect(apiClient).toContain(method)
        }
        expect(apiClient).toContain('/admin/posthog/status')
        expect(apiClient).toContain('/admin/posthog/samples')
        expect(apiClient).toContain('/admin/posthog/surveys')
        expect(apiClient).toContain('/admin/posthog/experiments')
        expect(read('../lib/analytics/surveys-experiments.ts')).toContain(
            "'/analytics/posthog/events'"
        )
    })

    it('renders the admin panel and explains configured-state, targeting and guardrails', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogSurveysExperiments)
        )
        expect(html).toContain('PostHog surveys and experiments')
        expect(html).toContain('Not configured')
        expect(component).toContain('Targeting plan')
        expect(component).toContain('Targeting feature')
        expect(component).toContain('Targeting by plan/feature')
        expect(component).toContain('503 not_configured')
        expect(component).toContain('POSTHOG_PERSONAL_API_KEY')
        expect(component).toContain('five-user rule')
        expect(component).toContain('Guardrails')
        expect(component).toContain('minimum sample')
        expect(component).toContain('Pause survey')
        expect(component).toContain('Stop survey')
        expect(component).toContain('Pause experiment')
        expect(component).toContain('Stop experiment')
        expect(component).toContain('First-party exposure and completion samples')
        expect(component).toContain('free-text')
        expect(component).toContain('Tenant isolation')
        expect(component).toContain('No document surfaces')
        expect(component).not.toContain('dangerouslySetInnerHTML')
        expect(component).not.toMatch(/phx_[A-Za-z0-9]/)
    })

    it('keeps the backend proxy admin-gated, fail-closed, allowlisted and audited', () => {
        expect(backendRoutes).toContain('require_admin_actor')
        expect(backendRoutes).toContain('_record_admin_audit_mutation')
        expect(backendRoutes).toContain('admin.posthog.survey.responses.read')
        expect(backendRoutes).toContain('admin.posthog.survey.pause')
        expect(backendRoutes).toContain('admin.posthog.experiment.stop')
        expect(backendService).toContain('PostHogNotConfigured')
        expect(backendService).toContain('status_code = 503')
        expect(backendService).toContain('POSTHOG_PERSONAL_API_KEY')
        expect(backendConfig).toContain('repr=False')
        expect(backendService).toContain('ALLOWED_API_HOSTS')
        expect(backendService).toContain('MIN_SAMPLE = 5')
        expect(backendService).toContain('free_text_withheld')
        expect(backendService).not.toContain('query": "')
        expect(backendService).not.toContain('/hogql')
        expect(eventsService).toContain('SurveyExperimentConsentRequired')
        expect(eventsService).toContain('MIN_SAMPLE = 5')
        expect(eventsService).toContain('_suppressed_count')
        expect(eventsService).toContain('posthog_survey_exposed')
        expect(eventsService).toContain('posthog_experiment_completed')
        expect(docs).toContain('Admin PostHog surveys and experiments')
        expect(docs).toContain('POSTHOG_PERSONAL_API_KEY')
        expect(docs).toContain('503')
    })
})
