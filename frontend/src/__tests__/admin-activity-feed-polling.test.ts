// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getAdminActivityFeed: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminActivityFeed from '@/components/admin/AdminActivityFeed'
import { ACTIVITY_POLL_MS } from '@/lib/admin-activity'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

class FakeIntersectionObserver {
  static instances: FakeIntersectionObserver[] = []
  callback: IntersectionObserverCallback
  observe = vi.fn()
  unobserve = vi.fn()
  disconnect = vi.fn()

  constructor(callback: IntersectionObserverCallback) {
    this.callback = callback
    FakeIntersectionObserver.instances.push(this)
  }

  trigger(isIntersecting: boolean) {
    this.callback(
      [
        {
          isIntersecting,
          intersectionRatio: isIntersecting ? 1 : 0,
          target: document.createElement('section'),
        } as unknown as IntersectionObserverEntry,
      ],
      this as unknown as IntersectionObserver,
    )
  }
}

const feedResponse = {
  items: [],
  next_cursor: null,
  has_more: false,
  mode: 'live' as const,
  degraded: false,
  detail: null,
  generated_at: '2026-12-30T00:00:00Z',
}

let container: HTMLDivElement
let root: Root
let visibility: DocumentVisibilityState

async function flush() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()
  })
}

async function setVisibility(next: DocumentVisibilityState) {
  visibility = next
  await act(async () => {
    document.dispatchEvent(new Event('visibilitychange'))
  })
  await flush()
}

beforeEach(() => {
  vi.useFakeTimers()
  api.getAdminActivityFeed.mockReset()
  api.getAdminActivityFeed.mockResolvedValue(feedResponse)
  FakeIntersectionObserver.instances = []
  visibility = 'visible'
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    get: () => visibility,
  })
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  delete (document as unknown as { visibilityState?: DocumentVisibilityState }).visibilityState
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('AdminActivityFeed polling visibility', () => {
  it('polls once immediately and keeps the 15s cadence while visible', async () => {
    vi.stubGlobal('IntersectionObserver', undefined)
    await act(async () => {
      root.render(createElement(AdminActivityFeed))
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(1)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(2)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(3)
  })

  it('does not request or keep an interval firing while the document is hidden', async () => {
    vi.stubGlobal('IntersectionObserver', undefined)
    visibility = 'hidden'
    await act(async () => {
      root.render(createElement(AdminActivityFeed))
    })
    await flush()
    expect(api.getAdminActivityFeed).not.toHaveBeenCalled()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS * 3)
    })
    await flush()
    expect(api.getAdminActivityFeed).not.toHaveBeenCalled()

    await setVisibility('visible')
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(1)
    expect(container.querySelector('[data-admin-activity-active="true"]')).not.toBeNull()

    await setVisibility('hidden')
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS * 2)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(1)

    await setVisibility('visible')
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(2)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(3)
  })

  it('waits for viewport intersection before polling and pauses when scrolled away', async () => {
    vi.stubGlobal('IntersectionObserver', FakeIntersectionObserver)
    await act(async () => {
      root.render(createElement(AdminActivityFeed))
    })
    await flush()
    expect(FakeIntersectionObserver.instances).toHaveLength(1)
    const observer = FakeIntersectionObserver.instances[0]
    expect(api.getAdminActivityFeed).not.toHaveBeenCalled()

    await act(async () => {
      observer.trigger(false)
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS * 2)
    })
    await flush()
    expect(api.getAdminActivityFeed).not.toHaveBeenCalled()

    await act(async () => {
      observer.trigger(true)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(1)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(2)

    await act(async () => {
      observer.trigger(false)
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ACTIVITY_POLL_MS * 2)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(2)

    await act(async () => {
      observer.trigger(true)
    })
    await flush()
    expect(api.getAdminActivityFeed).toHaveBeenCalledTimes(3)
  })
})
