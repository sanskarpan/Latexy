import http from 'node:http'
import { expect, test, type Page, type Route } from '@playwright/test'

// /u/[username] is a server-rendered portfolio, so the portfolio GET is served
// by a loopback mock backend (the same address playwright-server.mjs gives the
// Next server). Browser-side requests are intercepted with page.route below.
const PORT = Number.parseInt(process.env.PLAYWRIGHT_PORT ?? '5181', 10)
const appOrigin = `http://localhost:${PORT}`
const backendBaseUrl = new URL(
    process.env.PLAYWRIGHT_API_URL ??
        process.env.PLAYWRIGHT_BACKEND_URL ??
        `http://127.0.0.1:${PORT + 2000}`
)
const backendOrigin = backendBaseUrl.origin
const backendPathPrefix = backendBaseUrl.pathname.replace(/\/+$/, '')

type PublicResumeFixture = {
    id: string
    title: string
    created_at: string
    updated_at: string
    accessible_text: string
}

type PortfolioFixture = {
    username: string
    name?: string
    tagline?: string
    theme: string
    resumes: PublicResumeFixture[]
}

type BackendFixture = { status: number; body: unknown }

type ContactRequestRecord = {
    method: string
    path: string
    body: unknown
}

const portfolioFixtures = new Map<string, BackendFixture>()
const serverRequests: string[] = []
const browserUnexpectedRequests = new Map<Page, string[]>()

let mockBackend: http.Server

test.use({ serviceWorkers: 'block' })

function escapeRegExp(value: string): string {
    return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function portfolioPath(username: string): string {
    return `${backendPathPrefix}/portfolio/${encodeURIComponent(username)}`
}

function resumeFixture(
    overrides: Pick<PublicResumeFixture, 'id' | 'title'> & Partial<PublicResumeFixture>
): PublicResumeFixture {
    return {
        created_at: '2026-02-01T12:00:00Z',
        updated_at: '2026-03-15T12:00:00Z',
        accessible_text: `${overrides.title}\nExperience`,
        ...overrides,
    }
}

function registerPortfolio(fixture: PortfolioFixture, status = 200) {
    portfolioFixtures.set(fixture.username, { status, body: fixture })
}

function registerUnavailablePortfolio(
    username: string,
    status = 404,
    detail = 'Portfolio not found'
) {
    portfolioFixtures.set(username, { status, body: { detail } })
}

function corsHeaders(route: Route) {
    const requestHeaders = route.request().headers()
    return {
        'access-control-allow-origin': requestHeaders.origin ?? appOrigin,
        'access-control-allow-credentials': 'true',
        'access-control-allow-methods': 'GET, POST, OPTIONS',
        'access-control-allow-headers':
            requestHeaders['access-control-request-headers'] ?? 'authorization, content-type',
        'content-type': 'application/json',
        vary: 'Origin',
    }
}

function fulfillJson(route: Route, data: unknown, status = 200) {
    const responseStatus = route.request().method() === 'OPTIONS' ? 204 : status
    return route.fulfill({
        status: responseStatus,
        headers: corsHeaders(route),
        body: responseStatus === 204 ? '' : JSON.stringify(data),
    })
}

async function installPublicMocks(page: Page) {
    const unexpected: string[] = []
    browserUnexpectedRequests.set(page, unexpected)

    await page.addInitScript(() => {
        localStorage.setItem('latexy-analytics-consent', 'denied')
    })

    // Registered first so narrower mocks below take precedence. Any other
    // browser-side backend request fails the test diagnostics instead of
    // reaching a live backend.
    await page.route(
        url => url.origin === backendOrigin,
        route => {
            if (route.request().method() === 'OPTIONS') return fulfillJson(route, null, 204)
            const pathname = new URL(route.request().url()).pathname
            unexpected.push(`${route.request().method()} ${pathname}`)
            return fulfillJson(route, { detail: `Unmocked portfolio API route: ${pathname}` }, 501)
        }
    )

    await page.route('**/api/auth/get-session', route =>
        route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(null),
        })
    )
    await page.route('**/api/auth/providers', route =>
        route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ google: false, github: false, oidc: null }),
        })
    )
    await page.route(
        url =>
            url.origin === backendOrigin &&
            url.pathname === `${backendPathPrefix}/config/feature-flags`,
        route => fulfillJson(route, {})
    )
    await page.route(
        url =>
            url.origin === backendOrigin &&
            url.pathname === `${backendPathPrefix}/config/entitlements`,
        route =>
            fulfillJson(route, {
                features: {
                    a09: true,
                    b04: true,
                    compile: true,
                    g12: true,
                    g13: true,
                    i01: true,
                },
                plan_family: 'free',
            })
    )
    await page.route(
        url =>
            url.origin === backendOrigin &&
            url.pathname === `${backendPathPrefix}/tenants/resolve-host`,
        route => fulfillJson(route, { tenant: null })
    )
    await page.route(
        url =>
            url.origin === backendOrigin &&
            url.pathname === `${backendPathPrefix}/subscription/plans`,
        route =>
            fulfillJson(route, {
                plans: {},
                billing: {
                    feature_enabled: false,
                    mode: 'disabled',
                    available: false,
                    reason: 'portfolio fixture',
                    message: 'Billing disabled in portfolio fixture',
                },
            })
    )
    await page.route(
        url =>
            url.origin === backendOrigin &&
            url.pathname === `${backendPathPrefix}/telemetry/frontend`,
        route => fulfillJson(route, null, 204)
    )
    await page.route(
        url =>
            url.origin === backendOrigin &&
            url.pathname === `${backendPathPrefix}/analytics/track/page-view`,
        route => fulfillJson(route, null, 204)
    )
    await page.route(
        url =>
            [appOrigin, backendOrigin].includes(url.origin) &&
            (url.pathname === '/public/trial-status' ||
                url.pathname === '/api/public/trial-status'),
        route =>
            fulfillJson(route, {
                usageCount: 0,
                remainingUses: 3,
                blocked: false,
                canUse: true,
                lastUsed: null,
                trialLimit: 3,
            })
    )
    await page.routeWebSocket('**/ws/**', socket => socket.close())
}

