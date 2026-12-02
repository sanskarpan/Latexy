'use client'

import Link from 'next/link'
import { writeAnalyticsConsent } from '@/lib/analytics/posthog'

/**
 * Analytics consent prompt.
 *
 * This is intentionally rendered in normal document flow (not `fixed`) so it
 * reserves its own vertical space instead of covering interactive controls on
 * sign-in, pricing and admin pages. Keep it compact on small screens: the
 * decision buttons must remain visible without scrolling.
 */
export default function AnalyticsConsentBanner() {
  const choose = (value: 'granted' | 'denied') => {
    writeAnalyticsConsent(value, 'banner')
  }

  return (
    <section
      role="region"
      aria-label="Analytics consent"
      aria-describedby="analytics-consent-detail"
      className="relative border-b border-line bg-surface"
    >
      <div className="mx-auto flex max-w-6xl flex-col gap-3 px-4 py-3 sm:flex-row sm:items-start sm:justify-between sm:gap-6 sm:px-6 sm:py-4">
        <div className="min-w-0">
          <p className="text-sm font-semibold text-fg">Help us improve Latexy</p>
          <p id="analytics-consent-detail" className="mt-1 text-xs leading-relaxed text-fg-2">
            With your permission we use optional browser analytics and masked session replay to
            understand how the product is used and to fix problems. Text and form inputs are
            masked, and resume editing and public document pages are excluded from replay.
          </p>
          <p className="mt-1 text-xs text-fg-3">
            Read the{' '}
            <Link href="/privacy" className="underline underline-offset-2 hover:text-fg">
              privacy policy
            </Link>
            . You can change this choice later from &ldquo;Privacy choices&rdquo; in the footer.
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2 sm:justify-end">
          <button
            type="button"
            onClick={() => choose('denied')}
            className="min-h-[44px] rounded-[var(--radius-md)] border border-line px-3 py-2 text-xs font-semibold text-fg-2 transition hover:bg-surface-2 hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg"
          >
            Essential only
          </button>
          <button
            type="button"
            onClick={() => choose('granted')}
            className="min-h-[44px] rounded-[var(--radius-md)] bg-accent px-3 py-2 text-xs font-semibold text-accent-fg transition hover:brightness-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg"
          >
            Allow analytics
          </button>
        </div>
      </div>
    </section>
  )
}
