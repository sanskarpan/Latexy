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
import { sanitizeAnalyticsEvent } from '@/lib/analytics/posthog'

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

    it('is consent-gated and sends through the authenticated API client boundary', () => {
        const transport = read('../lib/analytics/surveys-experiments.ts')
        const apiClient = read('../lib/api-client.ts')
        expect(transport).toContain("readAnalyticsConsent() !== 'granted'")
        expect(transport).toContain('isBlockedSurveySurface')
        expect(transport).toContain('apiClient')
        expect(transport).toContain('recordPostHogSurveyExperimentEvent')
        expect(transport).not.toContain('fetch(')
        expect(transport.toLowerCase()).not.toContain('localstorage')
        expect(transport).not.toContain('email:')
        expect(transport).not.toContain('user_agent:')
        expect(transport).not.toContain('ip_address:')
        expect(transport).not.toContain('document_text')
        expect(transport).not.toContain('free_text:')
        expect(transport).not.toContain('prompt:')
        // Shared API client attaches the Better Auth Bearer token and auth gate.
        expect(apiClient).toContain("h['Authorization'] = `Bearer ${this.authToken}`")
        expect(apiClient).toContain("return this.request('/analytics/posthog/events'")
    })

    it('sets PostHog guardrails for native surveys and strips response events', () => {
        const source = read('../lib/analytics/posthog.ts')
        expect(source).toContain('disable_surveys: true')
        expect(source).toContain("startsWith('$survey_')")
        expect(source).toContain("lowerKey.startsWith('$survey_response')")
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

    it('wires the survey prompt UI into the app layout with exposure/dismiss/completion callers', () => {
        const layout = read('../app/layout.tsx')
        const surveyPrompt = read('../components/analytics/SurveyPrompt.tsx')
        expect(layout).toContain("import PostHogSurveyPrompt from '@/components/analytics/SurveyPrompt'")
        expect(layout).toContain('<PostHogSurveyPrompt />')
        expect(surveyPrompt).toContain('recordSurveyExperimentEvent')
        expect(surveyPrompt).toContain("event: 'exposure'")
        expect(surveyPrompt).toContain("event: 'dismissal'")
        expect(surveyPrompt).toContain("event: 'completion'")
        expect(surveyPrompt).toContain('Submit feedback')
        expect(surveyPrompt).toContain('Dismiss survey')
        expect(surveyPrompt).toContain('resolveSurveySurface')
        const transport = read('../lib/analytics/surveys-experiments.ts')
        expect(transport).toContain('PRODUCT_FEEDBACK_SURVEY')
        expect(transport).toContain('recordSurveyExposure')
        expect(transport).toContain('recordSurveyDismissal')
        expect(transport).toContain('recordSurveyCompletion')
    })

    it('requires a per-item confirmation dialog and never hardcodes confirm true in the API client', () => {
        expect(component).toContain('role="dialog"')
        expect(component).toContain('aria-modal="true"')
        expect(component).toContain('pendingAction.itemName')
        expect(component).toContain('pendingAction.action')
        expect(component).toContain('Confirm {pendingAction.action} {pendingAction.itemType}')
        expect(component).toContain('requestMutation')
        expect(component).toContain('confirmMutation')
        expect(component).not.toContain('onClick={() => void mutate(')
        for (const method of [
            'pauseAdminPostHogSurvey',
            'stopAdminPostHogSurvey',
            'pauseAdminPostHogExperiment',
            'stopAdminPostHogExperiment',
        ]) {
            const start = apiClient.indexOf(`async ${method}(`)
            expect(start).toBeGreaterThan(-1)
            const next = apiClient.indexOf('\n  async ', start + 1)
            const body = apiClient.slice(start, next === -1 ? undefined : next)
            expect(body).toContain('confirm: boolean')
            expect(body).toContain("confirm !== true")
            expect(body).not.toContain('confirm: true')
            expect(body).toContain('JSON.stringify({ reason, confirm })')
        }
    })

    it('adds server-side pagination controls and renders suppressed/truncated states', () => {
        expect(component).toContain('offset: listOffset')
        expect(component).toContain('Previous page')
        expect(component).toContain('Next page')
        expect(component).toContain('next_offset')
        expect(component).toContain('window_capped')
        expect(component).toContain('page_suppressed')
        expect(component).toContain('Score buckets suppressed')
    })

    it('documents lifecycle endpoint and suppression semantics', () => {
        expect(docs).toContain('/experiments/{id}/pause/')
        expect(docs).toContain('complementary suppression')
        expect(docs).toContain('disable_surveys')
        expect(backendService).toContain('/pause/')
        expect(backendService).not.toContain('json_body={"end_date"')
    })
})
