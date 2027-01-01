import { afterEach, describe, expect, it, vi } from 'vitest'

type Effect = () => void | (() => void)

async function runTenantThemeSync(hostname: string, appUrl = '') {
  vi.resetModules()
  vi.stubGlobal('window', { location: { hostname } })
  vi.stubEnv('NEXT_PUBLIC_APP_URL', appUrl)

  let effect: Effect | undefined
  vi.doMock('react', () => ({
    useEffect: (callback: Effect) => {
      effect = callback
    },
  }))

  const tenant = {
    id: 'tenant-1',
    slug: 'acme',
    name: 'Acme University',
    logo_url: null,
    primary_color: '#6d28d9',
    custom_domain: 'cv.example.edu',
    plan_id: 'agency',
    max_members: 50,
  }
  const resolveTenantHost = vi.fn().mockResolvedValue({ tenant })
  vi.doMock('@/lib/api-client', () => ({ apiClient: { resolveTenantHost } }))

  const applyTenantTheme = vi.fn()
  const clearTenantTheme = vi.fn()
  vi.doMock('@/lib/tenant-theme', () => ({ applyTenantTheme, clearTenantTheme }))

  const { default: TenantThemeSync } = await import('@/components/TenantThemeSync')
  expect(TenantThemeSync()).toBeNull()
  expect(effect).toBeTypeOf('function')
  effect?.()
  await flushPromises()

  return { resolveTenantHost, applyTenantTheme, clearTenantTheme, tenant }
}

async function flushPromises() {
  for (let i = 0; i < 8; i++) await Promise.resolve()
}

afterEach(() => {
  vi.doUnmock('react')
  vi.doUnmock('@/lib/api-client')
  vi.doUnmock('@/lib/tenant-theme')
  vi.unstubAllGlobals()
  vi.unstubAllEnvs()
  vi.resetModules()
})

describe('TenantThemeSync', () => {
  it.each([
    'latexy.xyz',
    'www.latexy.xyz',
    'latexy.io',
    'www.latexy.io',
    'localhost',
    '127.0.0.1',
    'preview.vercel.app',
    'latexy-frontend-tau.vercel.app',
    'app.modal.run',
    'LATEXY.XYZ.',
  ])('skips resolve-host and clears theme for first-party host %s', async hostname => {
    const mocks = await runTenantThemeSync(hostname)

    expect(mocks.resolveTenantHost).not.toHaveBeenCalled()
    expect(mocks.applyTenantTheme).not.toHaveBeenCalled()
    expect(mocks.clearTenantTheme).toHaveBeenCalledTimes(1)
  })

  it.each(['app.example.test', 'preview.app.example.test'])(
    'skips resolve-host when hostname matches configured app host %s',
    async hostname => {
      const mocks = await runTenantThemeSync(hostname, 'https://app.example.test')

      expect(mocks.resolveTenantHost).not.toHaveBeenCalled()
      expect(mocks.applyTenantTheme).not.toHaveBeenCalled()
      expect(mocks.clearTenantTheme).toHaveBeenCalledTimes(1)
    }
  )

  it('still resolves official tenant subdomains when app URL shares the tenant suffix', async () => {
    const mocks = await runTenantThemeSync('myuni.latexy.io', 'https://latexy.io')

    expect(mocks.resolveTenantHost).toHaveBeenCalledExactlyOnceWith('myuni.latexy.io')
    expect(mocks.applyTenantTheme).toHaveBeenCalledExactlyOnceWith(mocks.tenant)
    expect(mocks.clearTenantTheme).not.toHaveBeenCalled()
  })

  it('resolves and applies the theme for custom tenant domains', async () => {
    const mocks = await runTenantThemeSync('cv.example.edu')

    expect(mocks.resolveTenantHost).toHaveBeenCalledExactlyOnceWith('cv.example.edu')
    expect(mocks.applyTenantTheme).toHaveBeenCalledExactlyOnceWith(mocks.tenant)
    expect(mocks.clearTenantTheme).not.toHaveBeenCalled()
  })

  it('clears the theme when a custom host resolves no tenant', async () => {
    vi.resetModules()
    vi.stubGlobal('window', { location: { hostname: 'unknown.example.edu' } })
    vi.stubEnv('NEXT_PUBLIC_APP_URL', '')
    let effect: Effect | undefined
    vi.doMock('react', () => ({
      useEffect: (callback: Effect) => {
        effect = callback
      },
    }))
    const resolveTenantHost = vi.fn().mockResolvedValue({ tenant: null })
    vi.doMock('@/lib/api-client', () => ({ apiClient: { resolveTenantHost } }))
    const applyTenantTheme = vi.fn()
    const clearTenantTheme = vi.fn()
    vi.doMock('@/lib/tenant-theme', () => ({ applyTenantTheme, clearTenantTheme }))
    const { default: TenantThemeSync } = await import('@/components/TenantThemeSync')

    TenantThemeSync()
    effect?.()
    await flushPromises()

    expect(resolveTenantHost).toHaveBeenCalledExactlyOnceWith('unknown.example.edu')
    expect(applyTenantTheme).not.toHaveBeenCalled()
    expect(clearTenantTheme).toHaveBeenCalledTimes(1)
  })

  it('keeps custom-host failures best-effort', async () => {
    vi.resetModules()
    vi.stubGlobal('window', { location: { hostname: 'unreachable.example.edu' } })
    vi.stubEnv('NEXT_PUBLIC_APP_URL', '')
    let effect: Effect | undefined
    vi.doMock('react', () => ({
      useEffect: (callback: Effect) => {
        effect = callback
      },
    }))
    const resolveTenantHost = vi.fn().mockRejectedValue(new Error('offline'))
    vi.doMock('@/lib/api-client', () => ({ apiClient: { resolveTenantHost } }))
    const applyTenantTheme = vi.fn()
    const clearTenantTheme = vi.fn()
    vi.doMock('@/lib/tenant-theme', () => ({ applyTenantTheme, clearTenantTheme }))
    const { default: TenantThemeSync } = await import('@/components/TenantThemeSync')

    TenantThemeSync()
    effect?.()
    await flushPromises()

    expect(resolveTenantHost).toHaveBeenCalledExactlyOnceWith('unreachable.example.edu')
    expect(applyTenantTheme).not.toHaveBeenCalled()
    expect(clearTenantTheme).not.toHaveBeenCalled()
  })
})
