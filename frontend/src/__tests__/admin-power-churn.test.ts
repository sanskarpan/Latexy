import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin power vs churned cohort comparison', () => {
  const product = read('../components/admin/AdminProduct.tsx')
  const component = read('../components/admin/AdminPowerChurn.tsx')
  const apiClient = read('../lib/api-client.ts')
  const service = read('../../../backend/app/services/admin_power_churn_service.py')
  const docs = read('../../../docs/admin/power-churn-cohorts.md')

  it('is mounted in the Product admin tab', () => {
    expect(product).toContain("import AdminPowerChurn from './AdminPowerChurn'")
    expect(product).toContain('<AdminPowerChurn />')
  })

  it('exposes 7/30/90 metric windows, plan, internal toggle, definitions and caveats', () => {
    expect(component).toContain('getAdminPowerChurn')
    expect(component).toContain('const RANGES = [7, 30, 90] as const')
    expect(component).toContain('{range}d')
    expect(component).toContain('AdminCohortToggle')
    expect(component).toContain('power_churn_v1')
    expect(component).toContain('84-day')
    expect(component).toContain('90')
    expect(component).toContain('30-day')
    expect(component).toContain('Feature breadth')
    expect(component).toContain('Feature depth')
    expect(component).toContain('Activation speed')
    expect(component).toContain('Plan mix')
    expect(component).toContain('AI usage')
    expect(component).toContain('Exports')
    expect(component).toContain('Support signals')
    expect(component).toContain('Wilson')
    expect(component).toContain('Newcombe')
    expect(component).toContain('descriptive only')
    expect(component).toContain('no causal claims')
    expect(component).toContain('minimum_cohort_size')
    expect(component).toContain('suppressed')
    expect(component).toContain('role="alert"')
    expect(component).toContain('role="status"')
  })

  it('keeps the cohort report aggregate-only and hides private fields', () => {
    expect(component).not.toContain('user_id')
    expect(component).not.toContain('user_email')
    expect(component).not.toContain('note_body')
    expect(component).toContain('no note or email content')
    expect(service).toContain('MIN_COHORT_SIZE = 5')
    expect(service).toContain('POWER_LOOKBACK_DAYS = 84')
    expect(service).toContain('POWER_MIN_ACTIVE_WEEKS = 5')
    expect(service).toContain('POWER_MIN_FEATURES = 3')
    expect(service).toContain('CHURN_PAID_CANCELLATION_LOOKBACK_DAYS = 90')
    expect(service).toContain('CHURN_INACTIVITY_DAYS = 30')
    expect(service).toContain('canonical_feature_expression')
    expect(service).toContain('wilson_interval')
    expect(service).toContain('newcombe_difference_interval')
  })

  it('wires typed admin API and cohort query helper', () => {
    expect(apiClient).toContain('/admin/analytics/power-churn')
    expect(apiClient).toContain('getAdminPowerChurn')
    expect(apiClient).toContain('AdminPowerChurnResponse')
    expect(apiClient).toContain('applyCohortQuery(qs, params?.include_internal)')
  })

  it('publishes the versioned definition document and admin route', () => {
    expect(docs).toContain('power_churn_v1')
    expect(docs).toContain('84-day')
    expect(docs).toContain('90 days')
    expect(docs).toContain('30-day')
    expect(docs).toContain('Newcombe')
    expect(docs).toContain('Wilson')
    expect(docs).toContain('causal')
    const route = read('../../../backend/app/api/admin_power_churn_routes.py')
    expect(route).toContain('/admin/analytics/power-churn')
    expect(route).toContain('require_admin_actor')
  })
})
