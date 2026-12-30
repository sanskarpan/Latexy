import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('campaign cost admin surface', () => {
  const growth = read('../components/admin/AdminGrowth.tsx')
  const component = read('../components/admin/AdminCampaignCosts.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('wires campaign costs into the Growth & Cost tab', () => {
    expect(growth).toContain("import AdminCampaignCosts from '@/components/admin/AdminCampaignCosts'")
    expect(growth).toContain('<AdminCampaignCosts days={days} />')
  })

  it('shows spend, first-touch attribution, ROI, suppression, and currency caveats', () => {
    expect(component).toContain('Campaign costs &amp; ROI')
    expect(component).toContain('First-touch only; multi-touch is not inferred')
    expect(component).toContain('Unattributed (not guessed)')
    expect(component).toContain('Suppressed')
    expect(component).toContain('Attributed signups')
    expect(component).toContain('Paid conversions')
    expect(component).toContain('Net revenue')
    expect(component).toContain('CAC')
    expect(component).toContain('ROAS')
    expect(component).toContain('Payback')
    expect(component).toContain('No FX conversion')
    expect(component).toContain('without proration')
    expect(component).toContain('correlational')
    expect(component).toContain('minimum_cohort_size')
    expect(component).not.toContain('user_email')
    expect(component).not.toContain('payment_method')
  })

  it('supports manual entry, correction with reason, delete, and bounded CSV import', () => {
    expect(component).toContain('Add cost entry')
    expect(component).toContain('Save correction')
    expect(component).toContain('Correction reason (required)')
    expect(component).toContain('Cost import CSV')
    expect(component).toContain('Import costs')
    expect(component).toContain('all-or-nothing')
    expect(component).toContain('max 100 rows')
    expect(component).toContain('parseCampaignCostCsv')
    expect(component).toContain('createAdminCampaignCost')
    expect(component).toContain('updateAdminCampaignCost')
    expect(component).toContain('deleteAdminCampaignCost')
    expect(component).toContain('importAdminCampaignCosts')
    expect(component).toContain('getAdminCampaignRoi')
  })

  it('formats minor units with currency exponents, shows CAC blank without spend, and flags range overlap', () => {
    expect(component).toContain('formatMinorMoney')
    expect(component).not.toContain('/ 100')
    expect(component).toContain('range_overlap')
    expect(component).toContain('cost_entries_extending_outside_range')
    expect(component).toContain('Cost period extends outside selected range')
    expect(component).toContain('Do not difference adjacent range totals')
  })

  it('pages cost entries with a total indicator for large lists', () => {
    expect(component).toContain('ENTRIES_PAGE_SIZE')
    expect(component).toContain('entriesTotal')
    expect(component).toContain('entriesOffset')
    expect(component).toContain('Showing ')
    expect(component).toContain('Previous')
    expect(component).toContain('Next')
    expect(component).toContain('offset,')
  })

  it('covers accessibility and prompt validation fixes', () => {
    expect(component).toContain('role="status"')
    expect(component).toContain('aria-live="polite"')
    expect(component).toContain('aria-label={`Edit cost entry for ${entry.campaign}')
    expect(component).toContain('aria-label={`Delete cost entry for ${entry.campaign}')
    expect(component).toContain('Deletion reason must be 3-500 characters')
    expect(component).toContain('campaignInputRef')
    expect(component).toContain('campaignInputRef.current?.focus()')
    expect(component).toContain('Do not include personal data')
    expect(component).toContain('cost-notes-pii-hint')
  })

  it('exposes typed admin campaign API endpoints', () => {
    expect(apiClient).toContain('/admin/analytics/campaign-costs')
    expect(apiClient).toContain('/admin/analytics/campaign-costs/import')
    expect(apiClient).toContain('/admin/analytics/campaign-roi')
    expect(apiClient).toContain('getAdminCampaignRoi')
    expect(apiClient).toContain('AdminCampaignCostReport')
    expect(apiClient).toContain('AdminCampaignCostEntry')
    expect(apiClient).toContain('currency_exponent')
    expect(apiClient).toContain('range_overlap')
  })
})
