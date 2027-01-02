import { describe, expect, it } from 'vitest'

import {
  DIGILOCKER_VERIFIED_CAVEAT,
  DIGILOCKER_VERIFIED_LABEL,
  classifyDigiLockerTicketFailure,
  digiLockerCallbackErrorMessage,
  formatVerifiedAt,
} from '../lib/identity-verification'
import { safeOAuthAuthorizationUrl } from '../lib/oauth-navigation'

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
