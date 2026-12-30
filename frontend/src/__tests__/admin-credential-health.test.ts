import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { ProviderRow } from '../components/admin/AdminCredentialHealth'
import type { AdminCredentialProviderHealth } from '../lib/api-client'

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
        expect(component).toContain('usage_evidence')
        expect(component).toContain('invalid_rotation_metadata')
        expect(component).toContain('invalid_expiry_metadata')
        expect(component).toContain('Usage evidence')
        expect(apiClient).toContain('AdminCredentialUsageEvidence')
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

    it('renders provider row with honest unverified webhook, usage evidence and invalid metadata note', () => {
        const row: AdminCredentialProviderHealth = {
            provider: 'dodo',
            display_name: 'Dodo Payments',
            category: 'billing',
            configured: true,
            mode: 'live',
            status: 'configured_unverified',
            components: [
                { name: 'api_key', configured: true },
                { name: 'webhook_key', configured: true },
            ],
            missing_components: [],
            last_successful_validation: null,
            last_validation_source: 'none',
            last_validation_failure: null,
            recent_failure_count: 0,
            failure_classes: [],
            usage_evidence: {
                available: true,
                window_days: 30,
                success_count: 3,
                error_count: 1,
                error_classes: [{ class: 'webhook_handler_failure', count: 1 }],
                note: 'Handler outcomes are informational only.',
            },
            webhook_verification: {
                status: 'configured',
                configured: true,
                last_verified_at: null,
            },
            rotation: {
                rotated_at: null,
                key_age_days: null,
                rotation_due_at: null,
                rotation_due: false,
                rotation_status: 'unknown',
                rotation_source: 'unknown',
                max_age_days: 90,
                expires_at: null,
                expired: false,
            },
            invalid_rotation_metadata: true,
            invalid_expiry_metadata: false,
        }
        const html = renderToStaticMarkup(createElement(ProviderRow, { row }))
        expect(html).toContain('Configured, unverified')
        expect(html).toContain('Usage evidence')
        expect(html).toContain('3 ok')
        expect(html).toContain('webhook_handler_failure: 1')
        expect(html).toContain('Handler outcomes are informational only.')
        expect(html).toContain('Invalid rotation metadata ignored')
        expect(html).not.toContain('Failed')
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
