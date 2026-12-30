// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

let pathname = '/dashboard'
const mocks = vi.hoisted(() => ({
  getEligibleSurveys: vi.fn(),
  submitSurveyResponse: vi.fn(),
  dismissSurvey: vi.fn(),
}))

vi.mock('next/navigation', () => ({
  usePathname: () => pathname,
}))
vi.mock('@/lib/auth-client', () => ({
  useSession: () => ({ data: { user: { id: 'user-1' } } }),
}))
vi.mock('@/lib/api-client', () => ({
  apiClient: mocks,
}))
vi.mock('@/lib/analytics/posthog', () => ({
  ANALYTICS_CONSENT_EVENT: 'latexy:analytics-consent',
  ANALYTICS_CONSENT_KEY: 'latexy-analytics-consent',
  readAnalyticsConsent: () => 'granted',
}))
vi.mock('@/lib/analytics/consent', () => ({
  consentAnonymousId: () => 'anon-1',
  consentSessionId: () => 'sess-1',
}))

import SurveyPrompt from '@/components/SurveyPrompt'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const survey = {
  id: '550e8400-e29b-41d4-a716-446655440000',
  key: 'q4_nps',
  name: 'Quarterly feedback',
  prompt: 'How likely are you to recommend Latexy?',
  kind: 'nps' as const,
  trigger_event: 'page_view',
  surface: 'dashboard',
  cooldown_days: 30,
  display_cap: 3,
  version: 1,
  score_min: 0,
  score_max: 10,
}

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  pathname = '/dashboard'
  window.sessionStorage.clear()
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  mocks.getEligibleSurveys.mockResolvedValue({
    surveys: [survey],
    total: 1,
    minimum_sample: 5,
    generated_at: '2026-12-30T00:00:00+00:00',
  })
  mocks.submitSurveyResponse.mockResolvedValue({
    accepted: true,
    survey_id: survey.id,
    survey_key: survey.key,
    kind: 'nps',
    score: 10,
    created_at: '2026-12-30T00:00:00+00:00',
  })
  mocks.dismissSurvey.mockResolvedValue({
    dismissed: true,
    survey_id: survey.id,
    dismissed_at: '2026-12-30T00:00:00+00:00',
    snoozed_until: '2027-01-29T00:00:00+00:00',
  })
})

afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.clearAllMocks()
})

async function renderAt(path: string) {
  pathname = path
  await act(async () => {
    root.render(createElement(SurveyPrompt))
    await Promise.resolve()
    await Promise.resolve()
  })
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

describe('SurveyPrompt rendered behavior', () => {
  it('does not fetch or render on non-app pages like marketing or login', async () => {
    await renderAt('/pricing')
    expect(mocks.getEligibleSurveys).not.toHaveBeenCalled()
    expect(container.textContent).toBe('')
  })

  it('fetches with the current surface and trigger events and submits actual context', async () => {
    await renderAt('/dashboard')
    const calls = mocks.getEligibleSurveys.mock.calls.map(([params]) => params)
    expect(calls).toEqual(
      expect.arrayContaining([
        { surface: 'dashboard', trigger_event: 'dashboard_view' },
        { surface: 'dashboard', trigger_event: 'page_view' },
      ])
    )
    expect(container.textContent).toContain('Quarterly feedback')
    const scoreButton = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === '10'
    ) as HTMLButtonElement
    await act(async () => scoreButton.click())
    const submit = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent?.trim() === 'Submit'
    ) as HTMLButtonElement
    await act(async () => {
      submit.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(mocks.submitSurveyResponse).toHaveBeenCalledWith(
      survey.id,
      expect.objectContaining({
        survey_key: 'q4_nps',
        score: 10,
        surface: 'dashboard',
        trigger_event: 'page_view',
        consent_anonymous_id: 'anon-1',
        consent_session_id: 'sess-1',
      })
    )
  })

  it('dismisses the open prompt through the API and clears it', async () => {
    await renderAt('/settings')
    const dismiss = Array.from(container.querySelectorAll('button')).find(
      (button) => button.textContent?.includes('Not now')
    ) as HTMLButtonElement
    expect(dismiss).toBeDefined()
    await act(async () => {
      dismiss.click()
      await Promise.resolve()
      await Promise.resolve()
    })
    expect(mocks.dismissSurvey).toHaveBeenCalledWith(survey.id, {})
    expect(container.textContent).toBe('')
  })
})
