import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

import {
  DIGILOCKER_VERIFIED_CAVEAT,
  DIGILOCKER_VERIFIED_LABEL,
  classifyDigiLockerTicketFailure,
  digiLockerCallbackErrorMessage,
  formatVerifiedAt,
} from '../lib/identity-verification'
import { safeOAuthAuthorizationUrl } from '../lib/oauth-navigation'

const CARD_SOURCE = readFileSync(
  new URL('../components/settings/IdentityVerificationCard.tsx', import.meta.url),
  'utf8',
)
const PAGE_SOURCE = readFileSync(
  new URL('../app/verify-identity/page.tsx', import.meta.url),
  'utf8',
)
const SETTINGS_SOURCE = readFileSync(
  new URL('../app/settings/page.tsx', import.meta.url),
  'utf8',
)
const API_CLIENT_SOURCE = readFileSync(
  new URL('../lib/api-client.ts', import.meta.url),
  'utf8',
)
const PRIVACY_SOURCE = readFileSync(
  new URL('../../../legal/privacy-policy.md', import.meta.url),
  'utf8',
)
const DOCS_SOURCE = readFileSync(
  new URL('../../../docs/IDENTITY_VERIFICATION.md', import.meta.url),
  'utf8',
)

const DIGILOCKER_ENDPOINT = {
  hostname: 'digilocker.meripehchaan.gov.in',
  pathname: '/public/oauth2/1/authorize',
}

describe('DigiLocker copy and helpers', () => {
  it('uses the Verified with DigiLocker label and non-endorsement caveat', () => {
    expect(DIGILOCKER_VERIFIED_LABEL).toBe('Verified with DigiLocker')
    expect(DIGILOCKER_VERIFIED_CAVEAT).toContain('not a background check')
    expect(DIGILOCKER_VERIFIED_CAVEAT).toContain('not a government endorsement')
  })

  it('formats verification timestamps and classifies expired tickets', () => {
    expect(formatVerifiedAt(null)).toBe('')
    expect(formatVerifiedAt('not-a-date')).toBe('')
    expect(formatVerifiedAt('2026-12-30T10:00:00Z')).not.toBe('')
    expect(classifyDigiLockerTicketFailure('HTTP 400: DigiLocker verification ticket is invalid or expired')).toBe('expired')
    expect(classifyDigiLockerTicketFailure('HTTP 502: DigiLocker verification failed')).toBe('error')
    expect(digiLockerCallbackErrorMessage('expired')).toContain('expired')
    expect(digiLockerCallbackErrorMessage('access_denied')).toContain('cancelled')
    expect(digiLockerCallbackErrorMessage('unavailable')).toContain('unavailable')
    expect(digiLockerCallbackErrorMessage('anything-else')).toContain('could not be completed')
  })

  it('accepts only the exact official https DigiLocker authorize host and path', () => {
    expect(
      safeOAuthAuthorizationUrl(
        'https://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize?state=opaque',
        DIGILOCKER_ENDPOINT,
      ),
    ).toBe('https://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize?state=opaque')

    for (const unsafe of [
      'http://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize?state=opaque',
      'https://evil.example/public/oauth2/1/authorize?state=opaque',
      'https://digilocker.meripehchaan.gov.in.evil.example/public/oauth2/1/authorize?state=opaque',
      'https://user:secret@digilocker.meripehchaan.gov.in/public/oauth2/1/authorize?state=opaque',
      'https://digilocker.meripehchaan.gov.in:444/public/oauth2/1/authorize?state=opaque',
      'https://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize/extra?state=opaque',
      'https://digilocker.meripehchaan.gov.in/public/oauth2/2/token',
      'javascript:alert(1)',
    ]) {
      expect(safeOAuthAuthorizationUrl(unsafe, DIGILOCKER_ENDPOINT)).toBeNull()
    }
  })
})

