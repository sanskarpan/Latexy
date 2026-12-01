import type { Pool } from 'pg'
import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'

import {
  DEFAULT_RULE,
  assertAuthRateLimitConfiguration,
  authPathFromUrl,
  authRateLimitDeployment,
  clientIp,
  enforceAuthRateLimit,
  resolveRule,
} from '@/lib/auth-rate-limit'

/**
 * Regression cover for issue #2297 / audit AAG-D01:
 *
 * 1. Every Vercel request used to key as `untrusted-proxy|<path>` because the
 *    deployed frontend does not set TRUST_PROXY_HEADERS, collapsing the whole
 *    product into one bucket. The Vercel-written forwarding header must be
 *    believed without trusting arbitrary client-supplied hops.
 * 2. A single IP/NAT must not consume another account's budget. Credential
 *    and mail endpoints get an independent per-email bucket, and authenticated
 *    endpoints an independent per-session bucket.
 * 3. The 429 contract must be machine-readable and carry Retry-After.
 *
 * The earlier concurrency/fail-open regressions from the original tests remain
 * covered: the gate decides on the count returned by one atomic Postgres
 * upsert and fails open when the counter store is down.
 */

interface KeyedPool extends Pool {
  calls: number
  counters: Map<string, { count: number; windowStart: number }>
  keys: string[]
}

/** Minimal Pool stand-in whose counters behave like the real per-key upsert. */
function keyedPool(): KeyedPool {
  const counters = new Map<string, { count: number; windowStart: number }>()
  const keys: string[] = []
  const pool = {
    calls: 0,
    counters,
    keys,
    async query(sql: string, params: unknown[]) {
      // The periodic pruning sweep also runs through the pool; only the
      // counter upsert is interesting here.
      if (!sql.includes('INSERT')) return { rows: [] }
      pool.calls += 1
      const key = String(params[0])
      const now = Number(params[1])
      const windowMs = Number(params[2])
      keys.push(key)

      const current = counters.get(key)
      if (!current || now - current.windowStart >= windowMs) {
        const next = { count: 1, windowStart: now }
        counters.set(key, next)
        return { rows: [{ count: next.count, last_request: String(next.windowStart) }] }
      }

      current.count += 1
      return { rows: [{ count: current.count, last_request: String(current.windowStart) }] }
    },
  }
  return pool as unknown as KeyedPool
}

function setDeployment(mode: 'vercel' | 'trusted-proxy' | 'direct'): void {
  delete process.env.TRUST_PROXY_HEADERS
  delete process.env.VERCEL
  delete process.env.VERCEL_ENV
  if (mode === 'vercel') process.env.VERCEL = '1'
  if (mode === 'trusted-proxy') process.env.TRUST_PROXY_HEADERS = 'true'
}

/** A Better Auth request with an optional JSON body and ingress headers. */
function post(
  path: string,
  options: { ip?: string; headers?: Record<string, string>; body?: unknown } = {}
): Request {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...options.headers,
  }
  // Default to the shipped nginx ingress shape; Vercel/direct tests override it.
  headers['x-real-ip'] = options.ip ?? '203.0.113.7'
  return new Request(`http://localhost:5180/api/auth${path}`, {
    method: 'POST',
    headers,
    body: options.body === undefined ? undefined : JSON.stringify(options.body),
  })
}

// Most existing rule tests exercise the shipped nginx shape; Vercel and direct
// deployments are covered explicitly below.
beforeEach(() => {
  setDeployment('trusted-proxy')
})

afterEach(() => {
  vi.unstubAllEnvs()
  vi.restoreAllMocks()
  delete process.env.TRUST_PROXY_HEADERS
  delete process.env.VERCEL
  delete process.env.VERCEL_ENV
})

