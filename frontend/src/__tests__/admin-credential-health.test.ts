import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin credential health metadata', () => {
    const component = read('../components/admin/AdminCredentialHealth.tsx')
    const adminPage = read('../app/admin/page.tsx')
    const apiClient = read('../lib/api-client.ts')

    it('calls the admin-only read-only credential health endpoint', () => {
        expect(apiClient).toContain('AdminCredentialHealthResponse')
        expect(apiClient).toContain('AdminCredentialProviderHealth')
        expect(apiClient).toContain('getAdminCredentialHealth')
        expect(apiClient).toContain('/admin/credentials/health')
        expect(component).toContain('getAdminCredentialHealth')
    })

    it('renders provider, configured, mode, status, validation, rotation and webhook metadata', () => {
        expect(component).toContain('Credential health')
        expect(component).toContain('Configured')
        expect(component).toContain('Mode')
        expect(component).toContain('Status')
        expect(component).toContain('Last validation')
        expect(component).toContain('Rotation')
        expect(component).toContain('Webhook verification')
        expect(component).toContain('last_validation_source')
        expect(component).toContain('last_successful_validation')
        expect(component).toContain('key_age_days')
        expect(component).toContain('rotation_due_at')
        expect(component).toContain('expires_at')
        expect(component).toContain('webhook_verification')
        expect(component).toContain('missing_components')
        expect(component).toContain('rotation_status')
    })

    it('renders rotation-due, missing, incomplete, failed and unverified states', () => {
        expect(component).toContain("missing: { label: 'Missing'")
        expect(component).toContain("incomplete: {")
        expect(component).toContain("validation_failed: {")
        expect(component).toContain("rotation_due: {")
        expect(component).toContain("expired: {")
        expect(component).toContain("configured_unverified: {")
        expect(component).toContain('Missing:')
    })

    it('renders load, error, empty and BYOK cohort suppression states', () => {
        expect(component).toContain('Loading credential health')
        expect(component).toContain('role="alert"')
        expect(component).toContain('No credential health rows are available.')
        expect(component).toContain('BYOK key hygiene')
        expect(component).toContain('minimum_cohort_size')
        expect(component).toContain('suppressed_provider_groups')
        expect(component).toContain('rotation_due_keys')
    })

    it('states that secret values are never returned or displayed', () => {
        expect(component).toContain('Never shows secret values')
        expect(component).toContain('prefixes, ciphertext, fingerprints, tokens or raw provider errors')
        expect(component).toContain('only presence booleans, timestamps and aggregate counts')
    })

    it('is mounted in the admin Operations tab', () => {
        expect(adminPage).toContain(
            "import AdminCredentialHealth from '@/components/admin/AdminCredentialHealth'",
        )
        expect(adminPage).toContain('<AdminCredentialHealth />')
        const operationsIndex = adminPage.indexOf("tab === 'operations'")
        const mountIndex = adminPage.indexOf('<AdminCredentialHealth />')
        expect(operationsIndex).toBeGreaterThan(-1)
        expect(mountIndex).toBeGreaterThan(operationsIndex)
    })

    it('never renders secret values, ciphertext, fingerprints, tokens or raw errors', () => {
        for (const forbidden of [
            'encrypted_key',
            'key_name',
            'ciphertext:',
            'fingerprint:',
            'dangerouslySetInnerHTML',
            'last_error',
            'raw_error',
            'api_key:',
            'apiKey:',
            'localStorage',
        ]) {
            expect(component).not.toContain(forbidden)
        }
    })
})
