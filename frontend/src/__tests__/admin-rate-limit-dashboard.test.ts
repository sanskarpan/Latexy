import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin rate-limit operations dashboard', () => {
  const page = read('../app/admin/page.tsx')
  const component = read('../components/admin/AdminRateLimitDashboard.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('mounts in the Operations tab and exposes the admin API client methods', () => {
    expect(page).toContain(
      "import AdminRateLimitDashboard from '@/components/admin/AdminRateLimitDashboard'",
    )
    expect(page).toContain("tab === 'operations'")
    expect(page).toContain('<AdminRateLimitDashboard />')
    expect(component).toContain('admin-rate-limit-dashboard')
    expect(component).toContain('Rate-limit operations')
    expect(apiClient).toContain('AdminRateLimitDashboardResponse')
    expect(apiClient).toContain('AdminRateLimitReviewList')
    expect(apiClient).toContain('AdminRateLimitReviewInput')
    expect(apiClient).toContain('getAdminRateLimits')
    expect(apiClient).toContain('getAdminRateLimitReviews')
    expect(apiClient).toContain('createAdminRateLimitReview')
    expect(apiClient).toContain('/admin/operations/rate-limits')
    expect(apiClient).toContain('/admin/operations/rate-limits/reviews')
  })

  it('shows explicit unavailable / fail-open state without zero-filled metrics', () => {
    expect(component).toContain("data?.status === 'unavailable'")
    expect(component).toContain('data?.fail_open === true')
    expect(component).toContain('Rate-limit metrics unavailable — limiter is fail-open')
    expect(component).toContain('withheld and are not zero-filled')
    expect(component).toContain('Observed BYOK metrics are unavailable and are not zero-filled.')
    expect(component).toContain('!isUnavailable && totals')
    expect(component).toContain('data.byok.observed_available')
    expect(component).toContain('Recent request IDs unavailable.')
  })

  it('renders route/bucket aggregation, hashed top clients, BYOK and recent request IDs', () => {
    expect(component).toContain('429 rate by route / bucket')
    expect(component).toContain('data.by_route.map')
    expect(component).toContain('row.route_bucket')
    expect(component).toContain('row.rate_429')
    expect(component).toContain('Top hashed client ids')
    expect(component).toContain('SHA-256 truncated to 12 hex characters')
    expect(component).toContain('row.client_hash')
    expect(component).toContain('data.suppression.applied')
    expect(component).toContain('minimum cohort size')
    expect(component).toContain('data.byok.configured')
    expect(component).toContain('data.byok.observed')
    expect(component).toContain('BYOK operation limits')
    expect(component).toContain('Recent 429 request IDs')
    expect(component).toContain('data.recent_429.map')
    expect(component).toContain('entry.log_url')
    expect(component).toContain('data.log_links.available')
    expect(component).toContain('No log URL is')
    expect(component).toContain('rel="noreferrer"')
  })

  it('requires reason and confirmation for advisory review decisions and shows history', () => {
    expect(component).toContain('Review suspected false positives')
    expect(component).toContain('Advisory review only')
    expect(component).toContain('apiClient.createAdminRateLimitReview')
    expect(component).toContain('client_hash: cleanedHash')
    expect(component).toContain('route_bucket: routeBucket')
    expect(component).toContain('confirm: true')
    expect(component).toContain('value={reason}')
    expect(component).toContain('minLength={3}')
    expect(component).toContain('maxLength={500}')
    expect(component).toContain('type="checkbox"')
    expect(component).toContain('advisory only and does not change rate limits')
    expect(component).toContain("value=\"false_positive\"")
    expect(component).toContain("value=\"expected\"")
    expect(component).toContain('Review decision history')
    expect(component).toContain('reviews.items.map')
    expect(component).toContain('limiter counters and allowlists were not changed')
  })

  it('documents privacy boundaries and never renders raw identifiers', () => {
    expect(component).toContain('Privacy &amp; safety notes')
    expect(component).toContain('Raw IP addresses, tokens and user agents are never stored')
    expect(component).toContain('fixed allowlist')
    expect(component).toContain('append-only admin audit log')
    for (const forbidden of [
      'ip_address',
      'user_agent',
      'client_ip',
      'raw_ip',
      'Authorization',
      'localStorage',
      'document.cookie',
    ]) {
      expect(component).not.toContain(forbidden)
    }
    expect(component).toContain('client_hash')
    expect(component).toContain('route_bucket')
  })
})
