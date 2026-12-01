/**
 * Shared, atomic per-client rate limiting for the Better Auth endpoints.
 *
 * Why this exists instead of Better Auth's own limiter:
 *
 * 1. `storage: 'memory'` keeps counters in a per-process Map, so on a
 *    multi-instance / serverless deployment the limit is silently divided by
 *    the instance count.
 * 2. Better Auth's storage interface cannot be made safe under concurrency:
 *    it *reads* the counter in `onRequestRateLimit` and only *writes* it back
 *    in `onResponseRateLimit`, so N concurrent requests all read the same
 *    pre-burst count and all pass the check. Any `customStorage` doing a
 *    read-modify-write also loses updates. A 60-way concurrent burst against
 *    /request-password-reset therefore delivered 60 emails and left the
 *    counter at 1.
 *
 * So the gate runs *in front of* `auth.handler` (see app/api/auth/[...all])
 * and does check-and-increment in a single atomic statement — one
 * `INSERT ... ON CONFLICT DO UPDATE ... RETURNING`, which Postgres serialises
 * per row. The post-increment count is what we compare against the limit, so
 * concurrency cannot let more than `max` requests through a window.
 *
 * Failure mode is deliberately open: if the counter store is unavailable we
 * log and let the request through. Rate limiting is a mitigation, not an
 * authentication control — a DB blip must not 500 sign-in, sign-out and
 * get-session (Better Auth's own database storage wrapper swallows errors for
 * exactly this reason).
 *
 * The `auth_rate_limit` table is created by Alembic migration 0036; this
 * module never issues DDL on the request path.
 *
 * ## Client identity
 *
 * Buckets must be per client, not per product. Two deployment shapes are
 * supported, and forwarding headers are believed only when the ingress that
 * wrote them is known:
 *
 * - Vercel overwrites `X-Forwarded-For`, `X-Real-IP` and
 *   `X-Vercel-Forwarded-For` with its own view of the client, so the
 *   Vercel-written header is trustworthy even though the deployed frontend has
 *   no `TRUST_PROXY_HEADERS` setting. This is the production shape that
 *   previously collapsed to one global `untrusted-proxy` bucket.
 * - Self-hosted deployments behind the bundled nginx set
 *   `TRUST_PROXY_HEADERS=true`; nginx overwrites `X-Real-IP` with
 *   `$remote_addr` and appends the real peer to `X-Forwarded-For`, so only
 *   that last hop is used.
 *
 * Everywhere else a caller can rotate `X-Forwarded-For` freely, so forwarding
 * headers are ignored and unknown clients share a bucket. That is the safe
 * direction: an unknown IP is exactly what an attacker would engineer, and a
 * shared bucket still enforces a limit. `assertAuthRateLimitConfiguration`
 * makes this misconfiguration loud at boot.
 *
 * ## Per-IP and per-account
 *
 * A single IP can be a NAT for an office, a school or a carrier. Keying only on
 * IP lets one client exhaust everyone else's budget, so paths that identify an
 * account also get a second, independent bucket:
 *
 * - email/password and password-reset endpoints key on the submitted email
 *   (hashed before storage so the counter table contains no PII);
 * - authenticated endpoints key on a hash of the Better Auth session/2FA
 *   cookie, which keeps one NAT from locking unrelated sessions out.
 *
 * Both buckets must pass. The IP bucket bounds abuse from one network while
 * the account bucket bounds targeted credential stuffing / reset mail bombs
 * regardless of how many IPs the attacker uses.
 *
 * Server-only — never import from a Client Component.
 */

import { createHash } from 'node:crypto'
import { isIP } from 'node:net'

import { Pool } from 'pg'

const RATE_LIMIT_TABLE = 'auth_rate_limit'

export interface RateLimitRule {
  /** Window length in seconds. */
  window: number
  /** Max requests per window, per client IP, per path. */
  max: number
  /**
   * Max requests per window for one account/email/session principal. Omitted
   * for read-only or unauthenticated paths that have no stable principal.
   */
  accountMax?: number
}

