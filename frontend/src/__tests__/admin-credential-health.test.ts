import { describe, expect, it } from 'vitest'
import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { ProviderRow } from '../components/admin/AdminCredentialHealth'
import type { AdminCredentialProviderHealth } from '../lib/api-client'

describe('admin credential health metadata', () => {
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
})
