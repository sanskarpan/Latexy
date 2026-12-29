import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin provider status feeds', () => {
  const component = read('../components/admin/AdminProviderStatus.tsx')
  const operations = read('../components/admin/AdminOperations.tsx')
  const adminPage = read('../app/admin/page.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('wires the cached provider status endpoint through the API client and operations UI', () => {
    expect(apiClient).toContain('AdminProviderStatusValue')
    expect(apiClient).toContain('AdminProviderIncident')
    expect(apiClient).toContain('AdminProviderStatusEntry')
    expect(apiClient).toContain('AdminProviderStatusResponse')
    expect(apiClient).toContain('getAdminProviderStatuses')
    expect(apiClient).toContain("'/admin/operations/providers'")
    expect(component).toContain('getAdminProviderStatuses')
    expect(component).toContain('Operational')
    expect(component).toContain('Degraded')
    expect(component).toContain('Outage')
    expect(component).toContain('Maintenance')
    expect(component).toContain('Unknown')
    expect(component).toContain('status unknown')
    expect(operations).toContain(
      "import AdminProviderStatus from '@/components/admin/AdminProviderStatus'",
    )
    expect(operations).toContain('<AdminProviderStatus refreshKey={refreshKey} />')
    expect(adminPage).toContain(
      "import AdminProviderStatus from '@/components/admin/AdminProviderStatus'",
    )
    expect(adminPage).toContain('<AdminProviderStatus />')
  })

  it('renders provider status, last checked time, details and incident links', () => {
    expect(component).toContain('Provider status')
    expect(component).toContain('last_checked')
    expect(component).toContain('last_success')
    expect(component).toContain('Last checked')
    expect(component).toContain('incidents')
    expect(component).toContain('incident.title')
    expect(component).toContain('incident.url')
    expect(component).toContain('statusClass')
    expect(component).toContain('feed_unavailable')
    expect(component).toContain('unavailable')
    expect(component).toContain('DETAIL_LABEL')
    expect(component).toContain('target="_blank"')
    expect(component).toContain('rel="noreferrer"')
    expect(component).toContain('/^https:\\/\\//i')
    expect(component).toContain('isMissingEndpoint')
    expect(component).toContain('if (unavailable) return null')
  })

  it('keeps provider status read-only with no credentials or customer data', () => {
    for (const forbidden of [
      'REDIS_PASSWORD',
      'CELERY_BROKER_URL',
      'MINIO_SECRET_KEY',
      'DODO_API_KEY',
      'RESEND_API_KEY',
      'DATABASE_URL',
      'latex_content',
      'customer_email',
      'localStorage',
      'sessionStorage',
      'document.cookie',
    ]) {
      expect(component).not.toContain(forbidden)
    }
    expect(operations).toContain('<AdminProviderStatus refreshKey={refreshKey} />')
  })
})