/**
 * Applies to every auth path without a more specific rule below.
 *
 * The IP budget is deliberately larger than the account budget: it exists to
 * stop one network hammering the endpoint, not to cap every user behind a
 * shared NAT. The account bucket below still bounds a single target.
 */
export const DEFAULT_RULE: RateLimitRule = { window: 60, max: 60, accountMax: 20 }

/**
 * Path-specific rules. The first matching prefix wins.
 *
 * Mail-sending endpoints keep a tight, independent per-account budget (5/hour)
 * while the per-IP budget is large enough that a shared NAT can recover
 * several real accounts (10/hour). The credential endpoints mirror Better
 * Auth's own built-in 10s/3 default per account, with a wider per-IP budget so
 * a few users behind one address do not block each other.
 */
export const RATE_LIMIT_RULES: ReadonlyArray<{ prefix: string; rule: RateLimitRule }> = [
  // A single protected-page transition can legitimately trigger several
  // session reads (layout, page and auth-aware clients), and shared/NATed
  // clients must not lose their session after navigating through the app.
  // Keep this read-only endpoint bounded, but give it a substantially larger
  // budget than credential-changing routes. There is no account bucket: the
  // caller may not have a session yet.
  { prefix: '/get-session', rule: { window: 60, max: 300 } },
  { prefix: '/request-password-reset', rule: { window: 3600, max: 10, accountMax: 5 } },
  { prefix: '/forget-password', rule: { window: 3600, max: 10, accountMax: 5 } },
  { prefix: '/send-verification-email', rule: { window: 3600, max: 10, accountMax: 5 } },
  { prefix: '/email-otp/send-verification-otp', rule: { window: 3600, max: 10, accountMax: 5 } },
  { prefix: '/email-otp/request-password-reset', rule: { window: 3600, max: 10, accountMax: 5 } },
  { prefix: '/sign-in', rule: { window: 10, max: 10, accountMax: 3 } },
  { prefix: '/sign-up', rule: { window: 10, max: 10, accountMax: 3 } },
  { prefix: '/change-password', rule: { window: 10, max: 10, accountMax: 3 } },
  { prefix: '/change-email', rule: { window: 10, max: 10, accountMax: 3 } },
]

/** Resolve the rule for a normalised auth path (e.g. "/sign-in/email"). */
export function resolveRule(path: string): RateLimitRule {
  for (const { prefix, rule } of RATE_LIMIT_RULES) {
    if (path === prefix || path.startsWith(`${prefix}/`)) return rule
  }
  return DEFAULT_RULE
}

/**
 * The auth path a request targets, relative to the Better Auth base path
 * ("/api/auth"). Returns "/" for the base path itself.
 */
export function authPathFromUrl(url: string, basePath = '/api/auth'): string {
  const { pathname } = new URL(url)
  const rest = pathname.startsWith(basePath) ? pathname.slice(basePath.length) : pathname
  const trimmed = rest.replace(/\/+$/, '')
  return trimmed || '/'
}

/**
 * True when a trusted reverse proxy terminates client connections in front of
 * this process, so its forwarding headers may be believed. Shipped as `true`
 * in every manifest that puts the bundled nginx in front of us; mirrors the
 * backend's `TRUST_PROXY_HEADERS` setting.
 */
function trustProxyHeaders(): boolean {
  return (process.env.TRUST_PROXY_HEADERS || '').trim().toLowerCase() === 'true'
}

/** True when this process is serving from Vercel (build and runtime). */
function onVercel(): boolean {
  return (process.env.VERCEL || '').trim() === '1' || Boolean((process.env.VERCEL_ENV || '').trim())
}

export type AuthRateLimitDeployment = 'vercel' | 'trusted-proxy' | 'direct'

/**
 * Where this process sits relative to its client connections. Exported so the
 * boot check (and tests) can reason about the configuration without parsing
 * headers.
 */
