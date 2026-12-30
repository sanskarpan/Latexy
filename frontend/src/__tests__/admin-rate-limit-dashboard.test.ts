// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type {
  AdminRateLimitDashboardResponse,
  AdminRateLimitReview,
  AdminRateLimitReviewList,
} from '@/lib/api-client'

const api = vi.hoisted(() => ({
  getAdminRateLimits: vi.fn(),
  getAdminRateLimitReviews: vi.fn(),
  createAdminRateLimitReview: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminRateLimitDashboard from '@/components/admin/AdminRateLimitDashboard'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const BUCKET_START = '2026-12-30T04:00:00.000000+00:00'
const SAFE_REQUEST_ID = '22222222-2222-4222-8222-222222222222'
const CLIENT_HASH = '0123456789ab'

function dashboardPayload(
  overrides: Partial<AdminRateLimitDashboardResponse> = {},
): AdminRateLimitDashboardResponse {
  return {
    generated_at: '2026-12-30T04:00:15Z',
    window: 'minute',
    window_seconds: 60,
    bucket_start: BUCKET_START,
    bucket_end: '2026-12-30T04:01:00Z',
    status: 'ok',
    fail_open: false,
    degraded: false,
    degrade_reason: null,
    detail: null,
    partial: false,
    gap: { detected: false, reason: null, detail: null },
    freshness: {
      available: true,
      bucket_start: BUCKET_START,
      bucket_end: '2026-12-30T04:01:00Z',
      age_seconds: 15,
      ttl_seconds: 120,
      generated_at: '2026-12-30T04:00:15Z',
    },
    totals: {
      allowed: 90,
      blocked: 10,
      total: 100,
      rate_429: 0.1,
      http: { allowed: 89, blocked: 10 },
      byok: { allowed: 1, blocked: 0 },
    },
    by_route: [
      {
        route_bucket: 'default:compile',
        category: 'http',
        allowed: 90,
        blocked: 10,
        total: 100,
        rate_429: 0.1,
      },
    ],
    top_clients: [{ client_hash: CLIENT_HASH, blocked: 10, allowed: 0, total: 10 }],
    byok: {
      configured: {
        validate: { calls: 10, window_seconds: 300, route_bucket: 'byok:validate' },
      },
      observed: {
        validate: { allowed: 1, blocked: 0, total: 1, rate_429: 0 },
      },
      observed_available: true,
    },
    recent_429: [
      {
        request_id: SAFE_REQUEST_ID,
        log_url: `https://logs.example.com/search?request_id=${SAFE_REQUEST_ID}`,
      },
    ],
    log_links: { available: true, configured: true, detail: null },
    allowed_route_buckets: ['default:compile', 'default:ai'],
    suppression: {
      applied: false,
      reason: null,
      minimum_cohort_size: 5,
      distinct_clients: 12,
      visible_clients: 1,
      max_top_clients: 10,
    },
    privacy: {},
    notes: [],
    ...overrides,
  }
}

function reviewPayload(overrides: Partial<AdminRateLimitReview> = {}): AdminRateLimitReview {
  return {
    id: 'audit-1',
    action: 'rate_limit.review',
    target_type: 'rate_limit_client',
    target_id: CLIENT_HASH,
    client_hash: CLIENT_HASH,
    actor_user_id: 'admin-1234567890',
    decision: 'false_positive',
    route_bucket: 'default:compile',
    window: 'minute',
    bucket_start: BUCKET_START,
    observed: true,
    observed_client: true,
    observed_route: true,
    observation: 'observed',
    reason: 'Shared office NAT false positive',
    request_id: SAFE_REQUEST_ID,
    advisory_only: true,
    limiter_mutated: false,
    created_at: '2026-12-30T04:00:20Z',
    ...overrides,
  }
}

function reviewsPayload(
  items: AdminRateLimitReview[] = [],
): AdminRateLimitReviewList {
  return {
    items,
    total: items.length,
    limit: 25,
    offset: 0,
    has_more: false,
    action: 'rate_limit.review',
    advisory_only: true,
    notes: [],
  }
}

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  api.getAdminRateLimits.mockResolvedValue(dashboardPayload())
  api.getAdminRateLimitReviews.mockResolvedValue(reviewsPayload())
  api.createAdminRateLimitReview.mockResolvedValue(reviewPayload())
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.clearAllMocks()
})

async function flush() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
  })
}

