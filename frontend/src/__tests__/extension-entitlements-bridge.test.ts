import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('browser extension entitlements bridge', () => {
  const route = read('../app/api/extension/entitlements/route.ts')

  it('tags every upstream bridge fetch with the browser_extension client hint', () => {
    expect(route).toContain("'X-Latexy-Client': 'browser_extension'")
    expect(route).toContain('authHeaders(request)')
    const optionsUses = route.match(/options/g) ?? []
    expect(optionsUses.length).toBeGreaterThanOrEqual(3)
    expect(route).toContain('fetch(`${BACKEND_URL}/me`, options)')
    expect(route).toContain('fetch(`${BACKEND_URL}/config/entitlements`, options)')
  })

  it('preserves the narrow read-only response and no-store boundary', () => {
    expect(route).toContain("export const dynamic = 'force-dynamic'")
    expect(route).toContain("'Cache-Control': 'no-store'")
    expect(route).toContain('available: data?.features?.e13 === true')
    expect(route).not.toContain('full_key')
    expect(route).not.toContain('key_hash')
  })
})
