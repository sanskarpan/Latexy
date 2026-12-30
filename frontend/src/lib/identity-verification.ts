/**
 * Shared copy and failure classification for the private DigiLocker identity
 * verification pilot (#1343). Verification is never advertised as a public
 * portfolio badge and is never described as a background check or government
 * endorsement.
 */

export const DIGILOCKER_VERIFIED_LABEL = 'Verified with DigiLocker'

export const DIGILOCKER_VERIFIED_CAVEAT =
  'This confirms your DigiLocker-issued identity document. It is not a background check and not a government endorsement.'

export function formatVerifiedAt(value: string | null | undefined): string {
  if (!value) return ''
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return ''
  return parsed.toLocaleDateString(undefined, {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  })
}

export function digiLockerCallbackErrorMessage(error: string | null): string {
  switch (error) {
    case 'access_denied':
      return 'DigiLocker authorization was cancelled.'
    case 'expired':
      return 'This verification link has expired. Start again from Settings.'
    case 'unavailable':
      return 'DigiLocker verification is temporarily unavailable. Please try again later.'
    case 'missing_code':
    case 'missing_state':
    case 'invalid_state':
      return 'This verification response is invalid or has expired. Start again from Settings.'
    default:
      return 'DigiLocker verification could not be completed. Please try again from Settings.'
  }
}

export function classifyDigiLockerTicketFailure(message: string): 'expired' | 'error' {
  const normalized = (message || '').toLowerCase()
  if (
    normalized.includes('expired') ||
    normalized.includes('invalid or expired') ||
    normalized.includes('http 400') ||
    normalized.includes('http 410')
  ) {
    return 'expired'
  }
  return 'error'
}
