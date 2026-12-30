import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { JSDOM } from 'jsdom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ActivityAreaChart } from '@/components/analytics/MetricCharts'
import { apiClient, type AdminReleaseEvent } from '@/lib/api-client'
import {
  computeChartDomain,
  formatReleaseCorrelation,
  formatReleaseUtc,
  nearestPrecedingRelease,
  nearestPrecedingReleaseForDayBucket,
  releaseCommitUrl,
  releaseDayBucketEnd,
  releaseDisplayLabel,
  shortCommitSha,
} from '@/lib/analytics/releases'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

function release(overrides: Partial<AdminReleaseEvent> = {}): AdminReleaseEvent {
  return {
    id: 'release-1',
    commit_sha: 'a'.repeat(40),
    environment: 'production',
    deployed_at: '2026-12-20T10:15:30Z',
    release_label: 'v1.2.3',
    source: 'deploy_hook',
    idempotency_key: 'github:deploy-modal:1:1',
    recorded_at: '2026-12-20T10:15:31Z',
    ...overrides,
  }
}

afterEach(() => {
  apiClient.setAuthToken(null)
  vi.unstubAllGlobals()
})

describe('release marker helpers', () => {
  it('formats timestamps deterministically in UTC', () => {
    expect(formatReleaseUtc('2026-12-20T10:15:30Z')).toBe('2026-12-20 10:15:30 UTC')
    expect(formatReleaseUtc('2026-12-20T15:45:00+05:30')).toBe('2026-12-20 10:15:00 UTC')
    expect(formatReleaseUtc('2026-01-02T03:04:05-08:00')).toBe('2026-01-02 11:04:05 UTC')
    expect(formatReleaseUtc('not-a-date')).toBe('Invalid UTC time')
  })

  it('builds safe commit links only for valid lowercase SHAs', () => {
    const sha = '0123456789abcdef0123456789abcdef01234567'
    expect(shortCommitSha(sha)).toBe('0123456')
    expect(shortCommitSha(sha, 12)).toBe('0123456789ab')
    expect(releaseCommitUrl(sha)).toBe(`https://github.com/sanskarpan/Latexy/commit/${sha}`)
    expect(releaseCommitUrl('A'.repeat(40))).toBeNull()
    expect(releaseCommitUrl('not-a-sha')).toBeNull()
    expect(releaseDisplayLabel({ commit_sha: sha, release_label: ' production-0123456 ' })).toBe(
      'production-0123456',
    )
    expect(releaseDisplayLabel({ commit_sha: sha, release_label: null })).toBe('0123456')
  })

  it('finds the nearest preceding release and ignores future or invalid rows', () => {
    const events = [
      release({ id: 'old', deployed_at: '2026-12-18T10:00:00Z' }),
      release({ id: 'recent', deployed_at: '2026-12-20T10:00:00Z' }),
      release({ id: 'future', deployed_at: '2026-12-21T10:00:00Z' }),
      release({ id: 'invalid', deployed_at: 'not-a-date' }),
    ]
    expect(nearestPrecedingRelease(events, '2026-12-20T12:00:00Z')?.id).toBe('recent')
    expect(nearestPrecedingRelease(events, '2026-12-20T09:59:59Z')?.id).toBe('old')
    expect(nearestPrecedingRelease(events, '2026-12-18T09:00:00Z')).toBeNull()
    expect(nearestPrecedingRelease(events, 'not-a-date')).toBeNull()
    expect(nearestPrecedingRelease([], '2026-12-20T12:00:00Z')).toBeNull()
    expect(
      formatReleaseCorrelation({ deployed_at: '2026-12-20T10:00:00Z' }, '2026-12-20T12:30:00Z'),
    ).toBe('2.5h after deploy')
    expect(
      formatReleaseCorrelation({ deployed_at: '2026-12-20T10:00:00Z' }, '2026-12-23T10:00:00Z'),
    ).toBe('3.0d after deploy')
  })

  it('correlates daily buckets against the capped end of the UTC day', () => {
    const events = [
      release({ id: 'older', deployed_at: '2026-12-19T18:00:00Z' }),
      release({ id: 'same-day', deployed_at: '2026-12-20T10:00:00Z' }),
    ]
    expect(releaseDayBucketEnd('2026-12-20')?.toISOString()).toBe('2026-12-20T23:59:59.999Z')
    expect(
      releaseDayBucketEnd('2026-12-20', '2026-12-20T12:00:00Z')?.toISOString(),
    ).toBe('2026-12-20T12:00:00.000Z')
    expect(nearestPrecedingReleaseForDayBucket(events, '2026-12-20')?.id).toBe('same-day')
    expect(
      nearestPrecedingReleaseForDayBucket(events, '2026-12-20', '2026-12-20T12:00:00Z')?.id,
    ).toBe('same-day')
    expect(
      formatReleaseCorrelation(
        events[1],
        releaseDayBucketEnd('2026-12-20') ?? '2026-12-20',
      ),
    ).toBe('14h after deploy')
  })

  it('extends the chart domain to the full UTC window and markers after the last point', () => {
    const domain = computeChartDomain(
      [new Date('2026-12-01T00:00:00Z'), new Date('2026-12-03T00:00:00Z')],
      [{ deployed_at: '2026-12-06T12:00:00Z' }],
      { start: '2026-12-01T00:00:00Z', end: '2026-12-05T00:00:00Z' },
    )
    expect(domain?.start.toISOString()).toBe('2026-12-01T00:00:00.000Z')
    expect(domain?.end.toISOString()).toBe('2026-12-06T12:00:00.000Z')

    const windowOnly = computeChartDomain(
      [new Date('2026-12-01T00:00:00Z')],
      [],
      { start: '2026-12-01T00:00:00Z', end: '2026-12-08T00:00:00Z' },
    )
    expect(windowOnly?.end.toISOString()).toBe('2026-12-08T00:00:00.000Z')
    expect(computeChartDomain([], [], null)).toBeNull()
  })
})