export function authRateLimitDeployment(): AuthRateLimitDeployment {
  if (onVercel()) return 'vercel'
  if (trustProxyHeaders()) return 'trusted-proxy'
  return 'direct'
}

/**
 * Normalise one forwarding-header hop to a canonical IP string.
 *
 * Forwarding headers occasionally carry a port (`1.2.3.4:5678`), an IPv6
 * bracket, or an IPv6 zone id. Values that are not real IPs are rejected
 * instead of being stored as bucket keys, so a caller cannot smuggle arbitrary
 * text into the counter table.
 */
function normalizeIp(raw: string | null | undefined): string | null {
  let value = raw?.trim()
  if (!value) return null
  if (value.startsWith('"') && value.endsWith('"')) value = value.slice(1, -1).trim()

  if (value.startsWith('[')) {
    const end = value.indexOf(']')
    if (end === -1) return null
    value = value.slice(1, end)
  } else if (isIP(value) === 0) {
    // IPv4 with a port, e.g. "203.0.113.7:443".
    const ipv4WithPort = /^(\d{1,3}(?:\.\d{1,3}){3}):\d+$/.exec(value)
    if (ipv4WithPort) value = ipv4WithPort[1]
  }

  const zone = value.indexOf('%')
  if (zone !== -1) value = value.slice(0, zone)

  value = value.toLowerCase()
  return isIP(value) === 4 || isIP(value) === 6 ? value : null
}

/**
 * The trustworthy hop in a comma-separated forwarding chain is the LAST
 * entry: both nginx's `$proxy_add_x_forwarded_for` and a Vercel-fronted proxy
 * append their own view to whatever the client supplied. Taking the first
 * entry is exactly the spoofable behaviour this module must avoid. If the last
 * hop is malformed, reject the whole header rather than falling back to a
 * client-supplied earlier hop.
 */
function lastForwardedIp(value: string | null | undefined): string | null {
  if (!value) return null
  const hops = value
    .split(',')
    .map((hop) => hop.trim())
    .filter(Boolean)
  return hops.length > 0 ? normalizeIp(hops[hops.length - 1]) : null
}

/**
 * Client IP bucket key.
 *
 * On Vercel, prefer `X-Vercel-Forwarded-For` (Vercel's own view, not
 * overwritten by a CDN in front of Vercel), then `X-Real-IP` and
 * `X-Forwarded-For`, all of which Vercel overwrites for direct clients.
 *
 * Behind our nginx, prefer `X-Real-IP`: nginx sets it from `$remote_addr`,
 * which fully OVERWRITES whatever the client sent. If it is absent, fall back
 * to the last `X-Forwarded-For` hop.
 *
 * Untrusted requests that nonetheless carry a forwarding header share one
 * bucket: Node's request object gives a route handler no peer address, so
 * there is nothing else left to key on, and a shared bucket is the safe
 * direction. Falling back to a single bucket rather than skipping the limit is
 * deliberate — an unknown IP is exactly what an attacker would engineer.
 */
export function clientIp(headers: Headers): string {
  const deployment = authRateLimitDeployment()

  if (deployment === 'vercel') {
    const vercelForwarded = lastForwardedIp(headers.get('x-vercel-forwarded-for'))
    if (vercelForwarded) return vercelForwarded
    const realIp = normalizeIp(headers.get('x-real-ip'))
    if (realIp) return realIp
    const forwarded = lastForwardedIp(headers.get('x-forwarded-for'))
    if (forwarded) return forwarded
  } else if (deployment === 'trusted-proxy') {
    const realIp = normalizeIp(headers.get('x-real-ip'))
    if (realIp) return realIp
    const forwarded = lastForwardedIp(headers.get('x-forwarded-for'))
    if (forwarded) return forwarded
  } else if (
    headers.get('x-forwarded-for') ||
    headers.get('x-real-ip') ||
    headers.get('x-vercel-forwarded-for')
  ) {
    return 'untrusted-proxy'
  }

  return 'unknown'
}

