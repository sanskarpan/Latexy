import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'

import { describe, expect, test } from 'vitest'

const MANAGER_SOURCE = readFileSync(
  fileURLToPath(new URL('../components/billing/SubscriptionManager.tsx', import.meta.url)),
  'utf8',
)
const BILLING_PAGE_SOURCE = readFileSync(
  fileURLToPath(new URL('../app/billing/page.tsx', import.meta.url)),
  'utf8',
)

describe('end-of-cycle subscription cancellation', () => {
  test('scheduled cancellation is presented as continued paid access', () => {
    expect(MANAGER_SOURCE).toContain("subscription.status === 'cancel_scheduled'")
    expect(MANAGER_SOURCE).toContain(
      "cancellationScheduled || ['past_due', 'on_hold'].includes(subscription.status) ? 'Access until' : 'Renews on'",
    )
    expect(MANAGER_SOURCE).toContain("'Cancellation scheduled'")
  })

  test('an active trial never renders as a renewal', () => {
    expect(MANAGER_SOURCE).toContain('const trialActive = Boolean(subscription.trial?.active)')
    expect(MANAGER_SOURCE).toContain('Trial ends on')
    expect(MANAGER_SOURCE).toContain("trialActive ? 'Trial'")
  })

  test('trial dates come from trial fields and expired trials are not renewals', () => {
    expect(MANAGER_SOURCE).toContain(
      'const trialEndsAt = subscription.trial?.endsAt ?? subscription.currentPeriodEnd',
    )
    expect(MANAGER_SOURCE).toContain(
      '`Trial ends on ${new Date(trialEndsAt).toLocaleDateString()}`',
    )
    expect(MANAGER_SOURCE).toContain(
      'Your trial ended on {new Date(subscription.trial.endsAt).toLocaleDateString()}.',
    )
    expect(MANAGER_SOURCE).toContain('subscription?.trial?.conversionPrompt.visible')
  })

  test('scheduled subscriptions cannot submit another cancel or plan change', () => {
    expect(MANAGER_SOURCE).toContain('!billingStatus?.available || cancellationScheduled')
    expect(MANAGER_SOURCE).toContain("subscription.status === 'active' && subscription.subscriptionId")
  })

  test('one-time weekly passes show automatic access end without a cancel flow', () => {
    expect(MANAGER_SOURCE).toContain("subscription.planId === 'weekly'")
    expect(MANAGER_SOURCE).toContain('Access until')
    expect(MANAGER_SOURCE).toContain('does not auto-renew')
    expect(MANAGER_SOURCE).toContain('!oneTimeAccess')
    expect(BILLING_PAGE_SOURCE).not.toContain('currentSubscription?.subscriptionId &&')
    expect(BILLING_PAGE_SOURCE).toContain('currentIsOneTimePass')
    expect(BILLING_PAGE_SOURCE).toContain('does not auto-renew')
  })

  test('pausing new sales cannot disable the cancellation button', () => {
    expect(MANAGER_SOURCE).toContain('disabled={isCancelling || !dodoBackendReady}')
    expect(MANAGER_SOURCE).not.toContain('disabled={isCancelling || !billingStatus?.available}')
  })

  test('the Free action does not claim an immediate downgrade', () => {
    expect(BILLING_PAGE_SOURCE).toContain('Your paid access continues until then.')
    expect(BILLING_PAGE_SOURCE).toContain(
      "result.message || 'Cancellation scheduled for the end of the billing cycle.'",
    )
    expect(BILLING_PAGE_SOURCE).not.toContain("toast.success('Downgraded to the Free plan.')")
  })
})
