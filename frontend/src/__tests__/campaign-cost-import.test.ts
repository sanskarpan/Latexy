import { describe, expect, it } from 'vitest'
import { MAX_CAMPAIGN_COST_IMPORT_ROWS, parseCampaignCostCsv } from '@/lib/campaign-cost-import'
import { currencyExponent, isSupportedCurrency } from '@/lib/currency'
import { formatMinorMoney } from '../components/admin/admin-format'

describe('campaign cost CSV parser', () => {
  it('parses a header plus allowlisted rows and normalizes labels/currency', () => {
    const parsed = parseCampaignCostCsv(
      [
        'campaign,source,period_start,period_end,spend_minor,currency,notes',
        'Launch-2026,Google,2026-12-01,2026-12-07,500000,usd,"search, brand"',
        'retarget,meta,2026-12-01,2026-12-07,25000,,',
      ].join('\n'),
    )
    expect(parsed.errors).toEqual([])
    expect(parsed.rows).toHaveLength(2)
    expect(parsed.rows[0]).toEqual({
      campaign: 'launch-2026',
      source: 'google',
      period_start: '2026-12-01',
      period_end: '2026-12-07',
      spend_minor: 500000,
      currency: 'USD',
      notes: 'search, brand',
    })
    expect(parsed.rows[1]).toMatchObject({
      campaign: 'retarget',
      source: 'meta',
      currency: 'INR',
      notes: null,
    })
  })

  it('rejects free-form/PII labels, bad dates, invalid spend and bad currencies', () => {
    expect(
      parseCampaignCostCsv(
        'person@example.com,google,2026-12-01,2026-12-07,1000,INR,',
      ).errors[0],
    ).toContain('campaign')
    expect(
      parseCampaignCostCsv(
        'launch,https://evil.example,2026-12-01,2026-12-07,1000,INR,',
      ).errors[0],
    ).toContain('source')
    expect(
      parseCampaignCostCsv('launch,google,2026-12-08,2026-12-07,1000,INR,').errors[0],
    ).toContain('period_end')
    expect(
      parseCampaignCostCsv('launch,google,2026-12-01,2026-12-07,0,INR,').errors[0],
    ).toContain('spend_minor')
    expect(
      parseCampaignCostCsv('launch,google,2026-12-01,2026-12-07,1000,XXX,').errors[0],
    ).toContain('currency')
    expect(
      parseCampaignCostCsv('launch,google,2026-12-01,2026-12-07,1000,ZZZ,').errors[0],
    ).toContain('currency')
  })

  it('formats minor amounts using ISO currency exponents (JPY 0, KWD/BHD 3)', () => {
    expect(currencyExponent('JPY')).toBe(0)
    expect(currencyExponent('KRW')).toBe(0)
    expect(currencyExponent('KWD')).toBe(3)
    expect(currencyExponent('BHD')).toBe(3)
    expect(currencyExponent('INR')).toBe(2)
    expect(isSupportedCurrency('ZZZ')).toBe(false)
    expect(isSupportedCurrency('jpy')).toBe(true)

    const jpy = formatMinorMoney(1200, 'JPY')
    expect(jpy).toContain('1,200')
    expect(jpy).not.toContain('.00')
    const kwd = formatMinorMoney(4500, 'KWD')
    expect(kwd).toContain('4.500')
    const bhd = formatMinorMoney(1500, 'BHD')
    expect(bhd).toContain('1.500')
    expect(formatMinorMoney(null, 'INR')).toBe('—')
  })

  it('bounds imports to 100 rows and requires at least one row', () => {
    const lines = Array.from(
      { length: MAX_CAMPAIGN_COST_IMPORT_ROWS + 1 },
      () => 'launch,google,2026-12-01,2026-12-07,1000,INR,',
    )
    const parsed = parseCampaignCostCsv(lines.join('\n'))
    expect(parsed.rows).toHaveLength(MAX_CAMPAIGN_COST_IMPORT_ROWS)
    expect(parsed.errors.join(' ')).toContain('limited to 100 rows')
    expect(parseCampaignCostCsv('   ').errors).toContain('Paste at least one cost row')
  })
})
