import { expect, test, type Page } from '@playwright/test'

const SESSION = {
  session: { token: 'mock-outcome-token' },
  user: { id: 'tracker-outcome-user', email: 'candidate@example.test', name: 'Candidate' },
}

const APP_ID = '11111111-1111-4111-8111-111111111111'
const SHARE_TOKEN = 'signal-token-1234567890abcdef'

function application() {
  return {
    id: APP_ID,
    user_id: 'tracker-outcome-user',
    company_name: 'Acme Secret Co',
    role_title: 'Platform Engineer',
    status: 'rejected',
    resume_id: null,
    ats_score_at_submission: null,
    job_description_text: null,
    job_url: null,
    company_logo_url: null,
    notes: 'Private tracker note',
    applied_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-05T00:00:00Z',
    created_at: '2026-12-01T00:00:00Z',
    outcome_summary: {
      employer_viewed_at: '2026-12-02T00:00:00Z',
      employer_downloaded_at: null,
      first_employer_response_at: '2026-12-04T00:00:00Z',
      days_to_first_employer_response: 3,
      latest_employer_event: { event: 'rejected', occurred_at: '2026-12-04T00:00:00Z', reason_code: 'timing' },
      candidate_no_response_reported: true,
      priority: true,
      visible_to_employer: true,
    },
  }
}

function outcomeView() {
  return {
    application_id: APP_ID,
    summary: application().outcome_summary,
    events: [
      {
        id: '22222222-2222-4222-8222-222222222222',
        application_id: APP_ID,
        source: 'employer',
        event: 'rejected',
        reason_code: 'timing',
        note: null,
        occurred_at: '2026-12-04T00:00:00Z',
        received_at: '2026-12-04T00:00:01Z',
      },
      {
        id: '33333333-3333-4333-8333-333333333333',
        application_id: APP_ID,
        source: 'candidate',
        event: 'no_response',
        reason_code: null,
        note: 'Private note for me',
        occurred_at: '2026-12-03T00:00:00Z',
        received_at: '2026-12-03T00:00:01Z',
      },
    ],
    candidate_signal: {
      application_id: APP_ID,
      priority: true,
      visible_to_employer: true,
      share_url: `http://localhost/application-signal/${SHARE_TOKEN}`,
      share_token_created_at: '2026-12-05T00:00:00Z',
    },
  }
}

async function mockSession(page: Page) {
  await page.addInitScript(() => localStorage.setItem('latexy_onboarding_completed', 'true'))
  await page.route('**/api/auth/get-session', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(SESSION) }),
  )
}

async function mockTracker(page: Page, capabilities: { status: number; body: object }) {
  const app = application()
  await page.route((url) => url.pathname === '/tracker/applications', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ by_status: { rejected: [app], applied: [], phone_screen: [], technical: [], onsite: [], offer: [], withdrawn: [] } }),
    }),
  )
  await page.route((url) => url.pathname === '/tracker/stale-applications', (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: '[]' }),
  )
  await page.route((url) => url.pathname === '/tracker/outcomes/capabilities', (route) =>
    route.fulfill({
      status: capabilities.status,
      contentType: 'application/json',
      body: JSON.stringify(capabilities.body),
    }),
  )
  await page.route((url) => url.pathname === `/tracker/applications/${APP_ID}/outcomes`, (route) => {
    if (route.request().method() === 'GET') {
      return route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(outcomeView()) })
    }
    return route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify({ event: outcomeView().events[0], application: app }) })
  })
  await page.route((url) => url.pathname === `/tracker/applications/${APP_ID}/candidate-signal`, (route) =>
    route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(outcomeView().candidate_signal) }),
  )
  await page.route('**/ws/**', (route) => route.abort())
}

test('capabilities outage never breaks the tracker or renders outcome entry points', async ({ page }) => {
  await mockSession(page)
  await mockTracker(page, { status: 503, body: { detail: 'Synthetic capability outage' } })
  await page.goto('/tracker', { waitUntil: 'domcontentloaded' })
  await expect(page.getByText('Acme Secret Co', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Actions for Acme Secret Co' }).click()
  await expect(page.getByRole('menuitem', { name: 'Outcomes & signal' })).toHaveCount(0)
  await expect(page.getByText('Tracker data could not be loaded')).toHaveCount(0)
})

test('card menu opens separated outcomes panel and public page leaks only priority/disclosure', async ({ page }) => {
  await mockSession(page)
  await mockTracker(page, {
    status: 200,
    body: { candidate_outcomes: true, candidate_signal: true, employer_outcomes: true },
  })
  await page.route((url) => url.pathname === `/application-signal/${SHARE_TOKEN}`, (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        priority: true,
        label: 'Priority candidate',
        disclosure: 'Self-reported by the candidate. Latexy has not verified this signal and it does not represent an employer endorsement or interest.',
      }),
    }),
  )
  await page.goto('/tracker', { waitUntil: 'domcontentloaded' })
  await expect(page.getByText('Employer responded · 3d')).toBeVisible()
  await page.getByRole('button', { name: 'Actions for Acme Secret Co' }).click()
  await page.getByRole('menuitem', { name: 'Outcomes & signal' }).click()
  await expect(page.getByRole('heading', { name: 'Outcomes & signals' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Employer-reported' })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'You-reported (self-reported)' })).toBeVisible()
  await expect(page.getByText('Priority signal (self-reported)')).toBeVisible()
  await expect(page.getByText('Self-reported by the candidate. Latexy has not verified this')).toBeVisible()
  await expect(page.getByRole('button', { name: /Save self-reported outcome/ })).toBeEnabled()
  await page.getByLabel('Public priority signal link').waitFor()
  await expect(page.getByLabel('Public priority signal link')).toHaveValue(new RegExp(SHARE_TOKEN))

  await page.goto(`/application-signal/${SHARE_TOKEN}`, { waitUntil: 'domcontentloaded' })
  await expect(page.getByRole('heading', { name: 'Priority candidate' })).toBeVisible()
  await expect(page.getByText('Self-reported by the candidate. Latexy has not verified this signal')).toBeVisible()
  const body = await page.locator('body').innerText()
  for (const forbidden of ['Acme Secret Co', 'Platform Engineer', 'Private tracker note', 'Private note for me', 'candidate@example.test', SHARE_TOKEN]) {
    expect(body).not.toContain(forbidden)
  }
  const html = await page.content()
  expect(html).toContain('noindex')
})