describe('release marker API client', () => {
  it('loads /admin/releases for the selected range', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue({
        ok: true,
        status: 200,
        statusText: 'OK',
        headers: {},
        json: () => Promise.resolve({ days: 7, events: [], empty: true }),
        text: () => Promise.resolve('{}'),
      }),
    )
    const result = await apiClient.getAdminReleases(7)
    expect(result.days).toBe(7)
    const [url, init] = vi.mocked(fetch).mock.calls[0] as [string, RequestInit]
    expect(url).toContain('/admin/releases?days=7')
    expect((init.method ?? 'GET').toUpperCase()).toBe('GET')
  })
})

describe('activity chart release marker overlay', () => {
  it('renders accessible marker buttons outside the role=img SVG', () => {
    const sha = 'b'.repeat(40)
    const markup = renderToStaticMarkup(
      createElement(ActivityAreaChart, {
        data: [
          { date: '2026-12-01', value: 2 },
          { date: '2026-12-02', value: 3 },
        ],
        releases: [
          {
            id: 'marker-1',
            commit_sha: sha,
            release_label: 'v2.0.0',
            deployed_at: '2026-12-05T12:00:00Z',
          },
        ],
        windowStart: '2026-12-01T00:00:00Z',
        windowEnd: '2026-12-06T00:00:00Z',
      }),
    )
    const dom = new JSDOM(markup)
    const svg = dom.window.document.querySelector('svg')
    expect(svg?.getAttribute('role')).toBe('img')
    expect(svg?.getAttribute('aria-label')).toContain('1 release marker shown')
    expect(svg?.querySelector('button')).toBeNull()
    const buttons = dom.window.document.querySelectorAll('[data-release-markers] button')
    expect(buttons).toHaveLength(1)
    const button = buttons[0] as HTMLElement
    expect(button.getAttribute('aria-label')).toContain('v2.0.0')
    expect(button.getAttribute('aria-label')).toContain('2026-12-05 12:00:00 UTC')
    expect(button.getAttribute('aria-label')).toContain('bbbbbbb')
    expect(button.querySelector('.border-dashed')).not.toBeNull()
    const left = Number.parseFloat(button.style.left)
    expect(left).toBeGreaterThan(0)
    expect(left).toBeLessThanOrEqual(100)
  })

  it('keeps marker interaction, keyboard Escape, and explicit copy wired in source', () => {
    const charts = read('../components/analytics/MetricCharts.tsx')
    const analytics = read('../components/admin/AdminAnalytics.tsx')
    expect(charts).toContain('computeChartDomain')
    expect(charts).toContain('nearestPrecedingReleaseForDayBucket')
    expect(charts).toContain('releaseDayBucketEnd')
    expect(charts).toContain('scaleUtc')
    expect(charts).toContain('getUTCMonth')
    expect(charts).toContain('useId')
    expect(charts).toContain('w-6')
    expect(charts).toContain('height: `${height}px`')
    expect(charts).not.toContain('aspectRatio')
    expect(charts).toContain('data-release-markers')
    expect(charts).toContain('onFocus')
    expect(charts).toContain("event.key === 'Escape'")
    expect(charts).toContain('aria-describedby')
    expect(charts).toContain('role="tooltip"')
    expect(charts).toContain('border-dashed')
    expect(charts).toContain('pointer-events-auto absolute')

    expect(analytics).toContain('getAdminReleases')
    expect(analytics).toContain('Promise.allSettled')
    expect(analytics).toContain('aria-pressed={showReleases}')
    expect(analytics).toContain('Show releases')
    expect(analytics).toContain('Release markers could not be loaded')
    expect(analytics).toContain('No production deployment events were recorded')
    expect(analytics).toContain('releases={releaseEvents}')
    expect(analytics).toContain('windowStart={releaseData?.window.start ?? null}')
    expect(analytics).toContain('windowEnd={releaseData?.window.end ?? null}')
    expect(analytics).toContain('formatReleaseUtc')
    expect(analytics).toContain('releaseCommitUrl')
    expect(analytics).toContain('nearestPrecedingReleaseForDayBucket')
    expect(analytics).toContain('releaseDayBucketEnd')
    expect(analytics).toContain('nearestReleaseForLatest')
    expect(analytics).toContain('No recorded release precedes the latest metric point')
  })
})
