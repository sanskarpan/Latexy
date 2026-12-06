import { mkdir } from 'node:fs/promises'
import path from 'node:path'
import { expect, test } from './quality-test'
import { fulfillQualityJson, QUALITY_FEATURES, qualityOrigins } from './mock-api'

const artifacts = process.env.LANDING_SCREENSHOT_DIR
const widths = [320, 390, 768, 1100, 1440]

test.beforeEach(async ({ page }) => {
    const { appOrigin, backendOrigin } = qualityOrigins()
    await page.route(
        url => url.origin === backendOrigin,
        route => {
            const pathname = new URL(route.request().url()).pathname
            return fulfillQualityJson(
                route,
                pathname === '/config/entitlements'
                    ? { features: { ...QUALITY_FEATURES, b10: true } }
                    : pathname === '/tenants/resolve-host'
                      ? { tenant: null }
                      : pathname === '/portfolio/resolve-domain'
                        ? { profile: null }
                        : {}
            )
        }
    )
    await page.route(
        url => url.origin === appOrigin && url.pathname.startsWith('/api/auth/'),
        route => fulfillQualityJson(route, null)
    )
})

for (const mode of ['dark', 'light']) {
    for (const contrast of ['normal', 'high']) {
        for (const width of widths) {
            test(`proof landing ${mode} ${contrast} ${width}: document states, review, versions and navigation`, async ({
                page,
                context,
            }) => {
                await page.setViewportSize({ width, height: 960 })
                await context.addCookies([
                    { name: 'latexy-theme', value: mode, url: qualityOrigins().appOrigin },
                    { name: 'latexy-contrast', value: contrast, url: qualityOrigins().appOrigin },
                ])
                await page.goto('/', { waitUntil: 'networkidle' })
                await page.evaluate(() => document.fonts.ready)
                await page.addStyleTag({ content: 'nextjs-portal { display: none !important; }' })
                await expect(page.locator('html')).toHaveAttribute('data-mode', mode)
                await expect(page.locator('html')).toHaveAttribute('data-contrast', contrast)

                const hero = page.locator('.pf-hero')
                await expect(hero.getByRole('heading', { level: 1 })).toContainText(
                    'Your experience'
                )
                await expect(hero.locator('[data-marketing-action]')).toHaveAttribute(
                    'href',
                    '/try?mode=visual'
                )
                await expect(hero.getByRole('link', { name: 'Inspect the sample' })).toHaveAttribute(
                    'href',
                    '#proof-desk'
                )

                const desk = page.getByTestId('proof-desk')
                await expect(desk).toBeVisible()
                const paper = desk.locator('.pf-paper')
                await expect(paper.getByRole('heading', { name: 'Alex Rivera' })).toBeVisible()
                await expect(desk.getByTestId('proof-score')).toHaveText('87')
                await expect(
                    desk.getByRole('button', { name: 'Senior Product Designer at Linear' })
                ).toHaveAttribute('aria-pressed', 'true')

                await desk.getByRole('button', { name: 'General', exact: true }).click()
                await expect(desk.getByTestId('proof-score')).toHaveText('62')
                await expect(paper).toContainText(
                    'Worked with engineering to ship the checkout flow.'
                )
                await desk.getByRole('button', { name: 'Tailored', exact: true }).click()
                await expect(desk.getByTestId('proof-score')).toHaveText('87')

                await desk.getByRole('button', { name: 'LaTeX', exact: true }).click()
                await expect(desk.getByRole('article', { name: /LaTeX source/ })).toBeVisible()
                await desk.getByRole('button', { name: 'ATS', exact: true }).click()
                const parse = desk.getByRole('article', { name: /ATS parse/ })
                await expect(parse).toBeVisible()
                await expect(parse).toContainText('alex@example.com')
                await desk.getByRole('button', { name: 'PDF', exact: true }).click()
                await expect(paper).toBeVisible()

                await desk
                    .getByRole('button', { name: 'Design Systems Lead at Vercel' })
                    .click()
                await expect(desk.getByTestId('proof-score')).toHaveText('84')
                await expect(paper).toContainText('Built the accessible component library')
                await desk.getByRole('button', { name: 'UX Researcher at Stripe' }).click()
                await expect(desk.getByTestId('proof-score')).toHaveText('89')

                const review = page.locator('#resume-feedback')
                await review.getByRole('tab', { name: 'Evidence', exact: true }).click()
                await expect(review.getByRole('tabpanel')).toContainText(
                    'Make the claim concrete.'
                )
                await review.getByRole('button', { name: /Use this revision/ }).click()
                await expect(review.getByRole('status')).toContainText('Revision applied')
                await expect(review.locator('.pf-galley')).toContainText(
                    'documented how product teams used it'
                )
                await review.getByRole('button', { name: /Undo revision/ }).click()
                await expect(review.getByRole('status')).toContainText(
                    'Previous wording restored'
                )

                const versions = page.locator('#tailor-application')
                await versions
                    .getByRole('button', { name: /Design Systems Lead/ })
                    .click()
                await expect(
                    versions.locator('.pf-mini-tailored .pf-mini-paper')
                ).toContainText('Owned the design system and component library.')
                await expect(versions.getByRole('status')).toContainText('Vercel')

                const source = page.locator('#source-to-pdf')
                await source.getByLabel('Engine').selectOption('XeLaTeX')
                await expect(source.locator('.pf-log')).toContainText('XeLaTeX')

                const question = page.locator('.pf-faq summary').first()
                await question.click()
                await expect(page.locator('.pf-faq details').first()).toHaveAttribute('open', '')

                if (width <= 1020) {
                    const menu = page.locator('.pf-menu-trigger')
                    await menu.click()
                    await expect(menu).toHaveAttribute('aria-expanded', 'true')
                    await expect(page.locator('#landing-navigation')).toBeVisible()
                    await page.keyboard.press('Escape')
                    await expect(menu).toHaveAttribute('aria-expanded', 'false')
                    await expect(menu).toBeFocused()
                } else {
                    await expect(page.locator('.pf-menu-trigger')).toBeHidden()
                    await expect(page.locator('.pf-contrast-control')).toBeVisible()
                }

                expect(
                    await page.evaluate(
                        () => document.documentElement.scrollWidth <= innerWidth + 1
                    )
                ).toBe(true)

                if (artifacts) {
                    await mkdir(artifacts, { recursive: true })
                    const prefix = `${mode}-${contrast}-${width}`
                    await page.screenshot({
                        path: path.join(artifacts, `${prefix}-page.png`),
                        fullPage: true,
                        animations: 'disabled',
                    })
                    await hero.screenshot({
                        path: path.join(artifacts, `${prefix}-hero.png`),
                        animations: 'disabled',
                    })
                }
            })
        }
    }
}

