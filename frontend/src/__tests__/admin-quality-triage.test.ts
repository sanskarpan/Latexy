import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import AdminQualityTriage from '@/components/admin/AdminQualityTriage'
import type { ReplayLinkConfig } from '@/lib/analytics/replay-links'

const config: ReplayLinkConfig = { projectId: '756020', days: 30 }

describe('admin quality triage surface', () => {
  it('renders missing telemetry explicitly and never zero-fills it', () => {
    const html = renderToStaticMarkup(
      createElement(AdminQualityTriage, { configOverride: null }),
    )
    expect(html).toContain('Quality triage')
    expect(html).toContain('Missing telemetry')
    expect(html).toContain('not the same as zero errors')
    expect(html).toContain('JavaScript errors')
    expect(html).toContain('Rage clicks')
    expect(html).toContain('Dead clicks')
    expect(html).not.toContain('0 errors')
    expect(html).not.toContain('0 dead clicks')
    expect(html).not.toContain('https://us.posthog.com/project/756020')
  })

  it('renders filtered trends and replay links when PostHog is configured', () => {
    const html = renderToStaticMarkup(
      createElement(AdminQualityTriage, {
        configOverride: config,
        releaseOverride: 'v1.2.3',
      }),
    )
    expect(html).toContain('PostHog telemetry linked')
    expect(html).toContain('Release v1.2.3')
    expect(html).toContain('https://us.posthog.com/project/756020/insights/new')
    expect(html).toContain('https://us.posthog.com/project/756020/replay/home')
    expect(html).toContain('error-tracking')
    expect(html).toContain('$exception')
    expect(html).toContain('$rageclick')
    expect(html).toContain('$dead_click')
    expect(html).toContain('No per-user rows')
    expect(html).toContain('suppressed')
    expect(html).not.toContain('/workspace/')
    expect(html).not.toContain('/r/')
  })
})
