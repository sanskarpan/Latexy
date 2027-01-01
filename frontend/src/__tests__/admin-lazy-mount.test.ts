// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { createElement, useEffect, type ComponentProps } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AdminLazyMount, { ADMIN_LAZY_ROOT_MARGIN } from '@/components/admin/AdminLazyMount'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

class FakeIntersectionObserver {
  static instances: FakeIntersectionObserver[] = []
  callback: IntersectionObserverCallback
  options?: IntersectionObserverInit
  observe = vi.fn()
  unobserve = vi.fn()
  disconnect = vi.fn()

  constructor(callback: IntersectionObserverCallback, options?: IntersectionObserverInit) {
    this.callback = callback
    this.options = options
    FakeIntersectionObserver.instances.push(this)
  }

  trigger(isIntersecting: boolean) {
    const target = document.createElement('div')
    this.callback(
      [
        {
          isIntersecting,
          intersectionRatio: isIntersecting ? 1 : 0,
          target,
        } as unknown as IntersectionObserverEntry,
      ],
      this as unknown as IntersectionObserver,
    )
  }
}

let loads = 0

function TestPanel({ name = 'panel' }: { name?: string }) {
  useEffect(() => {
    loads += 1
  }, [])
  return createElement('div', { 'data-testid': name }, `Loaded ${name}`)
}

function lazyElement(
  props: Omit<ComponentProps<typeof AdminLazyMount>, 'children'>,
  child = createElement(TestPanel),
) {
  return createElement(AdminLazyMount, props as ComponentProps<typeof AdminLazyMount>, child)
}

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  loads = 0
  FakeIntersectionObserver.instances = []
  vi.stubGlobal('IntersectionObserver', FakeIntersectionObserver)
  window.history.replaceState(null, '', '/')
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  window.history.replaceState(null, '', '/')
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('AdminLazyMount viewport gating', () => {
  it('does not mount children before intersection and mounts once after entering view', async () => {
    await act(async () => {
      root.render(
        lazyElement({
          sectionIds: ['panel-section'],
          label: 'Loading panel when near view…',
        }),
      )
    })

    expect(loads).toBe(0)
    expect(container.querySelector('[data-testid="panel"]')).toBeNull()
    expect(container.querySelector('[data-admin-lazy="pending"]')).not.toBeNull()
    const placeholder = container.querySelector('[data-admin-lazy-placeholder]')
    expect(placeholder?.getAttribute('role')).toBe('status')
    expect(placeholder?.textContent).toContain('Loading panel when near view')
    expect(FakeIntersectionObserver.instances).toHaveLength(1)
    expect(FakeIntersectionObserver.instances[0].options?.rootMargin).toBe(ADMIN_LAZY_ROOT_MARGIN)
    expect(ADMIN_LAZY_ROOT_MARGIN).toBe('360px 0px')
    expect(FakeIntersectionObserver.instances[0].observe).toHaveBeenCalledTimes(1)

    const observer = FakeIntersectionObserver.instances[0]
    await act(async () => {
      observer.trigger(false)
    })
    expect(loads).toBe(0)

    await act(async () => {
      observer.trigger(true)
    })
    expect(loads).toBe(1)
    expect(container.querySelector('[data-testid="panel"]')).not.toBeNull()
    expect(container.querySelector('[data-admin-lazy="mounted"]')).not.toBeNull()
    expect(container.querySelector('[data-admin-lazy-placeholder]')).toBeNull()
    expect(observer.disconnect).toHaveBeenCalled()
  })

  it('never remounts or refetches when visibility toggles after mount', async () => {
    await act(async () => {
      root.render(lazyElement({ label: 'Loading panel' }))
    })
    const observer = FakeIntersectionObserver.instances[0]
    await act(async () => {
      observer.trigger(true)
    })
    expect(loads).toBe(1)

    await act(async () => {
      observer.trigger(false)
      observer.trigger(true)
    })
    expect(loads).toBe(1)
    expect(container.querySelector('[data-testid="panel"]')).not.toBeNull()
    expect(FakeIntersectionObserver.instances).toHaveLength(1)
  })

  it('eagerly mounts when IntersectionObserver is unavailable', async () => {
    vi.stubGlobal('IntersectionObserver', undefined)
    await act(async () => {
      root.render(lazyElement({ label: 'Loading panel' }))
    })
    expect(loads).toBe(1)
    expect(container.querySelector('[data-testid="panel"]')).not.toBeNull()
    expect(container.querySelector('[data-admin-lazy="mounted"]')).not.toBeNull()
    expect(FakeIntersectionObserver.instances).toHaveLength(0)
  })

  it('mounts immediately when the URL hash targets a contained section', async () => {
    window.history.replaceState(null, '', '/admin?tab=operations#admin-rate-limit-dashboard')
    await act(async () => {
      root.render(
        lazyElement({ sectionIds: ['admin-rate-limit-dashboard'], label: 'Loading panel' }),
      )
    })
    expect(loads).toBe(1)
    expect(container.querySelector('[data-testid="panel"]')).not.toBeNull()
    expect(FakeIntersectionObserver.instances).toHaveLength(0)
  })

  it('mounts when a later hashchange targets a contained section', async () => {
    await act(async () => {
      root.render(
        lazyElement({ sectionIds: ['admin-rate-limit-dashboard'], label: 'Loading panel' }),
      )
    })
    expect(loads).toBe(0)
    const observer = FakeIntersectionObserver.instances[0]

    await act(async () => {
      window.history.replaceState(null, '', '/admin?tab=operations#admin-rate-limit-dashboard')
      window.dispatchEvent(new HashChangeEvent('hashchange'))
    })
    expect(loads).toBe(1)
    expect(observer.disconnect).toHaveBeenCalled()
    expect(container.querySelector('[data-testid="panel"]')).not.toBeNull()
  })
})

