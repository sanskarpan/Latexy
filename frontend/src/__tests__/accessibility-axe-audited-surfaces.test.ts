import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { JSDOM } from 'jsdom'
import * as axe from 'axe-core'
import { describe, expect, it, vi } from 'vitest'

vi.mock('next/link', () => ({
  default: (props: React.ComponentProps<'a'>) => React.createElement('a', props),
}))
vi.mock('@/lib/analytics/posthog', () => ({ writeAnalyticsConsent: vi.fn() }))
vi.mock('@/components/I18nProvider', () => ({
  useI18n: () => ({ t: (key: string) => key }),
}))
vi.mock('@/lib/auth-client', () => ({
  signIn: { email: vi.fn() },
  signUp: { email: vi.fn() },
  authClient: {
    signIn: { social: vi.fn(), passkey: vi.fn() },
    twoFactor: { verifyBackupCode: vi.fn(), verifyTotp: vi.fn() },
  },
  useSession: () => ({ data: null }),
}))
vi.mock('@/lib/signup-funnel', () => ({
  trackOAuthFailure: vi.fn(),
  trackSignupStarted: vi.fn(),
}))
vi.mock('@/lib/passkey-security', () => ({ supportsPasskeys: () => true }))
vi.mock('@/lib/oauth-callback', () => ({
  mapOAuthCallbackError: () => undefined,
  oauthErrorCallbackURL: () => '/login',
  safeOAuthDestination: (value?: string) => value ?? '/workspace',
}))
vi.mock('@/components/brand/BrandLogo', () => ({
  BrandLogo: () => React.createElement('span', null, 'Latexy'),
}))
vi.mock('@/contexts/EntitlementsContext', () => ({
  useEntitlements: () => ({ can: () => true }),
}))
vi.mock('@/lib/api-client', () => ({
  apiClient: {
    listAllResumes: vi.fn().mockResolvedValue([]),
    createApplication: vi.fn(),
  },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import AnalyticsConsentBanner from '@/components/analytics/AnalyticsConsentBanner'
import SignInForm from '@/components/auth/SignInForm'
import SignUpForm from '@/components/auth/SignUpForm'
import AddApplicationModal from '@/components/AddApplicationModal'
import PricingCard from '@/components/billing/PricingCard'
import type { CatalogPlan } from '@/lib/plan-catalog'

const plan: CatalogPlan = {
  id: 'pro',
  name: 'Pro',
  price: 59900,
  currency: 'INR',
  interval: 'month',
  description: 'For an active job search.',
  features: {
    compilations: 'unlimited',
    optimizations: 'unlimited',
    historyRetention: 365,
    prioritySupport: true,
    apiAccess: true,
    apiDailyLimit: 100,
  },
}

type Surface = { name: string; element: React.ReactElement }

const surfaces: Surface[] = [
  { name: 'analytics consent', element: React.createElement(AnalyticsConsentBanner) },
  { name: 'sign in', element: React.createElement(SignInForm) },
  { name: 'sign up', element: React.createElement(SignUpForm) },
  {
    name: 'tracker add application',
    element: React.createElement(AddApplicationModal, {
      onClose: () => {},
      onCreated: () => {},
    }),
  },
  {
    name: 'pricing plan card',
    element: React.createElement(PricingCard, { plan, onSelectPlan: () => {} }),
  },
]

async function audit(element: React.ReactElement) {
  const markup = renderToStaticMarkup(element)
  const dom = new JSDOM(
    `<!doctype html><html lang="en"><head><title>Latexy accessibility test</title></head><body><main>${markup}</main></body></html>`,
    { runScripts: 'outside-only', pretendToBeVisual: true },
  )
  dom.window.eval(axe.source)
  const results = await (dom.window as unknown as {
    axe: {
      run: (context: Document, options: Record<string, unknown>) => Promise<{
        violations: Array<{ id: string; impact: string | null; nodes: Array<{ target: string[] }> }>
      }>
    }
  }).axe.run(dom.window.document, {
    runOnly: { type: 'tag', values: ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'] },
    rules: {
      // jsdom cannot resolve painted colors, so contrast is verified in the
      // browser audit rather than this structural regression.
      'color-contrast': { enabled: false },
    },
  })
  dom.window.close()
  return results.violations.filter(
    (violation) => violation.impact === 'critical' || violation.impact === 'serious',
  )
}

describe('axe-core regression for audited surfaces', () => {
  it.each(surfaces)('$name has no critical or serious WCAG violations', async ({ element }) => {
    const violations = await audit(element)
    expect(
      violations.map((violation) => ({
        id: violation.id,
        impact: violation.impact,
        targets: violation.nodes.map((node) => node.target.join(' ')),
      })),
    ).toEqual([])
  })
})