describe('rule resolution', () => {
  test('mail-sending endpoints keep a tight per-account budget', () => {
    for (const path of [
      '/request-password-reset',
      '/forget-password',
      '/send-verification-email',
      '/email-otp/send-verification-otp',
      '/email-otp/request-password-reset',
    ]) {
      expect(resolveRule(path)).toEqual({ window: 3600, max: 10, accountMax: 5 })
    }
  })

  test('credential endpoints keep Better Auth’s 3-per-account rule', () => {
    expect(resolveRule('/sign-in/email')).toEqual({ window: 10, max: 10, accountMax: 3 })
    expect(resolveRule('/sign-up/email')).toEqual({ window: 10, max: 10, accountMax: 3 })
  })

  test('session reads have a navigation-safe but still bounded budget', () => {
    expect(resolveRule('/get-session')).toEqual({ window: 60, max: 300 })
  })

  test('everything else falls back to the default rule', () => {
    expect(resolveRule('/sign-out')).toEqual(DEFAULT_RULE)
  })

  test('a longer path is not matched by an unrelated prefix', () => {
    expect(resolveRule('/sign-in-with-magic')).toEqual(DEFAULT_RULE)
  })
})

describe('request keying', () => {
  test('strips the Better Auth base path', () => {
    expect(authPathFromUrl('http://x/api/auth/sign-in/email?a=1')).toBe('/sign-in/email')
    expect(authPathFromUrl('http://x/api/auth')).toBe('/')
  })

  test('on Vercel, prefers the Vercel-written header over client-forwarded hops', () => {
    setDeployment('vercel')
    expect(
      clientIp(
        new Headers({
          'x-vercel-forwarded-for': '5.6.7.8',
          'x-forwarded-for': '1.2.3.4',
          'x-real-ip': '9.9.9.9',
        })
      )
    ).toBe('5.6.7.8')
  })

  test('on Vercel, a spoofed X-Forwarded-For cannot replace the Vercel hop', () => {
    setDeployment('vercel')
    const keys = ['198.51.100.31', '198.51.100.32', '198.51.100.33'].map((spoofed) =>
      clientIp(
        new Headers({
          'x-vercel-forwarded-for': '203.0.113.9',
          'x-forwarded-for': `${spoofed}, 203.0.113.9`,
        })
      )
    )
    expect(new Set(keys)).toEqual(new Set(['203.0.113.9']))
  })

  test('on Vercel, takes the last valid hop if the Vercel header contains a chain', () => {
    setDeployment('vercel')
    expect(clientIp(new Headers({ 'x-vercel-forwarded-for': '198.51.100.31, 203.0.113.9' }))).toBe(
      '203.0.113.9'
    )
  })

  test('behind nginx, prefers x-real-ip, which nginx overwrites with $remote_addr', () => {
    expect(clientIp(new Headers({ 'x-real-ip': '5.6.7.8', 'x-forwarded-for': '1.2.3.4' }))).toBe(
      '5.6.7.8'
    )
    expect(clientIp(new Headers())).toBe('unknown')
  })

  test('behind nginx, takes the LAST x-forwarded-for hop — the one the proxy appended', () => {
    // $proxy_add_x_forwarded_for appends the real peer to whatever the client
    // sent, so the leading hops are attacker-controlled.
    expect(clientIp(new Headers({ 'x-forwarded-for': '1.2.3.4, 203.0.113.9' }))).toBe('203.0.113.9')
  })

  test('a rotated or spoofed header cannot mint a fresh bucket without a trusted proxy', () => {
    setDeployment('direct')
    const keys = ['198.51.100.31', '198.51.100.32', '198.51.100.33'].map((ip) =>
      clientIp(new Headers({ 'x-forwarded-for': ip, 'x-real-ip': ip }))
    )
    expect(new Set(keys)).toEqual(new Set(['untrusted-proxy']))
    expect(clientIp(new Headers({ 'x-vercel-forwarded-for': '1.2.3.4' }))).toBe('untrusted-proxy')
  })

  test('malformed forwarding values never become bucket keys', () => {
    expect(clientIp(new Headers({ 'x-real-ip': 'not-an-ip' }))).toBe('unknown')
    // The last hop is the trusted one; if it is malformed, do not fall back to
    // a possibly client-supplied earlier hop.
    expect(clientIp(new Headers({ 'x-forwarded-for': '1.2.3.4, <script>' }))).toBe('unknown')
  })

  test('normalises bracketed IPv6, zone ids and IPv4 ports', () => {
    expect(clientIp(new Headers({ 'x-real-ip': '203.0.113.7:443' }))).toBe('203.0.113.7')
    expect(clientIp(new Headers({ 'x-real-ip': '[2001:DB8::1]:443' }))).toBe('2001:db8::1')
    expect(clientIp(new Headers({ 'x-real-ip': 'fe80::1%eth0' }))).toBe('fe80::1')
  })

  test('reports the deployment shape used by the boot check', () => {
    expect(authRateLimitDeployment()).toBe('trusted-proxy')
    setDeployment('vercel')
    expect(authRateLimitDeployment()).toBe('vercel')
    setDeployment('direct')
    expect(authRateLimitDeployment()).toBe('direct')
  })
})

