import { afterEach, describe, expect, it, vi } from 'vitest'

type VNode = { type: unknown; props: Record<string, unknown> }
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
const flush = async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve() }

const weeklySubscription = {
  userId: 'account-a',
  planId: 'weekly',
  planName: 'Weekly',
  status: 'active',
  // One-time weekly passes have no provider subscription id.
  subscriptionId: null,
  currentPeriodEnd: new Date(Date.now() + 4 * 24 * 60 * 60 * 1000).toISOString(),
  features: {
    compilations: 'Unlimited', optimizations: 'Unlimited', historyRetention: 365,
    prioritySupport: true, apiAccess: true,
  },
}

async function harness() {
  let index = 0
  const states: unknown[] = []
  const refs: Array<{ current: unknown }> = []
  let effects: Array<() => void | (() => void)> = []
  const confirm = vi.fn().mockReturnValue(true)
  vi.stubGlobal('window', {
    open: vi.fn(),
    location: { pathname: '/billing', search: '', origin: 'http://localhost' },
    scrollTo: vi.fn(),
  })
  vi.stubGlobal('confirm', confirm)
  const features = weeklySubscription.features
  const plans = {
    free: {
      id: 'free', name: 'Free', price: 0, currency: 'INR', interval: 'month',
      billing_period: 'monthly', visible: true, purchasable: true, features,
    },
    weekly: {
      id: 'weekly', name: 'Weekly', price: 1300, currency: 'INR', interval: 'week',
      billing_period: 'weekly', visible: true, purchasable: true,
      purchase_type: 'one_time', access_days: 7, features,
    },
  }
  const api = {
    getSubscriptionPlans: vi.fn().mockResolvedValue({
      success: true,
      data: { plans, billing: { provider: 'dodo', available: true } },
    }),
    createSubscription: vi.fn(),
    cancelSubscription: vi.fn().mockResolvedValue({ success: true }),
    getCurrentSubscription: vi.fn().mockResolvedValue({ success: true, data: weeklySubscription }),
  }
  const toast = { success: vi.fn(), error: vi.fn(), info: vi.fn() }
  vi.doMock('react', () => ({
    Suspense: 'Suspense',
    useMemo: (fn: () => unknown) => fn(),
    useCallback: (fn: unknown) => fn,
    createContext: (defaultValue: unknown) => ({ _defaultValue: defaultValue, Provider: 'Context.Provider' }),
    useContext: (context: { _defaultValue: unknown }) => context._defaultValue,
    useEffect: (effect: () => void | (() => void)) => { effects.push(effect) },
    useRef: (value: unknown) => {
      const i = index++
      return refs[i] ??= { current: value }
    },
    useState: (value: unknown) => {
      const i = index++
      if (!(i in states)) states[i] = value
      return [states[i], (next: unknown) => {
        states[i] = typeof next === 'function' ? (next as (old: unknown) => unknown)(states[i]) : next
      }]
    },
  }))
  vi.doMock('react/jsx-runtime', () => ({
    jsx: (type: unknown, props: Record<string, unknown>) => ({ type, props }),
    jsxs: (type: unknown, props: Record<string, unknown>) => ({ type, props }),
  }))
  vi.doMock('next/link', () => ({ default: 'Link' }))
  vi.doMock('next/navigation', () => ({
    useRouter: () => ({ push: vi.fn() }),
    useSearchParams: () => new URLSearchParams(''),
  }))
  vi.doMock('@/contexts/FeatureFlagsContext', () => ({ useFeatureFlags: () => ({ billing: true }) }))
  vi.doMock('@/contexts/EntitlementsContext', () => ({
    useEntitlements: () => ({
      can: () => true,
      features: { i01: true, i02: true },
      loaded: true,
    }),
  }))
  vi.doMock('@/lib/auth-client', () => ({
    useSession: () => ({
      data: { user: { id: 'account-a', email: 'a@example.com', name: 'A' }, session: { token: 'token-a' } },
      isPending: false,
      error: null,
    }),
  }))
  vi.doMock('@/lib/api-client', () => ({ apiClient: api }))
  vi.doMock('sonner', () => ({ toast }))
  vi.doMock('@/components/billing/PricingCard', () => ({ default: 'PricingCard' }))
  vi.doMock('@/components/billing/SubscriptionManager', () => ({ default: 'SubscriptionManager' }))

  const page = (await import('../app/billing/page')).default() as VNode
  const Content = (page.props.children as VNode).type as () => VNode
  return {
    api, confirm, toast,
    render() { index = 0; effects = []; return Content() },
    runEffects() { effects.forEach(effect => effect()) },
  }
}

afterEach(() => {
  vi.unstubAllGlobals()
  for (const name of [
    'react', 'react/jsx-runtime', 'next/link', 'next/navigation',
    '@/contexts/FeatureFlagsContext', '@/contexts/EntitlementsContext',
    '@/lib/auth-client', '@/lib/api-client', 'sonner',
    '@/components/billing/PricingCard', '@/components/billing/SubscriptionManager',
  ]) vi.doUnmock(name)
  vi.resetModules()
})

describe('billing weekly one-time pass', () => {
  it('recognizes the current weekly plan without a subscriptionId and keeps free copy non-renewing', async () => {
    const h = await harness()
    h.render()
    h.runEffects()
    await flush()
    const manager = nodes(h.render()).find(node => node.type === 'SubscriptionManager')!
    ;(manager.props.onLoaded as (subscription: unknown) => void)(weeklySubscription)

    let view = h.render()
    const cards = nodes(view).filter(node => node.type === 'PricingCard')
    const weeklyCard = cards.find(card => (card.props.plan as { id: string }).id === 'weekly')!
    const freeCard = cards.find(card => (card.props.plan as { id: string }).id === 'free')!
    expect(weeklyCard.props.disabled).toBe(true)
    expect(weeklyCard.props.disabledLabel).toBe('Current Plan')
    expect(freeCard.props.disabled).toBe(false)
    expect(text(view)).toContain('This one-time pass does not auto-renew.')
    expect(text(view)).toContain('Your paid access continues until it ends, then your account returns to Free.')

    await (freeCard.props.onSelectPlan as (id: string) => Promise<void>)('free')
    expect(h.confirm).toHaveBeenCalledTimes(1)
    expect(String(h.confirm.mock.calls[0][0])).toContain('does not auto-renew')
    expect(String(h.confirm.mock.calls[0][0])).not.toContain('Cancel renewal')
    expect(h.api.cancelSubscription).toHaveBeenCalledTimes(1)
    expect(h.toast.success).toHaveBeenCalledWith(
      'This one-time pass does not auto-renew; your access ends automatically.',
    )
  })
})
