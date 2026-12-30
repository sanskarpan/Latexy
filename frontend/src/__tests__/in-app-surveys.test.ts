import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import {
  SURVEY_BLOCKED_PREFIXES,
  buildSurveyDismissPayload,
  buildSurveyResponsePayload,
  canShowSurveys,
  isValidSurveyScore,
  isSurveyBlockedSurface,
  pickPromptSurvey,
  surveyDisplayStorageKey,
  surveyDismissPath,
  surveyResponsePath,
  surveyScoreRange,
  surveyScoreScale,
  surveySurfaceForPathname,
  surveyTriggersForSurface,
  withinSurveyDisplayCap,
} from '@/lib/analytics/surveys'
import type { EligibleSurvey } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const survey: EligibleSurvey = {
  id: '550e8400-e29b-41d4-a716-446655440000',
  key: 'q4_nps',
  name: 'Quarterly feedback',
  prompt: 'How likely are you to recommend Latexy?',
  kind: 'nps',
  trigger_event: 'page_view',
  surface: 'dashboard',
  cooldown_days: 30,
  display_cap: 1,
  version: 1,
  score_min: 0,
  score_max: 10,
}

describe('survey surface and consent gates', () => {
  it('hides on document, editor and public surfaces', () => {
    for (const path of [
      '/workspace',
      '/workspace/abc/edit',
      '/workspaces',
      '/workspaces/abc',
      '/try',
      '/try/studio',
      '/r/token',
      '/u/username',
      '/share/abc',
      '/portfolio/username',
      '/editor/document',
      '/dashboard/editor',
    ]) {
      expect(isSurveyBlockedSurface(path), path).toBe(true)
    }
    for (const path of ['/dashboard', '/tracker', '/settings', '/templates', '/admin']) {
      expect(isSurveyBlockedSurface(path), path).toBe(false)
    }
    expect(SURVEY_BLOCKED_PREFIXES).toContain('/workspace')
    expect(SURVEY_BLOCKED_PREFIXES).toContain('/try')
    expect(SURVEY_BLOCKED_PREFIXES).toContain('/r')
    expect(SURVEY_BLOCKED_PREFIXES).toContain('/u')
    expect(SURVEY_BLOCKED_PREFIXES).toContain('/share')
    expect(SURVEY_BLOCKED_PREFIXES).toContain('/portfolio')
  })

  it('requires a granted analytics consent and an authenticated user', () => {
    expect(canShowSurveys('granted', '/dashboard', true)).toBe(true)
    expect(canShowSurveys('denied', '/dashboard', true)).toBe(false)
    expect(canShowSurveys(null, '/dashboard', true)).toBe(false)
    expect(canShowSurveys('granted', '/dashboard', false)).toBe(false)
    expect(canShowSurveys('granted', '/workspace/abc/edit', true)).toBe(false)
    for (const path of ['/', '/pricing', '/login', '/signup', '/updates', '/unknown']) {
      expect(canShowSurveys('granted', path, true), path).toBe(false)
      expect(surveySurfaceForPathname(path), path).toBeNull()
    }
    expect(surveySurfaceForPathname('/dashboard')).toBe('dashboard')
    expect(surveySurfaceForPathname('/settings/account')).toBe('settings')
    expect(surveySurfaceForPathname('/billing')).toBe('billing')
    expect(surveyTriggersForSurface('dashboard')).toEqual(['dashboard_view', 'page_view'])
    expect(surveyTriggersForSurface('billing')).toEqual(['page_view'])
  })

  it('gates eligible fetches and hides immediately on withdrawal', () => {
    const prompt = read('../components/SurveyPrompt.tsx')
    const layout = read('../app/layout.tsx')

    expect(layout).toContain("import SurveyPrompt from '@/components/SurveyPrompt'")
    expect(layout).toContain('<SurveyPrompt />')

    expect(prompt).toContain("readAnalyticsConsent() !== 'granted'")
    expect(prompt).toContain('ANALYTICS_CONSENT_EVENT')
    expect(prompt).toContain('ANALYTICS_CONSENT_KEY')
    expect(prompt).toContain('canShowSurveys(consent, pathname, Boolean(userId))')
    expect(prompt).toContain('isSurveyBlockedSurface(pathname)')
    expect(prompt).toContain('setSurvey(null)')
    expect(prompt.indexOf("readAnalyticsConsent() !== 'granted'")).toBeLessThan(
      prompt.indexOf('apiClient.getEligibleSurveys('),
    )
    expect(prompt).not.toContain('captureAnalyticsEvent')
    expect(prompt).not.toContain('capturePageview')
    expect(prompt).not.toContain('identifyAnalyticsUser')
    expect(prompt).not.toContain('<textarea')
    expect(prompt).not.toContain('name="comment"')
    expect(prompt).toContain('role="region"')
    expect(prompt).toContain('aria-labelledby')
    expect(prompt).toContain('aria-pressed')
    expect(prompt).toContain('tabIndex={-1}')
    expect(prompt).toContain('focus-visible:ring-2')
    expect(prompt).toContain('display_cap')
    expect(prompt).toContain('data-ph-no-capture')
    expect(prompt).toContain('surveySurfaceForPathname')
    expect(prompt).toContain('surveyTriggersForSurface')
    expect(prompt).toContain('latexy:survey-trigger')
    expect(prompt).toContain('trigger_event: trigger')
  })
})

