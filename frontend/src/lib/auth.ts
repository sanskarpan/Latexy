/**
 * Better Auth server configuration.
 *
 * - Adapter: pg (uses existing DATABASE_URL)
 * - User table: "users" (our existing table, with field mapping for snake_case columns)
 * - Providers: email/password + Google + GitHub (social providers activate only when env vars are set)
 * - Session / account / verification tables: created by the Better Auth migration (see alembic/versions/)
 *
 * This module is server-only — never import it in Client Components.
 */

import { betterAuth } from 'better-auth'
import { twoFactor } from 'better-auth/plugins'
import { createAuthMiddleware } from 'better-auth/api'
import { deleteSessionCookie } from 'better-auth/cookies'
import { passkey } from '@better-auth/passkey'
import { Pool } from 'pg'
import { assertAuthRateLimitConfiguration } from './auth-rate-limit'
import { assertEmailTransportConfigured, sendEmail } from './email'
import { handlePasskeyTwoFactorAfterHook } from './passkey-two-factor'
import { oidcConfiguration, readAdditionalTrustedOrigins } from './oidc-config'
import { createInstitutionalOidcPlugin } from './oidc-provider'
import { getConfiguredSocialProviders } from './social-provider-config'

const APP_URL = process.env.BETTER_AUTH_URL || 'http://localhost:5180'
const AUTH_ERROR_URL = `${APP_URL.replace(/\/$/, '')}/login`

/**
 * WebAuthn is origin-bound. Keep the relying-party configuration explicit in
 * production, while still making the two supported local dev ports usable.
 * PASSKEY_ORIGINS is a comma-separated allow-list so a domain cutover can be
 * rolled out without invalidating credentials registered on the old origin.
 */
function readPasskeyOrigins(): string[] {
  const configured = (process.env.PASSKEY_ORIGINS || '')
    .split(',')
    .map((origin) => origin.trim().replace(/\/$/, ''))
    .filter(Boolean)
  if (configured.length > 0) {
    for (const origin of configured) {
      let parsed: URL
      try {
        parsed = new URL(origin)
      } catch {
        throw new Error('PASSKEY_ORIGINS must contain valid absolute origin URLs.')
      }
      if (!['http:', 'https:'].includes(parsed.protocol) || parsed.pathname !== '/' || parsed.search || parsed.hash) {
        throw new Error('PASSKEY_ORIGINS must contain origin-only http(s) URLs.')
      }
      if (process.env.NODE_ENV === 'production' && parsed.protocol !== 'https:') {
        throw new Error('PASSKEY_ORIGINS must use HTTPS in production.')
      }
    }
    return configured
  }

  const normalizedAppUrl = APP_URL.replace(/\/$/, '')
  let appUrl: URL
  try { appUrl = new URL(normalizedAppUrl) } catch { throw new Error('BETTER_AUTH_URL must be a valid absolute URL for passkey setup.') }
  if (!['http:', 'https:'].includes(appUrl.protocol) || appUrl.pathname !== '/' || appUrl.search || appUrl.hash) {
    throw new Error('BETTER_AUTH_URL must be an origin-only http(s) URL for passkey setup.')
  }
  if (process.env.NODE_ENV === 'production' && appUrl.protocol !== 'https:') {
    throw new Error('BETTER_AUTH_URL must use HTTPS in production for passkeys.')
  }
  const origins = new Set<string>([normalizedAppUrl])
  if (process.env.NODE_ENV !== 'production') {
    origins.add('http://localhost:5180')
    origins.add('http://localhost:3000')
  }
  return [...origins]
}

function readPasskeyRpId(): string {
  const configured = process.env.PASSKEY_RP_ID?.trim()
  const candidate = configured || (() => {
    try { return new URL(APP_URL).hostname } catch { throw new Error('BETTER_AUTH_URL must be a valid absolute URL for passkey setup.') }
  })()
  // rpID is a hostname (or a registrable suffix), never a URL, path, or port.
  if (!/^[a-z0-9.-]+$/i.test(candidate) || candidate.includes('..') || candidate.startsWith('.') || candidate.endsWith('.')) {
    throw new Error('PASSKEY_RP_ID must be a valid hostname, not a URL or path.')
  }
  return candidate
}

const PASSKEY_RP_ID = readPasskeyRpId()
const PASSKEY_ORIGINS = readPasskeyOrigins()


/** Shared connection pool — also used by the auth rate-limit gate. */
export const pool = new Pool({
  connectionString: process.env.DATABASE_URL,
})

/**
 * Resolve the Better Auth signing secret. There is NO hardcoded fallback: a
 * well-known default secret would let anyone forge session cookies/tokens. In
 * production a missing secret is fatal; in development we derive a stable,
 * process-local placeholder and warn loudly.
 */
