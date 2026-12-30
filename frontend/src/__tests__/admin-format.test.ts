import { describe, expect, it } from 'vitest'
import { formatMoney } from '../components/admin/admin-format'

describe('admin money formatting', () => {
  it('does not throw for missing or invalid currency codes', () => {
    expect(formatMoney(1234, null)).toContain('1,234')
    expect(formatMoney(1234, undefined)).toContain('1,234')
    expect(formatMoney(1234, '')).toContain('1,234')
    expect(formatMoney(1234, 'usd')).toContain('1,234')
    expect(formatMoney(null, null)).toContain('0')
  })

  it('uses currency exponent for maximum fraction digits', () => {
    expect(formatMoney(1200, 'JPY')).not.toContain('.00')
    expect(formatMoney(4.5, 'KWD')).toContain('4.500')
    expect(formatMoney(1.5, 'BHD')).toContain('1.500')
  })
})