describe('enforceAuthRateLimit', () => {
  test('blocks past the limit and never trusts a client-side count', async () => {
    const pool = keyedPool()
    const statuses: (number | null)[] = []
    // Fire them all at once: the gate must not depend on a read that finished
    // before the burst started.
    await Promise.all(
      Array.from({ length: 60 }, async () => {
        const res = await enforceAuthRateLimit(pool, post('/request-password-reset'))
        statuses.push(res ? res.status : null)
      })
    )

    expect(statuses.filter((s) => s === null)).toHaveLength(10)
    expect(statuses.filter((s) => s === 429)).toHaveLength(50)
    // One statement per request — no separate read-then-write.
    expect(pool.calls).toBe(60)
  })

  test('a concurrent same-email burst is bounded by the account bucket', async () => {
    const pool = keyedPool()
    const statuses: (number | null)[] = []
    await Promise.all(
      Array.from({ length: 60 }, async () => {
        const res = await enforceAuthRateLimit(
          pool,
          post('/sign-in/email', {
            ip: '203.0.113.7',
            body: { email: 'victim@example.com' },
          })
        )
        statuses.push(res ? res.status : null)
      })
    )

    // IP allows 10, then the independent account bucket allows only 3.
    expect(statuses.filter((s) => s === null)).toHaveLength(3)
    expect(statuses.filter((s) => s === 429)).toHaveLength(57)
  })

  test('the 429 carries the standard envelope and retry hints', async () => {
    const pool = keyedPool()
    let last: Response | null = null
    for (let i = 0; i < 11; i += 1) {
      last = await enforceAuthRateLimit(pool, post('/request-password-reset'))
    }
    expect(last?.status).toBe(429)
    expect(last?.headers.get('Retry-After')).toBeTruthy()
    expect(Number(last?.headers.get('Retry-After'))).toBeGreaterThan(0)
    expect(Number(last?.headers.get('X-Retry-After'))).toBeGreaterThan(0)
    await expect(last?.json()).resolves.toMatchObject({
      code: 'RATE_LIMITED',
      message: expect.stringContaining('Too many requests'),
      retryAfter: expect.any(Number),
    })
  })

  test('increments a single row via one upsert, not a read-modify-write', async () => {
    const pool = keyedPool()
    const spy = vi.spyOn(pool, 'query')
    await enforceAuthRateLimit(pool, post('/sign-in/email'))

    const sql = String(spy.mock.calls[0][0])
    expect(sql).toContain('ON CONFLICT (key) DO UPDATE')
    expect(sql).toContain('auth_rate_limit.count + 1')
    expect(sql).toContain('RETURNING')
    expect(spy.mock.calls[0][1]).toEqual([
      'ip:203.0.113.7|/sign-in/email',
      expect.any(Number),
      10_000,
    ])
  })

  test('separate IPs and paths get separate budgets', async () => {
    const pool = keyedPool()
    const spy = vi.spyOn(pool, 'query')
    await enforceAuthRateLimit(pool, post('/sign-in/email', { ip: '1.1.1.1' }))
    await enforceAuthRateLimit(pool, post('/get-session', { ip: '2.2.2.2' }))

    expect(spy.mock.calls[0][1]?.[0]).toBe('ip:1.1.1.1|/sign-in/email')
    expect(spy.mock.calls[1][1]?.[0]).toBe('ip:2.2.2.2|/get-session')
  })

  test('two Vercel clients receive independent buckets', async () => {
    setDeployment('vercel')
    const pool = keyedPool()

    for (let i = 0; i < 10; i += 1) {
      const res = await enforceAuthRateLimit(
        pool,
        post('/sign-in/email', { headers: { 'x-vercel-forwarded-for': '203.0.113.7' } })
      )
      expect(res).toBeNull()
    }
    expect(
      await enforceAuthRateLimit(
        pool,
        post('/sign-in/email', { headers: { 'x-vercel-forwarded-for': '203.0.113.7' } })
      )
    ).toMatchObject({ status: 429 })

    // A second client is not affected by the first client's exhausted budget.
    expect(
      await enforceAuthRateLimit(
        pool,
        post('/sign-in/email', { headers: { 'x-vercel-forwarded-for': '198.51.100.9' } })
      )
    ).toBeNull()
  })

  test('a single client is limited only after its own threshold', async () => {
    const pool = keyedPool()

    // Three failed attempts against one account are allowed; the fourth is the
    // account bucket's threshold, not a product-wide global.
    for (let i = 0; i < 3; i += 1) {
      await expect(
        enforceAuthRateLimit(
          pool,
          post('/sign-in/email', {
            ip: '203.0.113.7',
            body: { email: 'alice@example.com' },
          })
        )
      ).resolves.toBeNull()
    }
    await expect(
      enforceAuthRateLimit(
        pool,
        post('/sign-in/email', { ip: '203.0.113.7', body: { email: 'alice@example.com' } })
      )
    ).resolves.toMatchObject({ status: 429 })

    // A different account behind the same IP still has its own budget.
    await expect(
      enforceAuthRateLimit(
        pool,
        post('/sign-in/email', { ip: '203.0.113.7', body: { email: 'bob@example.com' } })
      )
    ).resolves.toBeNull()
  })

  test('a spoofed X-Forwarded-For cannot evade the Vercel client bucket', async () => {
    setDeployment('vercel')
    const pool = keyedPool()

    for (let i = 0; i < 10; i += 1) {
      await enforceAuthRateLimit(
        pool,
        post('/sign-in/email', {
          headers: {
            'x-vercel-forwarded-for': '203.0.113.7',
            'x-forwarded-for': `10.0.0.${i + 1}`,
          },
        })
      )
    }

    const limited = await enforceAuthRateLimit(
      pool,
      post('/sign-in/email', {
        headers: {
          'x-vercel-forwarded-for': '203.0.113.7',
          'x-forwarded-for': '10.0.0.250',
        },
      })
    )
    expect(limited).toMatchObject({ status: 429 })
    expect(pool.keys.every((key) => key.startsWith('ip:203.0.113.7|'))).toBe(true)
  })

  test('non-Vercel direct deployments ignore spoofed forwarding headers', async () => {
    setDeployment('direct')
    const pool = keyedPool()

    for (let i = 0; i < 10; i += 1) {
      await enforceAuthRateLimit(pool, post('/sign-in/email', { ip: `198.51.100.${i + 1}` }))
    }

    // Different claimed IPs still share the single untrusted bucket.
    const limited = await enforceAuthRateLimit(
      pool,
      post('/sign-in/email', { ip: '198.51.100.250' })
    )
    expect(limited).toMatchObject({ status: 429 })
    expect(pool.keys.every((key) => key.startsWith('ip:untrusted-proxy|'))).toBe(true)
  })

  test('trusted-proxy deployments key on the nginx-written client IP', async () => {
    const pool = keyedPool()

    for (let i = 0; i < 10; i += 1) {
      await enforceAuthRateLimit(pool, post('/sign-in/email', { ip: '203.0.113.7' }))
    }
    expect(
      await enforceAuthRateLimit(pool, post('/sign-in/email', { ip: '203.0.113.7' }))
    ).toMatchObject({ status: 429 })
    expect(
      await enforceAuthRateLimit(pool, post('/sign-in/email', { ip: '198.51.100.9' }))
    ).toBeNull()
  })

  test('account buckets hash the email instead of storing PII', async () => {
    const pool = keyedPool()
    await enforceAuthRateLimit(
      pool,
      post('/sign-in/email', { body: { email: 'Alice@Example.com ' } })
    )

    expect(pool.keys.some((key) => key.startsWith('acct:email:'))).toBe(true)
    expect(pool.keys.some((key) => key.includes('alice@example.com'))).toBe(false)
    expect(pool.keys.some((key) => key.includes('Alice@Example.com'))).toBe(false)
  })

  test('authenticated endpoints get an independent session bucket', async () => {
    const pool = keyedPool()
    const cookie = { cookie: 'better-auth.session_token=session-token-for-alice' }

    for (let i = 0; i < 20; i += 1) {
      await enforceAuthRateLimit(pool, post('/sign-out', { ip: '203.0.113.7', headers: cookie }))
    }

    expect(
      await enforceAuthRateLimit(pool, post('/sign-out', { ip: '203.0.113.7', headers: cookie }))
    ).toMatchObject({ status: 429 })

    // Another session behind the same NAT retains its own budget.
    expect(
      await enforceAuthRateLimit(
        pool,
        post('/sign-out', {
          ip: '203.0.113.7',
          headers: { cookie: 'better-auth.session_token=session-token-for-bob' },
        })
      )
    ).toBeNull()
    expect(pool.keys.some((key) => key.startsWith('acct:session:'))).toBe(true)
  })

  test('fails open when the counter store is down instead of 500-ing auth', async () => {
    const pool = {
      query: vi.fn().mockRejectedValue(new Error('simulated DB outage')),
    } as unknown as Pool
    const err = vi.spyOn(console, 'error').mockImplementation(() => {})

    await expect(enforceAuthRateLimit(pool, post('/get-session'))).resolves.toBeNull()
    expect(err).toHaveBeenCalled()
    err.mockRestore()
  })
})