describe('IdentityVerificationCard source contract', () => {
  it('loads private status and hides when unconfigured or status is unavailable', () => {
    expect(CARD_SOURCE).toContain("'use client'")
    expect(CARD_SOURCE).toContain('apiClient\n      .getDigiLockerStatus()')
    expect(CARD_SOURCE).toContain('if (!status) return null')
    expect(CARD_SOURCE).toContain('if (!status.enabled && !status.verified) return null')
    expect(CARD_SOURCE).not.toContain('portfolio_visible')
  })

  it('shows verified_at plus unlink and never presents unverified state as verified', () => {
    expect(CARD_SOURCE).toContain('DIGILOCKER_VERIFIED_LABEL')
    expect(CARD_SOURCE).toContain('formatVerifiedAt(status.verified_at)')
    expect(CARD_SOURCE).toContain('apiClient.unlinkDigiLockerVerification()')
    expect(CARD_SOURCE).toContain('Unlink DigiLocker verification')
    expect(CARD_SOURCE).toContain('DIGILOCKER_VERIFIED_CAVEAT')
    expect(CARD_SOURCE).toContain('private to your Settings')
    expect(CARD_SOURCE).toContain('is not shown on your public')
    expect(CARD_SOURCE).toContain('status.verified ?')
  })

  it('validates returned authorization_url with the exact official host/path helper', () => {
    expect(CARD_SOURCE).toContain("import { safeOAuthAuthorizationUrl } from '@/lib/oauth-navigation'")
    expect(CARD_SOURCE).toContain('apiClient.startDigiLockerVerification()')
    expect(CARD_SOURCE).toContain('safeOAuthAuthorizationUrl(rawAuthorizationUrl, {')
    expect(CARD_SOURCE).toContain("hostname: 'digilocker.meripehchaan.gov.in'")
    expect(CARD_SOURCE).toContain("pathname: '/public/oauth2/1/authorize'")
    expect(CARD_SOURCE).not.toContain('window.open')
  })

  it('is mounted privately in Settings', () => {
    expect(SETTINGS_SOURCE).toContain("import IdentityVerificationCard from '@/components/settings/IdentityVerificationCard'")
    expect(SETTINGS_SOURCE).toContain('<IdentityVerificationCard />')
    expect(SETTINGS_SOURCE).toContain('<SecuritySettings />\n\n        <IdentityVerificationCard />')
  })
})

describe('verify-identity page source contract', () => {
  it('is an authenticated one-shot completion page', () => {
    expect(PAGE_SOURCE).toContain("'use client'")
    expect(PAGE_SOURCE).toContain('useSearchParams()')
    expect(PAGE_SOURCE).toContain('useRequireAuth()')
    expect(PAGE_SOURCE).toContain('const ranRef = useRef(false)')
    expect(PAGE_SOURCE).toContain('if (isPending || !session || ranRef.current) return')
    expect(PAGE_SOURCE).toContain('ranRef.current = true')
    expect(PAGE_SOURCE).toContain('apiClient\n      .completeDigiLockerVerification(ticket)')
    expect(PAGE_SOURCE).toContain('params.get(\'ticket\')')
  })

  it('handles verifying, success, expired and error states with a Settings link', () => {
    expect(PAGE_SOURCE).toContain("type Status = 'verifying' | 'success' | 'expired' | 'error'")
    expect(PAGE_SOURCE).toContain("status === 'verifying'")
    expect(PAGE_SOURCE).toContain("status === 'success'")
    expect(PAGE_SOURCE).toContain("status === 'expired'")
    expect(PAGE_SOURCE).toContain("status === 'error'")
    expect(PAGE_SOURCE).toContain('DIGILOCKER_VERIFIED_LABEL')
    expect(PAGE_SOURCE).toContain('DIGILOCKER_VERIFIED_CAVEAT')
    expect(PAGE_SOURCE).toContain('classifyDigiLockerTicketFailure(errorMessage)')
    expect(PAGE_SOURCE).toContain('href="/settings"')
    expect(PAGE_SOURCE).toContain('Back to Settings')
    expect(PAGE_SOURCE).not.toContain('localStorage')
  })

  it('does not call completion without a ticket or on callback error', () => {
    expect(PAGE_SOURCE).toContain('if (urlError) {')
    expect(PAGE_SOURCE).toContain('if (!ticket) {')
    expect(PAGE_SOURCE).toContain('digiLockerCallbackErrorMessage(urlError)')
  })
})

describe('API client and documentation contracts', () => {
  it('exposes DigiLocker status/connect/complete/unlink methods and types', () => {
    expect(API_CLIENT_SOURCE).toContain('export interface DigiLockerStatusResponse')
    expect(API_CLIENT_SOURCE).toContain('export interface DigiLockerCompleteResponse')
    expect(API_CLIENT_SOURCE).toContain("this.request<DigiLockerStatusResponse>('/identity/digilocker/status'")
    expect(API_CLIENT_SOURCE).toContain("this.request<OAuthStartResponse>('/identity/digilocker/connect', { method: 'POST' })")
    expect(API_CLIENT_SOURCE).toContain("this.request<DigiLockerCompleteResponse>('/identity/digilocker/complete'")
    expect(API_CLIENT_SOURCE).toContain("body: JSON.stringify({ ticket })")
    expect(API_CLIENT_SOURCE).toContain("this.request('/identity/digilocker', { method: 'DELETE' }")
  })

  it('documents privacy, data minimization and operator kill switch', () => {
    expect(PRIVACY_SOURCE).toContain('DigiLocker identity verification')
    expect(PRIVACY_SOURCE).toContain('HMAC-SHA256')
    expect(PRIVACY_SOURCE).toContain('not shown on public portfolios')
    expect(PRIVACY_SOURCE).toContain('unlink')
    expect(DOCS_SOURCE).toContain('DIGILOCKER_ENABLED')
    expect(DOCS_SOURCE).toContain('identity_verifications')
    expect(DOCS_SOURCE).toContain('not a background check and not a government endorsement')
    expect(DOCS_SOURCE).toContain('Kill switch')
  })
})