function getAuthSecret(): string {
  const secret = process.env.BETTER_AUTH_SECRET
  if (secret) return secret
  // `next build` runs with NODE_ENV=production but should not require runtime
  // secrets; only fail at actual runtime (serving), not during the build phase.
  const isBuildPhase = process.env.NEXT_PHASE === 'phase-production-build'
  if (process.env.NODE_ENV === 'production' && !isBuildPhase) {
    throw new Error('BETTER_AUTH_SECRET is required in production and has no default.')
  }
  console.warn('[auth] BETTER_AUTH_SECRET is not set — using an insecure development-only secret.')
  return 'dev-only-insecure-secret-do-not-use-in-production'
}

/**
 * Where the browser lands after Better Auth's GET /api/auth/verify-email has
 * consumed the token.
 *
 * That endpoint redirects to the bare `callbackURL` on success (the token is
 * spent and stripped) and to `callbackURL` + `&error=CODE` on failure — so the
 * landing page cannot tell the two apart from the absence of a token. The
 * explicit `verified=1` marker is that signal; see app/verify-email/page.tsx.
 */
export const VERIFY_EMAIL_CALLBACK = '/verify-email?verified=1'

/**
 * Point a Better Auth verification link at our verify-email result page.
 * Applied centrally so every sender (sign-up auto-send, the in-app resend
 * banner) gets the same landing page. Exported for tests.
 */
export function withVerifyEmailCallback(url: string): string {
  const link = new URL(url)
  link.searchParams.set('callbackURL', VERIFY_EMAIL_CALLBACK)
  return link.toString()
}

// A production deploy with no mail transport can still sign users up, but the
// verification / reset mail it promises them never leaves the box — and the
// per-send throw is swallowed by Better Auth's background-task wrapper, so the
// misconfiguration is otherwise invisible until a customer reports it. Fail at
// boot instead, the same way a missing BETTER_AUTH_SECRET does.
assertEmailTransportConfigured()

// A production deploy that cannot identify its clients still serves auth, but
// every caller shares one rate-limit bucket (the exact failure this module was
// shipped to prevent). This check is intentionally a warning, not a throw:
// availability must not depend on a deployment knob.
assertAuthRateLimitConfiguration()

export const auth = betterAuth({
  database: pool,

  // Map to our existing "users" table with snake_case columns
  // NOTE: Better Auth 1.x uses "modelName" (not "tableName")
  user: {
    modelName: 'users',
    fields: {
      emailVerified: 'email_verified',
      image: 'avatar_url',
      createdAt: 'created_at',
      updatedAt: 'updated_at',
    },
  },

  // Our users.id column is type UUID — generate proper UUIDs
  advanced: {
    database: {
      generateId: () => crypto.randomUUID(),
    },
  },

  // Email + password sign-in
  emailAndPassword: {
    enabled: true,
    minPasswordLength: 8,
    // Soft verification: never block sign-in on an unverified email.
    requireEmailVerification: false,
    // Password reset — provider-agnostic. `url` already carries the token and
    // the caller's `redirectTo` (our /reset-password page). Degrades to a
    // in-memory dev preview when RESEND_API_KEY is unset (see lib/email.ts).
    sendResetPassword: async ({ user, url }) => {
      await sendEmail({
        to: user.email,
        subject: 'Reset your Latexy password',
        text: `Reset your password using this link: ${url}`,
        html: resetPasswordEmail(url),
        link: url,
        category: 'auth_password_reset',
      })
    },
    // A password reset is the standard remediation after a credential leak, so
    // it has to invalidate every session an attacker may already hold —
    // otherwise a stolen better-auth.session_token stays usable for its full
    // 7-day lifetime after the victim "secures" the account.
    revokeSessionsOnPasswordReset: true,
  },

  // Soft email verification — built, not blocking. Sent automatically on
  // sign-up; users can also re-request via the in-app banner.
  emailVerification: {
    sendOnSignUp: true,
    autoSignInAfterVerification: true,
    sendVerificationEmail: async ({ user, url }) => {
      const link = withVerifyEmailCallback(url)
      await sendEmail({
        to: user.email,
        subject: 'Verify your Latexy email',
        text: `Verify your email using this link: ${link}`,
        html: verifyEmailTemplate(link),
        link,
        category: 'auth_verification',
      })
    },
  },

  // The authoritative cross-instance limiter is the atomic Postgres gate in
  // front of `auth.handler` (lib/auth-rate-limit.ts). Better Auth's built-in
  // limiter is intentionally disabled: it is per-process/read-then-write and
  // its single global 20/minute budget can lock an authenticated user out of
  // `get-session` during ordinary navigation even though sensitive endpoints
  // already have tighter, atomic path-specific budgets in the outer gate.
  rateLimit: {
    enabled: false,
  },

  // Social OAuth providers — only active when both client ID + secret are provided
  socialProviders: getConfiguredSocialProviders(),

  plugins: [
    ...(oidcConfiguration
      ? [createInstitutionalOidcPlugin(oidcConfiguration, APP_URL)]
      : []),
    twoFactor({
      issuer: 'Latexy',
      // OAuth/passkey-only users have no password to provide. Better Auth
      // still requires one automatically when a credential account exists.
      allowPasswordless: true,
      // Keep this explicit: backup codes must never be stored as plaintext,
      // even if Better Auth changes its plugin default in a future release.
      backupCodeOptions: {
        storeBackupCodes: 'encrypted',
      },
      // `users` is an existing snake_case application table. Plugin schema
      // overrides are column-name strings (not field descriptors).
      schema: {
        user: {
          fields: {
            twoFactorEnabled: 'two_factor_enabled',
          },
        },
      },
      // Account lockout is intentionally enabled and bounded across all 2FA
      // methods. This protects the pending challenge as well as the account.
      accountLockout: {
        enabled: true,
        maxFailedAttempts: 10,
        durationSeconds: 15 * 60,
      },
      twoFactorCookieMaxAge: 10 * 60,
      trustDeviceMaxAge: 30 * 24 * 60 * 60,
    }),
    passkey({
      rpID: PASSKEY_RP_ID,
      rpName: 'Latexy',
      origin: PASSKEY_ORIGINS,
    }),
  ],

  // Better Auth's two-factor plugin intercepts password sign-in, but the
  // passkey plugin creates a session directly and does not run that hook. If
  // the account has TOTP enabled, turn that just-created session into the
  // same signed, short-lived challenge used by the built-in TOTP endpoints.
  // This keeps the gate in the server session-issuance path; the browser only
  // navigates to the challenge page after the server confirms the session was
  // withheld.
  hooks: {
    after: createAuthMiddleware(async (ctx) =>
      handlePasskeyTwoFactorAfterHook(ctx, () => deleteSessionCookie(ctx, true))),
  },

  secret: getAuthSecret(),
  baseURL: process.env.BETTER_AUTH_URL || 'http://localhost:5180',
  // Better Auth's native fallback is `${baseURL}/error`, which is a generic
  // page and drops the sign-in form. Keep failures on our safe login surface;
  // OAuth requests that supplied errorCallbackURL still override this.
  onAPIError: {
    errorURL: AUTH_ERROR_URL,
  },

  // Trust requests from both the frontend and the FastAPI backend.
  // Includes the custom domain + the Vercel deployment URL so auth keeps
  // working during/after the domain cutover regardless of BETTER_AUTH_URL.
  trustedOrigins: [
    process.env.BETTER_AUTH_URL || 'http://localhost:5180',
    process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8030',
    'https://latexy.xyz',
    'https://www.latexy.xyz',
    'https://latexy-frontend-tau.vercel.app',
    ...readAdditionalTrustedOrigins(),
  ],

  // Session configuration
  session: {
    expiresIn: 60 * 60 * 24 * 7, // 7 days
    updateAge: 60 * 60 * 24,     // refresh if used within 1 day of expiry
  },

  // The passkey plugin's built-in delete/update endpoints use an ordinary
  // session middleware. Add a server-side freshness gate so a stolen but old
  // session cannot silently remove or rename a login credential. Also prevent
  // deleting the last available login method for passwordless accounts.
})

