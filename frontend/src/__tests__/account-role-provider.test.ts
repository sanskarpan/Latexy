// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const auth = vi.hoisted(() => ({
  session: {
    data: { user: { id: 'a' } } as { user: { id: string } } | null,
    isPending: false,
    error: null as unknown,
  },
  refetch: vi.fn(),
  getMe: vi.fn(),
}))

vi.mock('@/lib/auth-client', () => ({
  useSession: () => ({
    data: auth.session.data,
    isPending: auth.session.isPending,
    error: auth.session.error,
    refetch: auth.refetch,
  }),
}))

vi.mock('@/lib/api-client', () => ({
  apiClient: { getMe: auth.getMe },
}))

import { AccountRoleProvider } from '@/contexts/AccountRoleContext'
import { useAccountRole } from '@/hooks/useAccountRole'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let container: HTMLDivElement
let root: Root
let latestRefresh: (() => void) | null = null

function HeaderConsumer() {
  const { role, loading, scopeKey } = useAccountRole()
  return createElement(
    'div',
    { 'data-testid': 'header-role' },
    `${role ?? 'none'}|${loading ? 'loading' : 'ready'}|${scopeKey}`,
  )
}

function PageConsumer() {
  const { role, loading, scopeKey, refresh } = useAccountRole()
  latestRefresh = refresh
  return createElement(
    'div',
    { 'data-testid': 'page-role' },
    `${role ?? 'none'}|${loading ? 'loading' : 'ready'}|${scopeKey}`,
  )
}

async function flush() {
  await act(async () => {
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()
  })
}

function renderShared() {
  return act(async () => {
    root.render(
      createElement(
        AccountRoleProvider,
        null,
        createElement(HeaderConsumer),
        createElement(PageConsumer),
      ),
    )
  })
}

function roleText(testId: string): string {
  return container.querySelector(`[data-testid="${testId}"]`)?.textContent ?? ''
}

beforeEach(() => {
  vi.useFakeTimers()
  auth.session = { data: { user: { id: 'a' } }, isPending: false, error: null }
  auth.refetch.mockReset()
  auth.getMe.mockReset()
  auth.getMe.mockResolvedValue({ id: 'a', role: 'admin' })
  latestRefresh = null
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('shared AccountRoleProvider', () => {
  it('verifies /me once for header and page, then refreshes once per focus/interval/update event', async () => {
    await renderShared()
    await flush()
    expect(auth.getMe).toHaveBeenCalledTimes(1)
    expect(auth.getMe).toHaveBeenCalledWith()
    expect(roleText('header-role')).toContain('admin|ready|')
    expect(roleText('page-role')).toContain('admin|ready|')
    expect(roleText('header-role').split('|').slice(0, 3)).toEqual(
      roleText('page-role').split('|').slice(0, 3),
    )

    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })
    await flush()
    expect(auth.getMe).toHaveBeenCalledTimes(2)

    await act(async () => {
      window.dispatchEvent(new Event('latexy:account-role-updated'))
    })
    await flush()
    expect(auth.getMe).toHaveBeenCalledTimes(3)

    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })
    await flush()
    expect(auth.getMe).toHaveBeenCalledTimes(4)

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000)
    })
    await flush()
    expect(auth.getMe).toHaveBeenCalledTimes(5)
    expect(auth.getMe).not.toHaveBeenCalledTimes(10)
  })

  it('keeps one fallback request when consumers render outside the provider', async () => {
    await act(async () => {
      root.render(createElement(HeaderConsumer))
    })
    await flush()
    expect(auth.getMe).toHaveBeenCalledTimes(1)
    expect(roleText('header-role')).toContain('admin|ready|')
  })

  it('clears the shared role across account epochs and isolates stale responses', async () => {
    await renderShared()
    await flush()
    const firstScope = roleText('header-role').split('|')[2]
    expect(firstScope).toContain('a:')
    expect(roleText('page-role')).toContain('admin|ready|')

    let resolveOld: (account: { id: string; role: string }) => void = () => {}
    let resolveNew: (account: { id: string; role: string }) => void = () => {}
    auth.getMe.mockImplementationOnce(
      () => new Promise((resolve) => { resolveOld = resolve }),
    )
    await act(async () => {
      latestRefresh?.()
    })
    expect(auth.getMe).toHaveBeenCalledTimes(2)

    auth.session = { data: { user: { id: 'b' } }, isPending: false, error: null }
    auth.getMe.mockImplementationOnce(
      () => new Promise((resolve) => { resolveNew = resolve }),
    )
    await act(async () => {
      latestRefresh?.()
    })
    expect(auth.getMe).toHaveBeenCalledTimes(3)
    expect(roleText('header-role')).toContain('none|loading|b:')
    expect(roleText('page-role')).toContain('none|loading|b:')

    await act(async () => {
      resolveOld({ id: 'a', role: 'admin' })
    })
    await flush()
    expect(roleText('header-role')).toContain('none|loading|b:')
    expect(roleText('page-role')).toContain('none|loading|b:')

    await act(async () => {
      resolveNew({ id: 'b', role: 'support' })
    })
    await flush()
    expect(roleText('header-role')).toContain('support|ready|b:')
    expect(roleText('page-role')).toContain('support|ready|b:')

    auth.session = { data: { user: { id: 'a' } }, isPending: false, error: null }
    let resolveReturn: (account: { id: string; role: string }) => void = () => {}
    auth.getMe.mockImplementationOnce(
      () => new Promise((resolve) => { resolveReturn = resolve }),
    )
    await act(async () => {
      latestRefresh?.()
    })
    expect(auth.getMe).toHaveBeenCalledTimes(4)
    expect(roleText('header-role')).toContain('none|loading|a:')
    await act(async () => {
      resolveReturn({ id: 'a', role: 'admin' })
    })
    await flush()
    expect(roleText('header-role')).toContain('admin|ready|a:')
    expect(roleText('page-role')).toContain('admin|ready|a:')
    expect(roleText('header-role').split('|')[2]).not.toBe(firstScope)
  })
})
