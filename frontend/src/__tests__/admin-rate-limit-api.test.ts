import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/lib/api-client'

const fetchMock = vi.fn<typeof fetch>()
let responseBody: unknown = {}

beforeEach(() => {
  responseBody = {}
  fetchMock.mockReset()
  fetchMock.mockImplementation(async () => {
    return new Response(JSON.stringify(responseBody), {
      status: 200,
      headers: { 'content-type': 'application/json' },
    })
  })
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function requested(): { url: URL; init: RequestInit | undefined } {
  expect(fetchMock).toHaveBeenCalledTimes(1)
  const call = fetchMock.mock.calls[0]
  return { url: new URL(String(call?.[0])), init: call?.[1] }
}

describe('admin rate-limit API client contract', () => {
  it('requests the dashboard window and forwards an abort signal', async () => {
    responseBody = { status: 'ok' }
    const controller = new AbortController()
    await apiClient.getAdminRateLimits('hour', { signal: controller.signal })

    const { url, init } = requested()
    expect(url.pathname).toBe('/admin/operations/rate-limits')
    expect(url.searchParams.get('window')).toBe('hour')
    expect(init?.signal).toBe(controller.signal)
  })

  it('requests paginated review history with encoded query parameters', async () => {
    responseBody = { items: [], total: 0 }
    await apiClient.getAdminRateLimitReviews({ limit: 25, offset: 50 })

    const { url } = requested()
    expect(url.pathname).toBe('/admin/operations/rate-limits/reviews')
    expect(url.searchParams.get('limit')).toBe('25')
    expect(url.searchParams.get('offset')).toBe('50')

    fetchMock.mockClear()
    await apiClient.getAdminRateLimitReviews()
    const plain = requested()
    expect(plain.url.pathname).toBe('/admin/operations/rate-limits/reviews')
    expect(plain.url.search).toBe('')
  })

  it('creates a review with a POST JSON body including bucket_start', async () => {
    responseBody = { id: 'audit-1', decision: 'false_positive' }
    const body = {
      client_hash: '0123456789ab',
      route_bucket: 'default:compile',
      window: 'minute' as const,
      bucket_start: '2026-12-30T04:00:00.000000+00:00',
      decision: 'false_positive' as const,
      reason: 'Shared office NAT false positive',
      confirm: true,
    }
    await apiClient.createAdminRateLimitReview(body)

    const { url, init } = requested()
    expect(url.pathname).toBe('/admin/operations/rate-limits/reviews')
    expect(init?.method).toBe('POST')
    expect(JSON.parse(String(init?.body))).toEqual(body)
  })
})