describe('survey response and dismissal payloads', () => {
  it('builds only allowlisted score payload fields and rejects invalid scores', () => {
    const payload = buildSurveyResponsePayload({
      surveyKey: 'q4_nps',
      score: 9,
      kind: 'nps',
      triggerEvent: 'page_view',
      surface: 'dashboard',
      anonymousId: 'anon-123',
      sessionId: 'sess-456',
      // Extra fields are ignored by the builder.
      ...({ comment: 'free text', email: 'person@example.com' } as object),
    })
    expect(payload).toEqual({
      survey_key: 'q4_nps',
      score: 9,
      trigger_event: 'page_view',
      surface: 'dashboard',
      consent_anonymous_id: 'anon-123',
      consent_session_id: 'sess-456',
    })
    expect(Object.keys(payload ?? {}).sort()).toEqual([
      'consent_anonymous_id',
      'consent_session_id',
      'score',
      'surface',
      'survey_key',
      'trigger_event',
    ])
    expect(JSON.stringify(payload).toLowerCase()).not.toContain('comment')
    expect(JSON.stringify(payload).toLowerCase()).not.toContain('email')

    expect(buildSurveyResponsePayload({ score: 11, kind: 'nps' })).toBeNull()
    expect(buildSurveyResponsePayload({ score: -1, kind: 'nps' })).toBeNull()
    expect(buildSurveyResponsePayload({ score: 0, kind: 'csat' })).toBeNull()
    expect(buildSurveyResponsePayload({ score: 6, kind: 'csat' })).toBeNull()
    expect(buildSurveyResponsePayload({ score: 5, kind: 'csat' })).toEqual({ score: 5 })
    expect(isValidSurveyScore('nps', 10)).toBe(true)
    expect(isValidSurveyScore('nps', 1.5)).toBe(false)
    expect(isValidSurveyScore('csat', 1)).toBe(true)
  })

  it('uses fixed score scales for NPS and CSAT', () => {
    expect(surveyScoreRange('nps')).toEqual({ min: 0, max: 10 })
    expect(surveyScoreRange('csat')).toEqual({ min: 1, max: 5 })
    expect(surveyScoreScale('nps')).toEqual([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
    expect(surveyScoreScale('csat')).toEqual([1, 2, 3, 4, 5])
  })

  it('handles dismiss payloads, paths, display cap and prompt selection', () => {
    expect(buildSurveyDismissPayload(7)).toEqual({ snooze_days: 7 })
    expect(buildSurveyDismissPayload(0)).toEqual({})
    expect(buildSurveyDismissPayload(366)).toEqual({})
    expect(buildSurveyDismissPayload(null)).toEqual({})
    expect(surveyResponsePath('abc')).toBe('/surveys/abc/responses')
    expect(surveyDismissPath('abc')).toBe('/surveys/abc/dismiss')
    expect(surveyDisplayStorageKey('abc')).toBe('latexy-survey-display:abc')
    expect(withinSurveyDisplayCap(0, 1)).toBe(true)
    expect(withinSurveyDisplayCap(1, 1)).toBe(false)
    expect(withinSurveyDisplayCap(2, 3)).toBe(true)
    expect(pickPromptSurvey([survey])?.id).toBe(survey.id)
    expect(pickPromptSurvey([])).toBeNull()
    expect(pickPromptSurvey(null)).toBeNull()
  })

  it('wires dismiss and submit controls through the API client', () => {
    const prompt = read('../components/SurveyPrompt.tsx')
    const apiClient = read('../lib/api-client.ts')
    expect(prompt).toContain('apiClient.dismissSurvey(')
    expect(prompt).toContain('apiClient.submitSurveyResponse(')
    expect(prompt).toContain('consentAnonymousId()')
    expect(prompt).toContain('consentSessionId()')
    expect(prompt).toContain('buildSurveyResponsePayload')
    expect(prompt).toContain('buildSurveyDismissPayload')
    expect(prompt).toContain('handleDismiss')
    expect(prompt).toContain('handleSubmit')
    expect(prompt).toContain('aria-label={`Dismiss survey: ${survey.name}`}')
    expect(apiClient).toContain('/surveys/eligible')
    expect(apiClient).toContain('/surveys/${encodeURIComponent(surveyId)}/responses')
    expect(apiClient).toContain('/surveys/${encodeURIComponent(surveyId)}/dismiss')
  })
})

describe('admin surveys surface', () => {
  const page = read('../app/admin/page.tsx')
  const component = read('../components/admin/AdminSurveys.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('is wired into its own admin tab', () => {
    expect(page).toContain("import AdminSurveys from '@/components/admin/AdminSurveys'")
    expect(page).toContain("{ id: 'surveys', label: 'Surveys' }")
    expect(page).toContain("{tab === 'surveys' && <AdminSurveys />}")
    expect(component).toContain('getAdminSurveyAnalytics')
    expect(component).toContain('getAdminSurveys')
    expect(apiClient).toContain("'/admin/surveys'")
    expect(apiClient).toContain('/admin/analytics/surveys${suffix}')
  })

  it('shows suppressed state, trends, breakdowns and privacy notes', () => {
    const lower = component.toLowerCase()
    expect(component).toContain('analytics.suppressed_cells')
    expect(component).toContain('nps.suppressed')
    expect(component).toContain('csat.suppressed')
    expect(component).toContain('row.suppressed_cells')
    expect(component).toContain('minimum_sample')
    expect(component).toContain('Hidden (<5)')
    expect(component).toContain('analytics.trends.nps')
    expect(component).toContain('analytics.by_plan')
    expect(component).toContain('analytics.by_feature')
    expect(component).toContain('top2_box_pct')
    expect(component).toContain('nps_score')
    expect(lower).toContain('sample below five')
    expect(lower).toContain('complementary bucket')
    expect(lower).toContain('no account id')
    expect(lower).toContain('free-text comment')
    expect(component).not.toContain('row.respondent_key')
    expect(component).not.toContain('row.email')
    expect(component).not.toContain('row.ip_address')
  })

  it('provides create, update and archive controls with reason and version', () => {
    expect(component).toContain('Create survey definition')
    expect(component).toContain('createAdminSurvey')
    expect(component).toContain('updateAdminSurvey')
    expect(component).toContain('archiveAdminSurvey')
    expect(component).toContain('expected_version: row.version')
    expect(component).toContain('Save changes')
    expect(component).toContain('Archive')
    expect(component).toContain('Reason for survey changes (required)')
    expect(apiClient).toContain('/admin/surveys/${encodeURIComponent(surveyId)}/archive')
    expect(apiClient).toContain('AdminSurveyAnalyticsResponse')
    expect(apiClient).toContain('AdminSurveyDefinition')
  })
})