describe('admin control-plane lazy panel wiring', () => {
  const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
  const page = read('../app/admin/page.tsx')
  const operations = read('../components/admin/AdminOperations.tsx')

  function wrappedByLazyMount(source: string, occurrence: string): boolean {
    const index = source.indexOf(occurrence)
    if (index === -1) return false
    const before = source.slice(0, index)
    return before.lastIndexOf('<AdminLazyMount') > before.lastIndexOf('</AdminLazyMount>')
  }

  it('wraps Operations-tab panels and lower Analytics panels', () => {
    expect(page).toContain("import AdminLazyMount from '@/components/admin/AdminLazyMount'")
    for (const occurrence of [
      '<AdminIncidentTimeline />',
      '<AdminPostHogCdp />',
      '<AdminProviderStatus />',
      '<AdminCredentialHealth />',
      '<AdminRateLimitDashboard />',
      '<AdminArtifactLifecycle />',
      '<AdminRetentionControls />',
      '<AdminSavedViews onApply={applySavedView} />',
      '<AdminOperations />',
      '<AdminActivityFeed />',
      '<AdminAtsScoreDistribution />',
      '<AdminHogQLQuery days={analyticsDays} />',
      '<AdminCompileErrors days={analyticsDays} />',
    ]) {
      expect(wrappedByLazyMount(page, occurrence), occurrence).toBe(true)
    }
  })

  it('keeps the primary Analytics panel and lazy mounts AdminOperations sections', () => {
    expect(wrappedByLazyMount(page, '<AdminAnalytics')).toBe(false)
    expect(operations).toContain("import AdminLazyMount from '@/components/admin/AdminLazyMount'")
    for (const occurrence of [
      '<AlertStrip refreshKey={refreshKey}',
      '<AttentionStrip refreshKey={refreshKey} />',
      '<AdminStuckJobs refreshKey={refreshKey} />',
      '<QueueStrip refreshKey={refreshKey} />',
      '<AdminDeadLetters refreshKey={refreshKey} />',
      '<AdminProviderStatus refreshKey={refreshKey} />',
      '<AdminOperationsHealth refreshKey={refreshKey} />',
    ]) {
      expect(wrappedByLazyMount(operations, occurrence), occurrence).toBe(true)
    }
  })
})