/** Email-bearing Better Auth endpoints, whose account bucket is the email. */
const EMAIL_PRINCIPAL_PATHS = [
  '/sign-in/email',
  '/sign-up/email',
  '/request-password-reset',
  '/forget-password',
  '/email-otp/send-verification-otp',
  '/email-otp/request-password-reset',
] as const

/** Better Auth cookies that identify an authenticated/pending-2FA principal. */
const PRINCIPAL_COOKIES = [
  'better-auth.session_token',
  '__Secure-better-auth.session_token',
  'better-auth.two_factor',
  '__Secure-better-auth.two_factor',
] as const

function matchesPathPrefix(path: string, prefix: string): boolean {
  return path === prefix || path.startsWith(`${prefix}/`)
}

function digestPrincipal(value: string): string {
  return createHash('sha256').update(value).digest('hex')
}

/** Read the submitted email (if any) without consuming the auth handler's body. */
async function submittedEmail(request: Request, path: string): Promise<string | null> {
  if (request.method !== 'POST') return null
  if (!EMAIL_PRINCIPAL_PATHS.some((prefix) => matchesPathPrefix(path, prefix))) return null

  // Do not clone/parse an arbitrarily large body just to derive a bucket key.
  const contentLength = Number(request.headers.get('content-length') || '0')
  if (Number.isFinite(contentLength) && contentLength > 64 * 1024) return null

  try {
    const body = (await request.clone().json()) as unknown
    if (!body || typeof body !== 'object') return null
    const email = (body as { email?: unknown }).email
    if (typeof email !== 'string') return null
    const normalized = email.trim().toLowerCase()
    return normalized.length > 0 && normalized.length <= 320 ? normalized : null
  } catch {
    return null
  }
}

/** Read the first matching auth cookie without trusting or logging its value. */
function principalCookie(headers: Headers): string | null {
  const cookieHeader = headers.get('cookie')
  if (!cookieHeader) return null

  for (const part of cookieHeader.split(';')) {
    const separator = part.indexOf('=')
    if (separator === -1) continue
    const name = part.slice(0, separator).trim()
    if (!(PRINCIPAL_COOKIES as readonly string[]).includes(name)) continue
    let value = part.slice(separator + 1).trim()
    try {
      value = decodeURIComponent(value)
    } catch {
      // Keep the raw value; an invalid escape is still a stable bucket key.
    }
    if (value) return `${name}=${value}`
  }
  return null
}

/**
 * The second bucket for paths whose rule has `accountMax`. Returns a hashed
 * `acct:` key so the counter table never stores an email address or a session
 * token.
 */
async function accountBucket(request: Request, path: string): Promise<string | null> {
  const email = await submittedEmail(request, path)
  if (email) return `acct:email:${digestPrincipal(email)}`

  const cookie = principalCookie(request.headers)
  if (cookie) return `acct:session:${digestPrincipal(cookie)}`

  return null
}

/**
 * Atomically bump the fixed-window counter for `key` and report the result.
 *
 * `last_request` is the window *start*, not the last hit, so a client cannot
 * keep a window alive by hammering it; the window expires a fixed `window`
 * seconds after the first request in it.
 */
export async function consume(
  pool: Pool,
  key: string,
  rule: RateLimitRule,
  now: number = Date.now()
): Promise<{ count: number; windowStart: number }> {
  const windowMs = rule.window * 1000
  const { rows } = await pool.query<{ count: number; last_request: string }>(
    `INSERT INTO ${RATE_LIMIT_TABLE} (key, count, last_request)
     VALUES ($1, 1, $2)
     ON CONFLICT (key) DO UPDATE SET
       count = CASE WHEN $2 - ${RATE_LIMIT_TABLE}.last_request >= $3
                    THEN 1 ELSE ${RATE_LIMIT_TABLE}.count + 1 END,
       last_request = CASE WHEN $2 - ${RATE_LIMIT_TABLE}.last_request >= $3
                    THEN $2 ELSE ${RATE_LIMIT_TABLE}.last_request END
     RETURNING count, last_request`,
    [key, now, windowMs]
  )
  return { count: rows[0].count, windowStart: Number(rows[0].last_request) }
}