describe('boot configuration check', () => {
  test('warns loudly in production when clients cannot be identified', () => {
    vi.stubEnv('NODE_ENV', 'production')
    vi.stubEnv('TRUST_PROXY_HEADERS', '')
    vi.stubEnv('VERCEL', '')
    vi.stubEnv('VERCEL_ENV', '')
    const err = vi.spyOn(console, 'error').mockImplementation(() => {})

    expect(() => assertAuthRateLimitConfiguration()).not.toThrow()
    expect(err).toHaveBeenCalledWith(expect.stringContaining('TRUST_PROXY_HEADERS'))
  })

  test('stays quiet on Vercel, behind a trusted proxy, and in development', () => {
    const err = vi.spyOn(console, 'error').mockImplementation(() => {})

    vi.stubEnv('NODE_ENV', 'production')
    vi.stubEnv('TRUST_PROXY_HEADERS', '')
    vi.stubEnv('VERCEL', '1')
    assertAuthRateLimitConfiguration()

    vi.stubEnv('VERCEL', '')
    vi.stubEnv('TRUST_PROXY_HEADERS', 'true')
    assertAuthRateLimitConfiguration()

    vi.stubEnv('NODE_ENV', 'development')
    vi.stubEnv('TRUST_PROXY_HEADERS', '')
    assertAuthRateLimitConfiguration()

    expect(err).not.toHaveBeenCalled()
  })

  test('stays quiet during `next build`, which also runs as production', () => {
    vi.stubEnv('NODE_ENV', 'production')
    vi.stubEnv('NEXT_PHASE', 'phase-production-build')
    vi.stubEnv('TRUST_PROXY_HEADERS', '')
    vi.stubEnv('VERCEL', '')
    vi.stubEnv('VERCEL_ENV', '')
    const err = vi.spyOn(console, 'error').mockImplementation(() => {})

    assertAuthRateLimitConfiguration()
    expect(err).not.toHaveBeenCalled()
  })
})