for (const state of ['disabled', 'failed', 'source-only']) {
    test(`proof CTA stays available: ${state}`, async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 })
        const { backendOrigin } = qualityOrigins()
        await page.route(
            url => url.origin === backendOrigin && url.pathname === '/config/entitlements',
            route =>
                fulfillQualityJson(
                    route,
                    {
                        features: {
                            ...QUALITY_FEATURES,
                            a09: state === 'source-only',
                            c01: state === 'source-only',
                            b10: false,
                        },
                    },
                    state === 'failed' ? 503 : 200
                )
        )
        await page.goto('/', { waitUntil: 'networkidle' })
        const hero = page.locator('.pf-hero-actions')
        if (state === 'source-only') {
            await expect(
                hero.getByRole('link', { name: 'Open the source editor' })
            ).toHaveAttribute('href', '/try?mode=source')
        } else {
            await expect(
                hero.getByRole('link', { name: 'Start your résumé' })
            ).toHaveAttribute('href', '/try?mode=visual')
        }
        await expect(hero.locator('[data-marketing-action]')).toBeVisible()
        await expect(hero.locator('[data-marketing-status]')).toHaveCount(0)
        await expect(hero.getByRole('link', { name: 'Inspect the sample' })).toBeVisible()
        await expect(
            page.getByRole('link', { name: 'Product', exact: true }).first()
        ).toBeAttached()
    })
}