/** Counters are meaningless once their window has long passed; drop rows that
 *  have not been touched in a day so the table cannot grow without bound. */
const RETENTION_MS = 24 * 60 * 60 * 1000
const PRUNE_INTERVAL_MS = 60 * 60 * 1000

let lastPrune = 0

function maybePrune(pool: Pool, now: number): void {
  if (now - lastPrune < PRUNE_INTERVAL_MS) return
  lastPrune = now
  // Fire-and-forget: housekeeping must never delay or fail a request.
  pool
    .query(`DELETE FROM ${RATE_LIMIT_TABLE} WHERE last_request < $1`, [now - RETENTION_MS])
    .catch((err) => console.error('[auth] rate-limit prune failed', err))
}

function tooManyRequests(retryAfterSeconds: number): Response {
  const retryAfter = Math.max(1, retryAfterSeconds)
  return new Response(
    JSON.stringify({
      message: 'Too many requests. Please try again later.',
      code: 'RATE_LIMITED',
      retryAfter,
    }),
    {
      status: 429,
      statusText: 'Too Many Requests',
      headers: {
        'Content-Type': 'application/json',
        'Cache-Control': 'no-store',
        'Retry-After': String(retryAfter),
        // Kept for callers built against the previous response shape.
        'X-Retry-After': String(retryAfter),
      },
    }
  )
}

/**
 * Boot-time preflight for the client-IP configuration.
 *
 * `direct` means forwarding headers are ignored, so every caller shares one
 * bucket — correct for a single-process local dev server, but a product-wide
 * self-DoS in production. Warn loudly instead of throwing: rate limiting is a
 * mitigation, and a misconfigured deployment must still be able to sign users
 * in while an operator fixes the ingress setting.
 */
export function assertAuthRateLimitConfiguration(): void {
  const deployment = authRateLimitDeployment()
  if (deployment !== 'direct') return
  if (process.env.NODE_ENV !== 'production' || process.env.NEXT_PHASE === 'phase-production-build')
    return

  console.error(
    '[auth] Auth rate limiting cannot identify clients: TRUST_PROXY_HEADERS is not "true" ' +
      'and this process is not on Vercel, so every caller shares one bucket. Set ' +
      'TRUST_PROXY_HEADERS=true only when directly behind the bundled nginx (or another ' +
      'proxy that overwrites X-Real-IP), or serve the frontend on Vercel.'
  )
}

/**
 * Gate one auth request. Returns a 429 Response when the caller is over
 * either its IP or account budget, or `null` to let the request proceed
 * (including when the counter store is unavailable — see the fail-open note at
 * the top of this file).
 */
export async function enforceAuthRateLimit(pool: Pool, request: Request): Promise<Response | null> {
  const path = authPathFromUrl(request.url)
  const rule = resolveRule(path)
  const now = Date.now()
  const ip = clientIp(request.headers)

  try {
    const ipResult = await consume(pool, `ip:${ip}|${path}`, rule, now)
    maybePrune(pool, now)
    if (ipResult.count > rule.max) {
      return tooManyRequests(Math.ceil((ipResult.windowStart + rule.window * 1000 - now) / 1000))
    }

    if (rule.accountMax !== undefined) {
      const account = await accountBucket(request, path)
      if (account) {
        const accountRule: RateLimitRule = { window: rule.window, max: rule.accountMax }
        const accountResult = await consume(pool, `${account}|${path}`, accountRule, now)
        if (accountResult.count > accountRule.max) {
          return tooManyRequests(
            Math.ceil((accountResult.windowStart + accountRule.window * 1000 - now) / 1000)
          )
        }
      }
    }

    return null
  } catch (err) {
    console.error('[auth] rate-limit store unavailable, allowing request', err)
    return null
  }
}
