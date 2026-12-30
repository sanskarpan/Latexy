import { afterEach, describe, expect, it, vi } from 'vitest'

type VNode = { type: unknown; props: Record<string, unknown> }
const billingStatus = {
  provider: 'dodo' as const, featureEnabled: true, mode: 'enabled' as const,
  available: true, reason: null, message: 'Available',
}
const weekly = {
  userId: 'account-a',
  planId: 'weekly',
  planName: 'Weekly',
  status: 'active',
  // Even if a legacy/provider field is present, a one-time pass has no
  // cancellation flow and never calls Dodo cancellation.
  subscriptionId: 'sub-legacy-weekly',
  currentPeriodEnd: new Date(Date.now() + 4 * 24 * 60 * 60 * 1000).toISOString(),
  features: {
    compilations: 'Unlimited', optimizations: 'Unlimited', historyRetention: 365,
    prioritySupport: true, apiAccess: true,
  },
}
const flush = async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve() }

function nodes(node: unknown): VNode[] {
  if (!node || typeof node !== 'object') return []
  const candidate = node as VNode
  const children = candidate.props?.children
  return [candidate, ...(Array.isArray(children) ? children : [children]).flatMap(nodes)]
}

function text(node: unknown): string {
  if (typeof node === 'string' || typeof node === 'number') return String(node)
  if (!node || typeof node !== 'object') return ''
  const candidate = node as VNode
  const children = candidate.props?.children
  return (Array.isArray(children) ? children : [children]).map(text).join(' ')
}

function button(view: VNode, label: string): VNode | undefined {
  return nodes(view).find(node => node.type === 'button' && node.props.children === label)
}

afterEach(() => {
  for (const name of ['react', 'react/jsx-runtime', '@/lib/api-client']) vi.doUnmock(name)
  vi.resetModules()
})

describe('weekly one-time subscription manager', () => {
  it('shows Access until with no auto-renew and no cancel flow', async () => {
    const getCurrentSubscription = vi.fn().mockResolvedValue({ success: true, data: weekly })
    const reconcileSubscription = vi.fn().mockResolvedValue({ success: true, data: { status: 'pending' } })
    const cancelSubscription = vi.fn().mockResolvedValue({ success: true })
    const states: unknown[] = []
    const refs: Array<{ current: unknown }> = []
    let index = 0
    let effects: Array<() => void | (() => void)> = []

    vi.doMock('react', () => ({
      useCallback: (callback: unknown) => callback,
      useEffect: (effect: () => void | (() => void)) => { effects.push(effect) },
      useRef: (initial: unknown) => {
        const i = index++
        return refs[i] ??= { current: initial }
      },
      useState: (initial: unknown) => {
        const i = index++
        if (!(i in states)) states[i] = initial
        return [states[i], (value: unknown) => {
          states[i] = typeof value === 'function'
            ? (value as (previous: unknown) => unknown)(states[i])
            : value
        }]
      },
    }))
    vi.doMock('react/jsx-runtime', () => ({
      jsx: (type: unknown, props: Record<string, unknown>) => ({ type, props }),
      jsxs: (type: unknown, props: Record<string, unknown>) => ({ type, props }),
    }))
    vi.doMock('@/lib/api-client', () => ({
      apiClient: { getCurrentSubscription, reconcileSubscription, cancelSubscription },
    }))

    const SubscriptionManager = (await import('../components/billing/SubscriptionManager')).default
    const props = {
      authToken: 'token-a',
      billingStatus,
      onUpgrade: vi.fn(),
      onLoaded: vi.fn(),
    }
    const render = () => {
      index = 0
      effects = []
      return SubscriptionManager(props) as VNode
    }

    render()
    const cleanup = effects[0]()
    await flush()
    const view = render()

    expect(getCurrentSubscription).toHaveBeenCalledTimes(1)
    expect(reconcileSubscription).not.toHaveBeenCalled()
    expect(text(view)).toContain('Access until')
    expect(text(view)).toContain('This one-time pass does not auto-renew.')
    expect(text(view)).toContain('One-time pass')
    expect(text(view)).not.toContain('Renews on')
    expect(button(view, 'Cancel')).toBeUndefined()
    const changePlan = button(view, 'Change Plan')
    expect(changePlan).toBeDefined()
    await (changePlan!.props.onClick as () => void)()
    expect(props.onUpgrade).toHaveBeenCalledTimes(1)
    expect(cancelSubscription).not.toHaveBeenCalled()
    cleanup?.()
  })
})
