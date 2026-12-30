// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import TenantBenchmarkOptInSection from '@/components/admin/TenantBenchmarkOptInSection'
import type { TenantBenchmarkOptInResponse } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.clearAllMocks()
})

function optIn(overrides: Partial<TenantBenchmarkOptInResponse> = {}): TenantBenchmarkOptInResponse {
  return {
    tenant_id: 'tenant-1',
    opted_in: null,
    state: 'unknown',
    updated_at: null,
    ...overrides,
  }
}

describe('tenant benchmark opt-in toggle behavior', () => {
  it('requests opt-in from unknown state and opt-out from opted-in state', async () => {
    const onToggle = vi.fn()
    await act(async () => {
      root.render(
        createElement(TenantBenchmarkOptInSection, {
          optIn: optIn(),
          loading: false,
          error: null,
          saving: false,
          canOptIn: true,
          onToggle,
        }),
      )
    })
    const toggle = container.querySelector('button[role="switch"]') as HTMLButtonElement | null
    expect(toggle).not.toBeNull()
    expect(toggle!.getAttribute('aria-checked')).toBe('false')
    expect(toggle!.disabled).toBe(false)
    await act(async () => {
      toggle!.click()
    })
    expect(onToggle).toHaveBeenLastCalledWith(true)

    await act(async () => {
      root.render(
        createElement(TenantBenchmarkOptInSection, {
          optIn: optIn({ opted_in: true, state: 'opted_in', updated_at: '2026-12-30T08:00:00Z' }),
          loading: false,
          error: null,
          saving: false,
          canOptIn: true,
          onToggle,
        }),
      )
    })
    const enabledToggle = container.querySelector('button[role="switch"]') as HTMLButtonElement
    expect(enabledToggle.getAttribute('aria-checked')).toBe('true')
    await act(async () => {
      enabledToggle.click()
    })
    expect(onToggle).toHaveBeenLastCalledWith(false)
  })

  it('disables the switch until opt-in state has loaded', async () => {
    const onToggle = vi.fn()
    await act(async () => {
      root.render(
        createElement(TenantBenchmarkOptInSection, {
          optIn: null,
          loading: false,
          error: null,
          saving: false,
          canOptIn: true,
          onToggle,
        }),
      )
    })
    const toggle = container.querySelector('button[role="switch"]') as HTMLButtonElement
    expect(toggle.disabled).toBe(true)
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    await act(async () => {
      toggle.click()
    })
    expect(onToggle).not.toHaveBeenCalled()
  })

  it('keeps opt-out available without f10 while blocking opt-in and showing errors', async () => {
    const onToggle = vi.fn()
    await act(async () => {
      root.render(
        createElement(TenantBenchmarkOptInSection, {
          optIn: optIn({ opted_in: false, state: 'opted_out' }),
          loading: false,
          error: 'Opting in requires tenant administration access.',
          saving: false,
          canOptIn: false,
          onToggle,
        }),
      )
    })
    const blocked = container.querySelector('button[role="switch"]') as HTMLButtonElement
    expect(blocked.disabled).toBe(true)
    expect(container.textContent).toContain('Opting in requires tenant administration access.')

    await act(async () => {
      root.render(
        createElement(TenantBenchmarkOptInSection, {
          optIn: optIn({ opted_in: true, state: 'opted_in' }),
          loading: false,
          error: null,
          saving: false,
          canOptIn: false,
          onToggle,
        }),
      )
    })
    const optOut = container.querySelector('button[role="switch"]') as HTMLButtonElement
    expect(optOut.disabled).toBe(false)
    await act(async () => {
      optOut.click()
    })
    expect(onToggle).toHaveBeenLastCalledWith(false)
  })

  it('wires the section into tenant self-service with reset and race guards', () => {
    const page = read('../app/admin/tenant/page.tsx')
    const apiClient = read('../lib/api-client.ts')
    expect(page).toContain("import TenantBenchmarkOptInSection from '@/components/admin/TenantBenchmarkOptInSection'")
    expect(page).toContain('<TenantBenchmarkOptInSection')
    expect(page).toContain('getTenantBenchmarkOptIn')
    expect(page).toContain('updateTenantBenchmarkOptIn')
    expect(page).toContain('setBenchmarkOptIn(null)')
    expect(page).toContain('setBenchmarkOptInError(null)')
    expect(page).toContain('setBenchmarkOptInLoading(true)')
    expect(page).toContain('savingBenchmarkOptIn')
    expect(page).toContain('requestId === detailRequestRef.current')
    expect(page).toContain('selectedTenantIdRef.current === tenantId')
    expect(page).toContain('benchmarkOptInResult')
    expect(page).toContain('Promise.allSettled')
    expect(apiClient).toContain('TenantBenchmarkOptInResponse')
    expect(apiClient).toContain('TenantBenchmarkOptInState')
    expect(apiClient).toContain('`/tenants/${tenantId}/benchmark-opt-in`')
    expect(apiClient).toContain('getTenantBenchmarkOptIn(')
    expect(apiClient).toContain('updateTenantBenchmarkOptIn(')
  })
})