test('proof replay shows the revision and retargets the sample', async ({ page }) => {
    await page.goto('/', { waitUntil: 'networkidle' })
    const desk = page.getByTestId('proof-desk')
    const paper = desk.locator('.pf-paper')
    await expect(paper.locator('.pf-paper-old')).toContainText(
        'Worked with engineering to ship the checkout flow.'
    )
    await expect(paper.locator('.pf-paper-changed')).toContainText(
        'Designed the checkout flow with research and engineering.'
    )

    await desk.getByTestId('proof-replay').click()
    await expect(desk).toHaveAttribute('data-sequence', 'replaying')
    await expect(desk).toHaveAttribute('data-variant', 'general')
    await expect(paper.locator('.pf-paper-old')).toHaveCount(0)
    await expect(desk).toHaveAttribute('data-variant', 'tailored', { timeout: 5000 })
    await expect(desk.getByTestId('proof-score')).toHaveText('87', { timeout: 5000 })
    await expect(desk).toHaveAttribute('data-sequence', 'idle', { timeout: 5000 })
    await expect(paper.locator('.pf-paper-old')).toHaveCount(1)

    await desk.getByRole('button', { name: 'Design Systems Lead at Vercel' }).click()
    await expect(desk.getByTestId('proof-score')).toHaveText('84')
    await expect(desk.locator('.pf-desk-keywords')).toContainText('design systems')
    await expect(desk.locator('.pf-paper-changed')).toContainText(
        'Built the accessible component library used across product surfaces.'
    )
})

for (const mode of ['dark', 'light']) {
    test(`proof landing ${mode}: forced colors, reduced motion and keyboard controls`, async ({
        page,
        context,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 })
        await context.addCookies([
            { name: 'latexy-theme', value: mode, url: qualityOrigins().appOrigin },
        ])
        await page.emulateMedia({ forcedColors: 'active', reducedMotion: 'reduce' })
        await page.goto('/', { waitUntil: 'networkidle' })
        const desk = page.getByTestId('proof-desk')

        const general = desk.getByRole('button', { name: 'General', exact: true })
        await expect(general).toBeEnabled()
        await general.focus()
        await expect(general).toBeFocused()
        const focus = await general.evaluate(element => {
            const style = getComputedStyle(element)
            return {
                outline: style.outlineStyle,
                width: Number.parseFloat(style.outlineWidth),
            }
        })
        expect(focus.outline).not.toBe('none')
        expect(focus.width).toBeGreaterThanOrEqual(2)

        await page.keyboard.press('Enter')
        await expect(general).toHaveAttribute('aria-pressed', 'true')
        await expect(desk.getByTestId('proof-score')).toHaveText('62')

        const selection = await desk.locator('.pf-paper li').first().evaluate(element => {
            const range = document.createRange()
            range.selectNodeContents(element)
            window.getSelection()!.removeAllRanges()
            window.getSelection()!.addRange(range)
            const style = getComputedStyle(element, '::selection')
            const probe = window.document.createElement('span')
            probe.style.color = 'HighlightText'
            probe.style.background = 'Highlight'
            window.document.body.append(probe)
            const system = getComputedStyle(probe)
            const result = {
                selected: window.getSelection()!.toString().length,
                color: style.color,
                background: style.backgroundColor,
                systemColor: system.color,
                systemBackground: system.backgroundColor,
            }
            probe.remove()
            return result
        })
        expect(selection.selected).toBeGreaterThan(10)
        expect(selection.color).toBe(selection.systemColor)
        expect(selection.background).toBe(selection.systemBackground)
    })
}

test('proof landing server HTML keeps the sample readable and controls disabled without JavaScript', async ({
    browser,
}) => {
    const context = await browser.newContext({ javaScriptEnabled: false })
    const page = await context.newPage()
    await page.goto(qualityOrigins().appOrigin, { waitUntil: 'load' })
    const desk = page.getByTestId('proof-desk')
    await expect(desk.locator('.pf-paper')).toContainText('Alex Rivera')
    await expect(desk.locator('.pf-paper')).toContainText(
        'Designed the checkout flow with research and engineering.'
    )
    for (const name of ['PDF', 'LaTeX', 'ATS', 'General', 'Tailored']) {
        await expect(
            desk.locator('button', { hasText: new RegExp(`^${name}$`) })
        ).toBeDisabled()
    }
    await expect(
        desk.locator('button[aria-label="Senior Product Designer at Linear"]')
    ).toBeDisabled()
    await context.close()
})
