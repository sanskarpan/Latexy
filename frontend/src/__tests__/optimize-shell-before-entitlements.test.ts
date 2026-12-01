import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const state = vi.hoisted(() => ({
  grants: new Set<string>(),
  pathname: '/workspace/resume-1/optimize',
  loading: true,
  error: null as string | null,
}))

vi.mock('@/contexts/EntitlementsContext', () => ({
  useEntitlements: () => ({
    can: (key: string) => state.grants.has(key),
    loading: state.loading,
    error: state.error,
    refresh: vi.fn(),
  }),
}))
vi.mock('next/navigation', () => ({ usePathname: () => state.pathname }))
vi.mock('@/lib/auth-client', () => ({ useSession: () => ({ data: null, refetch: vi.fn() }) }))
vi.mock('next/link', () => ({ default: (props: React.ComponentProps<'a'>) => React.createElement('a', props) }))

import CapabilityRouteBoundary from '@/components/CapabilityRouteBoundary'
import { capabilityForRoute, capabilityRouteFor } from '@/lib/capability-ui-policy'

const render = () => renderToStaticMarkup(
  React.createElement(CapabilityRouteBoundary, null, React.createElement('button', null, 'Optimize editor shell')),
)

beforeEach(() => {
  state.grants = new Set()
  state.pathname = '/workspace/resume-1/optimize'
  state.loading = true
  state.error = null
})

describe('optimize route renders while availability is unresolved', () => {
  it('opts only the optimize workspace into a non-blocking shell', () => {
    expect(capabilityForRoute('/workspace/resume-1/optimize')).toBe('d01')
    expect(capabilityRouteFor('/workspace/resume-1/optimize')?.shellWhileLoading).toBe(true)
    expect(capabilityRouteFor('/workspace/merge')?.shellWhileLoading).toBeUndefined()
    expect(capabilityRouteFor('/workspace/resume-1/edit')).toBeNull()
  })

  it('shows the editor shell and a non-blocking status instead of a blank gate', () => {
    const markup = render()
    expect(markup).toContain('Optimize editor shell')
    expect(markup).toContain('Checking feature availability in the background')
    expect(markup).not.toContain('Feature unavailable')
  })

  it('keeps the shell and offers Retry/Back when the check fails', () => {
    state.loading = false
    state.error = 'Feature availability check timed out'
    const markup = render()
    expect(markup).toContain('Optimize editor shell')
    expect(markup).toContain('Feature availability could not be verified')
    expect(markup).toContain('Retry')
    expect(markup).toContain('href="/workspace/resume-1/edit"')
    expect(markup).not.toContain('Feature unavailable')
  })

  it('still replaces the page with the plan state once resolution denies the feature', () => {
    state.loading = false
    const markup = render()
    expect(markup).not.toContain('Optimize editor shell')
    expect(markup).toContain('Feature unavailable')
  })

  it('restores the shell when the grant resolves', () => {
    state.loading = false
    state.grants.add('d01')
    const markup = render()
    expect(markup).toContain('Optimize editor shell')
    expect(markup).not.toContain('Feature unavailable')
    expect(markup).not.toContain('Checking feature availability')
  })

  it('does not relax the blocking gate on other tool routes', () => {
    state.pathname = '/workspace/merge'
    state.grants = new Set()
    expect(render()).not.toContain('Optimize editor shell')
    state.grants.add('b13')
    expect(render()).toContain('Optimize editor shell')
  })
})