// ─── Email templates ─────────────────────────────────────────────────────────

function emailShell(heading: string, body: string, cta: { href: string; label: string }): string {
  return `<!doctype html><html><body style="margin:0;background:#09090b;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#09090b;padding:32px 0;">
    <tr><td align="center">
      <table role="presentation" width="480" cellpadding="0" cellspacing="0" style="background:#111113;border:1px solid rgba(255,255,255,0.08);border-radius:16px;overflow:hidden;">
        <tr><td style="padding:32px 32px 8px;">
          <div style="font-size:13px;letter-spacing:0.16em;text-transform:uppercase;color:#fb923c;font-weight:600;">Latexy</div>
          <h1 style="margin:16px 0 8px;font-size:22px;line-height:1.3;color:#fafafa;">${heading}</h1>
          <p style="margin:0 0 24px;font-size:14px;line-height:1.6;color:#a1a1aa;">${body}</p>
          <a href="${cta.href}" style="display:inline-block;background:linear-gradient(135deg,#fb923c,#f97316);color:#0a0a0a;font-weight:600;font-size:14px;text-decoration:none;padding:12px 24px;border-radius:10px;">${cta.label}</a>
          <p style="margin:24px 0 0;font-size:12px;line-height:1.6;color:#71717a;">If the button doesn't work, copy and paste this link into your browser:<br><span style="color:#a1a1aa;word-break:break-all;">${cta.href}</span></p>
        </td></tr>
        <tr><td style="padding:20px 32px;border-top:1px solid rgba(255,255,255,0.06);">
          <p style="margin:0;font-size:12px;color:#52525b;">If you didn't request this, you can safely ignore this email.</p>
        </td></tr>
      </table>
    </td></tr>
  </table>
</body></html>`
}

function resetPasswordEmail(url: string): string {
  return emailShell(
    'Reset your password',
    'We received a request to reset your Latexy password. Click the button below to choose a new one. This link expires in 1 hour.',
    { href: url, label: 'Reset password' },
  )
}

function verifyEmailTemplate(url: string): string {
  return emailShell(
    'Verify your email',
    'Confirm your email address to secure your Latexy account and unlock the full experience.',
    { href: url, label: 'Verify email' },
  )
}
