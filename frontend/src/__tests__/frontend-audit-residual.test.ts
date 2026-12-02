import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

function read(relative: string) {
  return readFileSync(new URL(relative, import.meta.url), 'utf8')
}

describe('consent banner does not overlay interactive controls', () => {
  const banner = read('../components/analytics/AnalyticsConsentBanner.tsx')
  const layout = read('../app/layout.tsx')

  it('renders in document flow instead of a fixed overlay', () => {
    expect(banner).not.toContain('fixed inset-x-3')
    expect(banner).not.toContain('bottom-3')
    expect(banner).toContain('relative border-b border-line bg-surface')
    expect(layout.indexOf('<AnalyticsProvider />')).toBeGreaterThan(layout.indexOf('<GlobalHeader />'))
  })

  it('keeps both decisions in the visible top row with 44px targets', () => {
    expect(banner).toContain('Essential only')
    expect(banner).toContain('Allow analytics')
    expect(banner).toContain('min-h-[44px]')
  })
})

describe('pricing shows live catalog values without sign-in', () => {
  const pricing = read('../app/pricing/page.tsx')
  const tierPrice = read('../components/billing/PricingTierPrice.tsx')
  const catalog = read('../components/billing/PublicPlanCatalog.tsx')

  it('renders the same live plan catalog as billing', () => {
    expect(pricing).toContain('<PublicPlanCatalog />')
    expect(pricing).toContain('<PricingTierPrice planId={t.id} />')
    expect(tierPrice).toContain('apiClient.getSubscriptionPlans()')
    expect(catalog).toContain('apiClient.getSubscriptionPlans()')
    expect(catalog).toContain('catalogPlansForPeriod(plans,')
  })

  it('removes the sign-in-to-see-prices wall', () => {
    expect(pricing).not.toContain('Sign in to see current prices')
    expect(pricing).toContain('no need to sign in to compare plans')
    expect(tierPrice).toContain('No sign-in required')
  })
})

describe('heading and reading-size floor', () => {
  const globals = read('../app/globals.css')
  const editor = read('../app/workspace/[resumeId]/edit/page.tsx')
  const workspaceDetail = read('../app/workspaces/[workspaceId]/page.tsx')
  const workspace = read('../app/workspace/page.tsx')

  it('provides one H1 on the editor and team workspace surfaces', () => {
    expect(editor).toContain('<h1 className="sr-only">')
    expect(editor).toContain('aria-label="Resume title"')
    expect(workspaceDetail).toContain('<h1 className="sr-only">Team workspace:')
    expect(workspaceDetail).not.toContain('<h1 className="text-2xl font-semibold">')
  })

  it('keeps workspace card headings below the page H1', () => {
    expect(workspace).toContain('<h2 className="mt-2 line-clamp-2 text-lg font-semibold text-fg">{resume.title}</h2>')
  })

  it('raises every sub-12px utility size to the 12px floor', () => {
    for (const token of ['text-[7px]', 'text-[8px]', 'text-[9px]', 'text-[10px]', 'text-[10.5px]', 'text-[11px]', 'text-[0.6rem]', 'text-[0.62rem]', 'text-[0.7rem]']) {
      expect(globals).toContain(`[class*='${token}']`)
    }
    expect(globals).toContain('font-size: 0.75rem')
  })
})

describe('async surface feedback', () => {
  const billing = read('../app/billing/page.tsx')
  const manager = read('../components/billing/SubscriptionManager.tsx')
  const dashboard = read('../app/dashboard/page.tsx')
  const settings = read('../app/settings/page.tsx')
  const dictionary = read('../components/PersonalDictionarySettings.tsx')

  it('deduplicates billing catalog and subscription reads per mount', () => {
    expect(billing).toContain('plansRequestRef')
    expect(billing).toContain('const canReuse = !force')
    expect(billing).toContain('onClick={() => fetchPlans(true)}')
    expect(manager).toContain('subscriptionFetchRef')
    expect(manager).toContain('const canReuse = !force')
    expect(manager).toContain('fetchSubscription(false, true)')
  })

  it('uses layout-stable skeletons instead of bare loading sentences', () => {
    expect(billing).not.toContain('>Loading plans...</div>')
    expect(manager).not.toContain('>Loading subscription state...</div>')
    expect(billing).toContain('aria-label="Loading plans"')
    expect(manager).toContain('aria-label="Loading subscription state"')
    expect(dashboard).toContain('KPI_LABELS.map')
    expect(dashboard).toContain('aria-label="Loading dashboard metrics"')
    expect(dictionary).toContain('aria-label="Loading personal dictionary"')
    expect(dictionary).toContain('8_000')
    expect(settings).toContain('aria-label="Loading notification preferences"')
    expect(settings).toContain('8_000')
  })
})

describe('tracker and cover-letter forms', () => {
  const tracker = read('../components/AddApplicationModal.tsx')
  const coverLetter = read('../app/workspace/[resumeId]/cover-letter/page.tsx')

  it('keeps every tracker field labelled and shows progress plus inline errors', () => {
    expect(tracker).toContain('htmlFor="application-company"')
    expect(tracker).toContain('htmlFor="application-role"')
    expect(tracker).toContain('htmlFor="application-status"')
    expect(tracker).toContain('role="status"')
    expect(tracker).toContain('Saving application')
    expect(tracker).toContain('submitError')
    expect(tracker).toContain('aria-label="Close add application dialog"')
  })

  it('labels cover-letter controls and exposes generation progress', () => {
    expect(coverLetter).toContain('htmlFor="cover-letter-job-description"')
    expect(coverLetter).toContain('htmlFor="cover-letter-company"')
    expect(coverLetter).toContain('htmlFor="cover-letter-role"')
    expect(coverLetter).toContain('role="progressbar"')
    expect(coverLetter).toContain('aria-valuenow')
  })
})
