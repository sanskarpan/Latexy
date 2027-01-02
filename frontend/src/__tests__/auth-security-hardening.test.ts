import QRCode from 'qrcode'
import { describe, expect, it } from 'vitest'
import { validatePasskeyName } from '../lib/passkey-security'

describe('B58 authentication security contract', () => {
  it('rejects hostile passkey names at the boundary and normalizes safe names', () => {
    expect(validatePasskeyName('  MacBook Pro  ')).toEqual({ name: 'MacBook Pro' })
    expect(validatePasskeyName('')).toHaveProperty('error')
    expect(validatePasskeyName('x'.repeat(81))).toHaveProperty('error')
    expect(validatePasskeyName('safe\u0000name')).toHaveProperty('error')
    expect(validatePasskeyName('safe\u007fname')).toHaveProperty('error')
    expect(validatePasskeyName('\ud800')).toHaveProperty('error')
    expect(validatePasskeyName('é'.repeat(80))).toEqual({ name: 'é'.repeat(80) })
    expect(validatePasskeyName('😀'.repeat(80))).toHaveProperty('error')
    expect(validatePasskeyName(null)).toHaveProperty('error')
  })

  it('renders the TOTP enrollment payload as a real PNG QR code', async () => {
    const dataUrl = await QRCode.toDataURL('otpauth://totp/Latexy:test@example.invalid?secret=REDACTED', {
      errorCorrectionLevel: 'M',
      margin: 1,
      width: 220,
    })
    expect(dataUrl).toMatch(/^data:image\/png;base64,/)
  })
})
