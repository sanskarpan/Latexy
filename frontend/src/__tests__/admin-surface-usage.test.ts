import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin surface usage analytics', () => {
  const product = read('../components/admin/AdminProduct.tsx')
  const component = read('../components/admin/AdminSurfaceUsage.tsx')
  const apiClient = read('../lib/api-client.ts')
  const extensionBridge = read('../app/api/extension/entitlements/route.ts')
  const tuiClient = read('../../../packages/tui/src/lib/api-client.ts')
  const service = read('../../../backend/app/services/surface_usage_service.py')

  it('is mounted in the Product admin tab', () => {
    expect(product).toContain("import AdminSurfaceUsage from './AdminSurfaceUsage'")
    expect(product).toContain('<AdminSurfaceUsage />')
  })

  it('supports day, surface, plan and internal cohort controls', () => {
    expect(component).toContain('getAdminSurfaceUsage')
    expect(component).toContain('days')
    expect(component).toContain('surface')
    expect(component).toContain('plan')
    expect(component).toContain('AdminCohortToggle')
    expect(component).toContain('Public API')
    expect(component).toContain('Browser extension')
    expect(component).toContain('TUI')
    expect(component).toContain('const RANGES = [7, 30, 90, 365] as const')
    expect(component).toContain('{range}d')
  })

  it('shows surface cards, bounded routes, reconciliation and limitations', () => {
    expect(component).toContain('Public API reconciliation')
    expect(component).toContain('Lifetime authorization successes')
    expect(component).toContain('Instrumented surface requests')
    expect(component).toContain('Unattributed lifetime requests')
    expect(component).toContain('No pre-instrumentation history is fabricated or backfilled')
    expect(component).toContain('Bounded usage by canonical route')
    expect(component).toContain('quota_units')
    expect(component).toContain('metered_requests')
    expect(component).toContain('error_rate')
    expect(component).toContain('minimum_cohort_size')
    expect(component).toContain('role="alert"')
    expect(component).toContain('role="status"')
    expect(component).toContain('suppressed')
  })

  it('documents the aggregate privacy boundary and excludes raw identifiers', () => {
    expect(component).toContain('No key hashes or prefixes')
    expect(component).toContain('device id')
    expect(component).toContain('canonical route template')
    expect(component).not.toContain('key_hash')
    expect(component).not.toContain('key_prefix')
    expect(component).not.toContain('user_id')
    expect(component).not.toContain('ip_address')
    expect(component).not.toContain('user_agent')
    expect(service).toContain('MIN_COHORT_SIZE = 5')
    expect(service).toContain('MAX_BY_ROUTE = 50')
    expect(service).toContain('key hashes/prefixes')
  })

  it('wires the admin API and client hints for both non-web surfaces', () => {
    expect(apiClient).toContain('/admin/analytics/surface-usage')
    expect(apiClient).toContain('getAdminSurfaceUsage')
    expect(apiClient).toContain('AdminSurfaceUsageResponse')
    expect(apiClient).toContain('applyCohortQuery(qs, params?.include_internal)')
    expect(extensionBridge).toContain("'X-Latexy-Client': 'browser_extension'")
    expect(tuiClient).toContain("'X-Latexy-Client': 'tui'")
    expect(tuiClient).toContain('getBinary')
  })

  it('keeps the backend route admin-only with allowlisted query bounds', () => {
    const route = read('../../../backend/app/api/admin_surface_usage_routes.py')
    expect(route).toContain('/admin/analytics/surface-usage')
    expect(route).toContain('require_admin_actor')
    expect(route).toContain('le=365')
    expect(route).toContain('include_internal')
  })
})
