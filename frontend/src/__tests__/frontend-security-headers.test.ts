import { createRequire } from 'node:module'
import { describe, expect, it } from 'vitest'

const require = createRequire(import.meta.url)
const loadConfig = require('../../next.config.js') as () => Promise<{
  poweredByHeader?: boolean
  headers(): Promise<Array<{ source: string; headers: Array<{ key: string; value: string }> }>>
}>

describe('frontend security header contract', () => {
  it('protects every Next response with a safe baseline', async () => {
    const config = await loadConfig()
    expect(config.poweredByHeader).toBe(false)

    const rules = await config.headers()
    expect(rules.some(rule => rule.source === '/:path*')).toBe(true)
    const globalHeaders = new Map(
      rules
        .filter(rule => rule.source === '/:path*')
        .flatMap(rule => rule.headers.map(header => [header.key, header.value] as const)),
    )

    expect(globalHeaders.get('X-Content-Type-Options')).toBe('nosniff')
    expect(globalHeaders.get('X-Frame-Options')).toBe('DENY')
    expect(globalHeaders.get('Referrer-Policy')).toBe('strict-origin-when-cross-origin')
    expect(globalHeaders.get('Permissions-Policy')).toBe(
      'camera=(), microphone=(), geolocation=()',
    )
    const csp = globalHeaders.get('Content-Security-Policy') ?? ''
    expect(csp).toContain("frame-ancestors 'none'")
    expect(csp).toContain("base-uri 'self'")
    expect(csp).toContain("object-src 'none'")
  })
})