async function mockContactEndpoint(
    page: Page,
    username: string,
    response: { status?: number; body?: unknown } = {}
) {
    const requests: ContactRequestRecord[] = []
    const status = response.status ?? 200
    const body = response.body ?? { success: true }

    await page.route(
        url =>
            url.origin === backendOrigin && url.pathname === `${portfolioPath(username)}/contact`,
        route => {
            if (route.request().method() === 'OPTIONS') return fulfillJson(route, null, 204)
            requests.push({
                method: route.request().method(),
                path: new URL(route.request().url()).pathname,
                body: route.request().postDataJSON(),
            })
            return fulfillJson(route, body, status)
        }
    )

    return { requests }
}

test.beforeAll(async () => {
    mockBackend = http.createServer((request, response) => {
        const method = request.method ?? 'GET'
        const url = new URL(request.url ?? '/', backendOrigin)
        serverRequests.push(`${method} ${url.pathname}`)

        const match =
            method === 'GET'
                ? url.pathname.match(
                      new RegExp(`^${escapeRegExp(backendPathPrefix)}/portfolio/([^/]+)$`)
                  )
                : null
        const fixture = match ? portfolioFixtures.get(decodeURIComponent(match[1])) : undefined
        if (!fixture) {
            response.writeHead(404, { 'content-type': 'application/json' })
            response.end(JSON.stringify({ detail: 'Portfolio not found' }))
            return
        }
        response.writeHead(fixture.status, { 'content-type': 'application/json' })
        response.end(JSON.stringify(fixture.body))
    })

    const port = Number(backendBaseUrl.port || (backendBaseUrl.protocol === 'https:' ? 443 : 80))
    await new Promise<void>((resolve, reject) => {
        mockBackend.once('error', reject)
        mockBackend.listen(port, backendBaseUrl.hostname, () => resolve())
    })
})

test.beforeEach(() => {
    portfolioFixtures.clear()
    serverRequests.length = 0
    browserUnexpectedRequests.clear()
})

test.afterEach(() => {
    expect([...browserUnexpectedRequests.values()].flat()).toEqual([])
})

test.afterAll(async () => {
    if (!mockBackend?.listening) return
    mockBackend.closeIdleConnections()
    await new Promise<void>(resolve => mockBackend.close(() => resolve()))
})