async function mount() {
  await act(async () => {
    root.render(createElement(AdminRateLimitDashboard))
  })
  await flush()
}

function byText<T extends Element>(selector: string, text: string): T {
  const found = Array.from(container.querySelectorAll<T>(selector)).find((node) =>
    node.textContent?.includes(text),
  )
  if (!found) throw new Error(`Could not find ${selector} containing ${text}`)
  return found
}

function setInputValue(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(
    window.HTMLInputElement.prototype,
    'value',
  )?.set
  setter?.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

async function click(element: HTMLElement) {
  await act(async () => {
    element.click()
  })
  await flush()
}

describe('AdminRateLimitDashboard component behavior', () => {
  it('renders ok metrics, API-supplied route options, and safe log links', async () => {
    await mount()

    expect(api.getAdminRateLimits).toHaveBeenCalledWith(
      'minute',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    expect(api.getAdminRateLimitReviews).toHaveBeenCalledWith(
      { limit: 25 },
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    const text = container.textContent ?? ''
    expect(text).toContain('Rate-limit operations')
    expect(text).toContain('429 rate by route / bucket')
    expect(text).toContain('default:compile')
    expect(text).toContain('Allowed')
    expect(text).toContain('90')
    expect(text).toContain('429 blocked')
    expect(text).toContain('10')
    expect(text).toContain(CLIENT_HASH)
    expect(text).toContain('BYOK operation limits')
    expect(text).toContain('Validate key')
    expect(text).toContain(SAFE_REQUEST_ID)
    expect(text).toContain('HMAC-SHA256')

    const routeSelect = container.querySelector(
      'select[aria-label="Route bucket under review"]',
    ) as HTMLSelectElement
    expect(Array.from(routeSelect.options).map((option) => option.value)).toEqual([
      'default:compile',
      'default:ai',
    ])

    const links = Array.from(container.querySelectorAll('a'))
    expect(links).toHaveLength(1)
    expect(links[0].getAttribute('href')).toBe(
      `https://logs.example.com/search?request_id=${SAFE_REQUEST_ID}`,
    )
    expect(links[0].getAttribute('rel')).toBe('noopener noreferrer')
    expect(links[0].getAttribute('target')).toBe('_blank')
  })

  it('renders unavailable/fail-open state explicitly without zero-filling', async () => {
    api.getAdminRateLimits.mockResolvedValue(
      dashboardPayload({
        status: 'unavailable',
        fail_open: true,
        degraded: true,
        degrade_reason: 'limiter_fail_open:ConnectionError',
        detail:
          'Rate-limit metrics are unavailable; rate limiting remains fail-open. Counts are omitted rather than zero-filled.',
        totals: null,
        by_route: [],
        top_clients: [],
        byok: {
          configured: {
            validate: { calls: 10, window_seconds: 300, route_bucket: 'byok:validate' },
          },
          observed: null,
          observed_available: false,
        },
        recent_429: [],
      }),
    )

    await mount()

    const text = container.textContent ?? ''
    expect(text).toContain('unavailable · fail-open')
    expect(text).toContain('Rate-limit metrics unavailable — limiter is fail-open')
    expect(text).toContain('withheld and are not zero-filled')
    expect(text).toContain('limiter_fail_open:ConnectionError')
    expect(text).not.toContain('429 rate by route / bucket')
    expect(text).not.toContain('Validate key')
    expect(text).not.toContain('Recent 429 request IDs')
  })

  it('renders partial gap windows with an explicit warning but keeps counts', async () => {
    api.getAdminRateLimits.mockResolvedValue(
      dashboardPayload({
        status: 'partial',
        partial: true,
        degraded: true,
        degrade_reason: 'write_timeout',
        detail:
          'Partial rate-limit metrics: metric writes failed during part of this window, so counts may be incomplete.',
        gap: {
          detected: true,
          reason: 'write_timeout',
          detail:
            'Partial rate-limit metrics: metric writes failed during part of this window, so counts may be incomplete.',
        },
      }),
    )

    await mount()

    const text = container.textContent ?? ''
    expect(text).toContain('partial · metrics gap')
    expect(text).toContain('Rate-limit metrics partial — counts may be incomplete')
    expect(text).toContain('gap: write_timeout')
    expect(text).toContain('429 rate by route / bucket')
    expect(text).toContain('90')
  })

  it('suppresses top offender rows for small cohorts', async () => {
    api.getAdminRateLimits.mockResolvedValue(
      dashboardPayload({
        suppression: {
          applied: true,
          reason: 'client_cohort_below_minimum',
          minimum_cohort_size: 5,
          distinct_clients: 3,
          visible_clients: 0,
          max_top_clients: 10,
        },
      }),
    )

    await mount()

    const text = container.textContent ?? ''
    expect(text).toContain('Top clients suppressed: 3 distinct client(s)')
    expect(text).toContain('minimum cohort size 5')
    expect(text).not.toContain(CLIENT_HASH)
  })

  it('only renders http(s) log links without userinfo as safe anchors', async () => {
    api.getAdminRateLimits.mockResolvedValue(
      dashboardPayload({
        recent_429: [
          {
            request_id: SAFE_REQUEST_ID,
            log_url: `https://logs.example.com/search?request_id=${SAFE_REQUEST_ID}`,
          },
          {
            request_id: '33333333-3333-4333-8333-333333333333',
            log_url: 'javascript:alert(1)',
          },
          {
            request_id: '44444444-4444-4444-8444-444444444444',
            log_url: 'https://user:pass@logs.example.com/search?request_id=x',
          },
        ],
      }),
    )

    await mount()

    const links = Array.from(container.querySelectorAll('a'))
    expect(links).toHaveLength(1)
    expect(links[0].getAttribute('href')).toContain(SAFE_REQUEST_ID)
    expect(container.textContent).toContain('log link unavailable')
    expect(container.innerHTML).not.toContain('javascript:alert')
    expect(container.innerHTML).not.toContain('user:pass')
  })

  it('validates and submits an advisory review with bucket_start, then reloads history', async () => {
    await mount()
    const initialCallCount = api.getAdminRateLimitReviews.mock.calls.length

    // Missing confirmation is rejected client-side without an API call.
    setInputValue(
      container.querySelector('input[aria-label="Hashed client id"]') as HTMLInputElement,
      CLIENT_HASH,
    )
    setInputValue(
      container.querySelector(
        'input[aria-label="Reason for the rate-limit review decision"]',
      ) as HTMLInputElement,
      'Shared office NAT false positive',
    )
    await click(byText<HTMLButtonElement>('button', 'Record review decision'))
    expect(container.textContent).toContain('Tick the confirmation box')
    expect(api.createAdminRateLimitReview).not.toHaveBeenCalled()

    const checkbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement
    await click(checkbox)
    await click(byText<HTMLButtonElement>('button', 'Record review decision'))

    expect(api.createAdminRateLimitReview).toHaveBeenCalledWith({
      client_hash: CLIENT_HASH,
      route_bucket: 'default:compile',
      window: 'minute',
      bucket_start: BUCKET_START,
      decision: 'false_positive',
      reason: 'Shared office NAT false positive',
      confirm: true,
    })
    const text = container.textContent ?? ''
    expect(text).toContain('Review recorded as suspected false positive')
    expect(text).toContain('limiter counters and allowlists were not changed')
    expect(api.getAdminRateLimitReviews.mock.calls.length).toBeGreaterThan(initialCallCount)
  })

  it('shows review submission errors without losing the form state', async () => {
    api.createAdminRateLimitReview.mockRejectedValue(
      new Error('HTTP 422: reason must not contain IP addresses'),
    )
    await mount()
    setInputValue(
      container.querySelector('input[aria-label="Hashed client id"]') as HTMLInputElement,
      CLIENT_HASH,
    )
    setInputValue(
      container.querySelector(
        'input[aria-label="Reason for the rate-limit review decision"]',
      ) as HTMLInputElement,
      'Shared office NAT false positive',
    )
    const checkbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement
    await click(checkbox)
    await click(byText<HTMLButtonElement>('button', 'Record review decision'))

    expect(container.textContent).toContain('HTTP 422: reason must not contain IP addresses')
    expect(
      (container.querySelector('input[aria-label="Hashed client id"]') as HTMLInputElement)
        .value,
    ).toBe(CLIENT_HASH)
  })

  it('renders review history items with bucket_start and observed state', async () => {
    api.getAdminRateLimitReviews.mockResolvedValue(reviewsPayload([reviewPayload()]))
    await mount()

    const text = container.textContent ?? ''
    expect(text).toContain('Review decision history')
    expect(text).toContain('1 audited decision(s)')
    expect(text).toContain(CLIENT_HASH)
    expect(text).toContain('Shared office NAT false positive')
    expect(text).toContain('observed')
    expect(text).toContain(SAFE_REQUEST_ID)
  })

  it('ignores stale responses when switching windows and aborts prior requests', async () => {
    let resolveMinute: ((value: AdminRateLimitDashboardResponse) => void) | undefined
    let resolveHour: ((value: AdminRateLimitDashboardResponse) => void) | undefined
    const signals: AbortSignal[] = []
    api.getAdminRateLimits.mockImplementation(
      (window: 'minute' | 'hour', options?: { signal?: AbortSignal }) => {
        if (options?.signal) signals.push(options.signal)
        return new Promise<AdminRateLimitDashboardResponse>((resolve) => {
          if (window === 'minute') resolveMinute = resolve
          else resolveHour = resolve
        })
      },
    )

    await act(async () => {
      root.render(createElement(AdminRateLimitDashboard))
    })
    await flush()

    const windowSelect = container.querySelector(
      'select[aria-label="Rate-limit aggregation window"]',
    ) as HTMLSelectElement
    await act(async () => {
      windowSelect.value = 'hour'
      windowSelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()
    expect(signals[0].aborted).toBe(true)

    await act(async () => {
      resolveHour?.(
        dashboardPayload({
          window: 'hour',
          window_seconds: 3600,
          totals: {
            allowed: 5,
            blocked: 0,
            total: 5,
            rate_429: 0,
            http: { allowed: 5, blocked: 0 },
            byok: { allowed: 0, blocked: 0 },
          },
          by_route: [
            {
              route_bucket: 'default:ai',
              category: 'http',
              allowed: 5,
              blocked: 0,
              total: 5,
              rate_429: 0,
            },
          ],
          top_clients: [],
        }),
      )
    })
    await flush()
    expect(container.textContent).toContain('Hour bucket')
    expect(container.textContent).toContain('default:ai')

    // The stale minute response arrives after the hour response and must be ignored.
    await act(async () => {
      resolveMinute?.(
        dashboardPayload({
          by_route: [
            {
              route_bucket: 'default:compile',
              category: 'http',
              allowed: 987,
              blocked: 65,
              total: 1052,
              rate_429: 0.0618,
            },
          ],
          totals: {
            allowed: 987,
            blocked: 65,
            total: 1052,
            rate_429: 0.0618,
            http: { allowed: 987, blocked: 65 },
            byok: { allowed: 0, blocked: 0 },
          },
        }),
      )
    })
    await flush()
    expect(container.textContent).toContain('Hour bucket')
    expect(container.textContent).toContain('default:ai')
    expect(container.textContent).not.toContain('987')
  })

  it('clears previous-window data when a window switch fails', async () => {
    api.getAdminRateLimits.mockResolvedValueOnce(dashboardPayload())
    api.getAdminRateLimits.mockRejectedValueOnce(new Error('HTTP 500: metrics backend failed'))
    await mount()
    expect(container.textContent).toContain('90')

    const windowSelect = container.querySelector(
      'select[aria-label="Rate-limit aggregation window"]',
    ) as HTMLSelectElement
    await act(async () => {
      windowSelect.value = 'hour'
      windowSelect.dispatchEvent(new Event('change', { bubbles: true }))
    })
    await flush()

    const text = container.textContent ?? ''
    expect(text).toContain('HTTP 500: metrics backend failed')
    expect(text).not.toContain('429 rate by route / bucket')
    expect(text).not.toContain('Showing the last successful data.')
  })

  it('loads metrics and review history independently so one failure does not blank both', async () => {
    api.getAdminRateLimits.mockRejectedValue(new Error('HTTP 500: metrics failed'))
    api.getAdminRateLimitReviews.mockResolvedValue(reviewsPayload([reviewPayload()]))
    await mount()

    expect(container.textContent).toContain('HTTP 500: metrics failed')
    expect(container.textContent).toContain('Review decision history')
    expect(container.textContent).toContain('Shared office NAT false positive')
    expect(container.textContent).toContain('Rate-limit operations')
  })

  it('keeps metrics visible when review history loading fails', async () => {
    api.getAdminRateLimits.mockResolvedValue(dashboardPayload())
    api.getAdminRateLimitReviews.mockRejectedValue(new Error('HTTP 500: history failed'))
    await mount()

    const text = container.textContent ?? ''
    expect(text).toContain('HTTP 500: history failed')
    expect(text).toContain('429 rate by route / bucket')
    expect(text).toContain('90')
  })
})