test('loads a public portfolio with semantic headings, resume disclosures and contact anchors', async ({
    page,
}) => {
    registerPortfolio({
        username: 'maya-chen',
        name: 'Maya Chen',
        tagline: 'Backend engineer building reliable systems.',
        theme: 'minimal',
        resumes: [
            resumeFixture({
                id: '11111111-1111-1111-1111-111111111111',
                title: 'Senior Backend Engineer',
                updated_at: '2026-03-15T12:00:00Z',
                accessible_text: 'Maya Chen\nSenior Backend Engineer\nBuilt reliable APIs.',
            }),
            resumeFixture({
                id: '22222222-2222-2222-2222-222222222222',
                title: 'Platform Engineer',
                updated_at: '2026-02-10T12:00:00Z',
                accessible_text: '',
            }),
        ],
    })
    await installPublicMocks(page)

    const response = await page.goto('/u/maya-chen')
    expect(response?.status()).toBe(200)
    await expect(page).toHaveTitle('maya-chen — Portfolio')

    const portfolio = page.locator('#main-content .ph-no-capture.min-h-screen')
    await expect(
        portfolio.getByRole('heading', { level: 1, name: 'Maya Chen', exact: true })
    ).toBeVisible()
    await expect(
        portfolio.getByText('Backend engineer building reliable systems.', { exact: true })
    ).toBeVisible()
    await expect(portfolio.getByRole('heading', { level: 1 })).toHaveCount(1)
    await expect(
        portfolio.getByRole('heading', { level: 2, name: 'Resumes', exact: true })
    ).toBeVisible()
    await expect(
        portfolio.getByRole('heading', { level: 2, name: 'Contact', exact: true })
    ).toBeVisible()

    await expect(portfolio).toHaveClass(/\bbg-white\b/)
    await expect(portfolio).toHaveClass(/\btext-gray-900\b/)

    const header = portfolio.locator('header')
    const resumesLink = header.getByRole('link', { name: 'Resumes', exact: true })
    const contactLink = header.getByRole('link', { name: 'Contact', exact: true })
    await expect(resumesLink).toHaveAttribute('href', '#resumes')
    await expect(contactLink).toHaveAttribute('href', '#contact')
    await expect(resumesLink).toHaveClass(/\btext-blue-600\b/)

    await expect(portfolio.getByText('Senior Backend Engineer', { exact: true })).toBeVisible()
    await expect(portfolio.getByText('Platform Engineer', { exact: true })).toBeVisible()
    await expect(portfolio.getByText('Updated Mar 2026', { exact: true })).toBeVisible()
    await expect(portfolio.getByText('Updated Feb 2026', { exact: true })).toBeVisible()

    const disclosures = portfolio.getByText('Read accessible resume text', { exact: true })
    await expect(disclosures).toHaveCount(2)
    const readableTexts = portfolio.locator('details pre')
    await expect(readableTexts.nth(0)).toBeHidden()
    await disclosures.nth(0).click()
    await expect(readableTexts.nth(0)).toBeVisible()
    await expect(readableTexts.nth(0)).toContainText('Built reliable APIs.')
    await disclosures.nth(1).click()
    await expect(readableTexts.nth(1)).toHaveText('No readable text is available for this resume.')

    const contactSection = portfolio.locator('#contact')
    await expect(contactSection.getByLabel('Name', { exact: true })).toBeVisible()
    await expect(contactSection.getByLabel('Email', { exact: true })).toBeVisible()
    await expect(contactSection.getByLabel('Message', { exact: true })).toBeVisible()
    await expect(contactSection.getByRole('button', { name: 'Send', exact: true })).toBeVisible()

    const portfolioFooter = portfolio.locator('footer')
    await expect(
        portfolioFooter.getByRole('link', { name: 'Latexy', exact: true })
    ).toHaveAttribute('href', 'https://latexy.xyz')

    await contactLink.click()
    await expect(page).toHaveURL(/\/u\/maya-chen#contact$/)
    await expect(portfolio.locator('#contact')).toBeInViewport()

    expect(serverRequests).toContain('GET /portfolio/maya-chen')
})

test('renders dark and professional portfolio themes with matching surface and accent styles', async ({
    page,
}) => {
    registerPortfolio({
        username: 'theme-dark',
        name: 'Dark Theme Owner',
        theme: 'dark',
        resumes: [
            resumeFixture({
                id: '33333333-3333-3333-3333-333333333333',
                title: 'Dark Resume',
            }),
        ],
    })
    registerPortfolio({
        username: 'theme-pro',
        name: 'Professional Owner',
        theme: 'professional',
        resumes: [
            resumeFixture({
                id: '44444444-4444-4444-4444-444444444444',
                title: 'Professional Resume',
            }),
        ],
    })
    await installPublicMocks(page)

    await page.goto('/u/theme-dark')
    let portfolio = page.locator('#main-content .ph-no-capture.min-h-screen')
    await expect(portfolio).toHaveClass(/\bbg-gray-950\b/)
    await expect(portfolio).toHaveClass(/\btext-gray-100\b/)
    await expect(portfolio.locator('header')).toHaveClass(/\bborder-gray-800\b/)
    await expect(
        portfolio.locator('header').getByRole('link', { name: 'Resumes', exact: true })
    ).toHaveClass(/\btext-blue-400\b/)
    let card = portfolio.locator('#resumes .grid > div').first()
    await expect(card).toHaveClass(/\bbg-gray-900\b/)
    await expect(card).toHaveClass(/\bborder-gray-800\b/)
    await expect(portfolio.getByText('Dark Resume', { exact: true })).toBeVisible()

    await page.goto('/u/theme-pro')
    portfolio = page.locator('#main-content .ph-no-capture.min-h-screen')
    await expect(portfolio).toHaveClass(/\bbg-slate-50\b/)
    await expect(portfolio).toHaveClass(/\btext-slate-900\b/)
    await expect(portfolio.locator('header')).toHaveClass(/\bborder-gray-200\b/)
    await expect(
        portfolio.locator('header').getByRole('link', { name: 'Resumes', exact: true })
    ).toHaveClass(/\btext-blue-600\b/)
    card = portfolio.locator('#resumes .grid > div').first()
    await expect(card).toHaveClass(/\bbg-white\b/)
    await expect(card).toHaveClass(/\bborder-slate-200\b/)
    await expect(card).toHaveClass(/\bshadow-sm\b/)
    await expect(portfolio.getByText('Professional Resume', { exact: true })).toBeVisible()
})

test('shows the public empty state when no resumes are visible on the portfolio', async ({
    page,
}) => {
    registerPortfolio({
        username: 'quiet-dev',
        theme: 'minimal',
        resumes: [],
    })
    await installPublicMocks(page)

    const response = await page.goto('/u/quiet-dev')
    expect(response?.status()).toBe(200)

    const portfolio = page.locator('#main-content .ph-no-capture.min-h-screen')
    await expect(
        portfolio.getByRole('heading', { level: 1, name: 'quiet-dev', exact: true })
    ).toBeVisible()
    await expect(portfolio.getByText('No public resumes yet.', { exact: true })).toBeVisible()
    await expect(portfolio.getByText('Read accessible resume text', { exact: true })).toHaveCount(0)
    await expect(portfolio.locator('#contact')).toBeVisible()
    await expect(portfolio.getByLabel('Name', { exact: true })).toBeVisible()
})

test('renders the unavailable 404 state for missing, disabled and failing portfolios', async ({
    page,
}) => {
    registerUnavailablePortfolio('missing-dev', 404)
    registerUnavailablePortfolio('disabled-dev', 404)
    registerUnavailablePortfolio('failing-dev', 503, 'Portfolio service unavailable')
    await installPublicMocks(page)

    for (const username of ['missing-dev', 'disabled-dev', 'failing-dev']) {
        const response = await page.goto(`/u/${username}`)
        expect(response?.status(), `${username} unavailable status`).toBeLessThan(500)
        await expect(
            page.getByRole('heading', {
                level: 1,
                name: 'This page could not be found.',
                exact: true,
            })
        ).toBeVisible()
        await expect(page.getByText('404', { exact: true })).toBeVisible()
        await expect(page.getByRole('link', { name: 'Back home', exact: true })).toBeVisible()
        await expect(page.getByRole('heading', { name: 'Resumes', exact: true })).toHaveCount(0)
        await expect(page.getByLabel('Name', { exact: true })).toHaveCount(0)
    }

    expect(serverRequests).toEqual(
        expect.arrayContaining([
            'GET /portfolio/missing-dev',
            'GET /portfolio/disabled-dev',
            'GET /portfolio/failing-dev',
        ])
    )
})

test('validates the contact form and sends a complete message', async ({ page }) => {
    registerPortfolio({
        username: 'contact-demo',
        name: 'Contact Demo',
        theme: 'minimal',
        resumes: [],
    })
    await installPublicMocks(page)
    const contact = await mockContactEndpoint(page, 'contact-demo')

    await page.goto('/u/contact-demo')
    const portfolio = page.locator('#main-content .ph-no-capture.min-h-screen')
    const nameInput = portfolio.getByLabel('Name', { exact: true })
    const emailInput = portfolio.getByLabel('Email', { exact: true })
    const messageInput = portfolio.getByLabel('Message', { exact: true })
    const sendButton = portfolio.getByRole('button', { name: 'Send', exact: true })

    await expect(nameInput).toHaveAttribute('required', '')
    await expect(emailInput).toHaveAttribute('required', '')
    await expect(messageInput).toHaveAttribute('required', '')
    await expect(nameInput).toHaveAttribute('maxlength', '100')
    await expect(emailInput).toHaveAttribute('maxlength', '254')
    await expect(messageInput).toHaveAttribute('maxlength', '5000')
    await expect(emailInput).toHaveAttribute('type', 'email')

    await sendButton.click()
    expect(contact.requests).toHaveLength(0)
    expect(await nameInput.evaluate(element => (element as HTMLInputElement).checkValidity())).toBe(
        false
    )
    expect(
        await emailInput.evaluate(element => (element as HTMLInputElement).checkValidity())
    ).toBe(false)
    expect(
        await messageInput.evaluate(element => (element as HTMLTextAreaElement).checkValidity())
    ).toBe(false)

    await nameInput.fill('Ada Visitor')
    await emailInput.fill('not-an-email')
    await messageInput.fill('Hello Maya, I enjoyed your portfolio.')
    await sendButton.click()
    expect(contact.requests).toHaveLength(0)
    expect(
        await emailInput.evaluate(element => (element as HTMLInputElement).checkValidity())
    ).toBe(false)
    await expect(portfolio.getByRole('status')).toHaveCount(0)

    await emailInput.fill('ada@example.com')
    await sendButton.click()

    const status = portfolio.getByRole('status')
    await expect(status).toHaveText('Your message was sent.')
    await expect(status).toHaveClass(/\btext-green-600\b/)
    await expect(nameInput).toHaveValue('')
    await expect(emailInput).toHaveValue('')
    await expect(messageInput).toHaveValue('')

    expect(contact.requests).toEqual([
        {
            method: 'POST',
            path: '/portfolio/contact-demo/contact',
            body: {
                name: 'Ada Visitor',
                email: 'ada@example.com',
                message: 'Hello Maya, I enjoyed your portfolio.',
            },
        },
    ])
})

test('keeps contact input and surfaces the backend error when delivery fails', async ({ page }) => {
    registerPortfolio({
        username: 'error-demo',
        name: 'Error Demo',
        theme: 'minimal',
        resumes: [],
    })
    await installPublicMocks(page)
    const contact = await mockContactEndpoint(page, 'error-demo', {
        status: 503,
        body: { detail: 'Messaging is temporarily unavailable. Please try again later.' },
    })

    await page.goto('/u/error-demo')
    const portfolio = page.locator('#main-content .ph-no-capture.min-h-screen')
    await portfolio.getByLabel('Name', { exact: true }).fill('Ada Visitor')
    await portfolio.getByLabel('Email', { exact: true }).fill('ada@example.com')
    await portfolio.getByLabel('Message', { exact: true }).fill('Please deliver this message.')
    await portfolio.getByRole('button', { name: 'Send', exact: true }).click()

    const status = portfolio.getByRole('status')
    await expect(status).toContainText(
        'Messaging is temporarily unavailable. Please try again later.'
    )
    await expect(status).toHaveClass(/\btext-red-600\b/)
    await expect(portfolio.getByLabel('Name', { exact: true })).toHaveValue('Ada Visitor')
    await expect(portfolio.getByLabel('Email', { exact: true })).toHaveValue('ada@example.com')
    await expect(portfolio.getByLabel('Message', { exact: true })).toHaveValue(
        'Please deliver this message.'
    )
    await expect(portfolio.getByRole('button', { name: 'Send', exact: true })).toBeEnabled()
    expect(contact.requests).toHaveLength(1)
})
