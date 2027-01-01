// @vitest-environment jsdom
import { readFileSync } from 'node:fs'
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
    getAdminPostHogCdpStatus: vi.fn(),
    disableAdminPostHogCdpDestination: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))

import AdminPostHogCdp, {
    isPostHogCdpNotConfiguredError,
} from '@/components/admin/AdminPostHogCdp'
import type {
    AdminPostHogCdpDestinationDisableResult,
    AdminPostHogCdpStatus,
} from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')
const repoRead = (path: string) => read(`../../../${path}`)

const VALID_DEST = '11111111-1111-4111-8111-111111111111'
const OTHER_DEST = '22222222-2222-4222-8222-222222222222'

const readyResult: AdminPostHogCdpStatus = {
    status: 'configured',
    enabled: true,
    configured: true,
    privacy_api_key_configured: true,
    project_id: '756020',
    api_host: 'https://us.posthog.com',
    approved_destination_ids: [VALID_DEST],
    approved_destination_count: 1,
    approved_destinations_valid: true,
    config_error: null,
    missing: [],
    required_env: [
        'POSTHOG_CDP_ENABLED',
        'POSTHOG_PRIVACY_API_KEY',
        'POSTHOG_CDP_APPROVED_DESTINATION_IDS',
    ],
    privacy_key_repr_hidden: true,
    broad_admin_key_used_for_writes: false,
    destinations_status: 'ok',
    destinations_error_code: null,
    destinations: [
        {
            id: VALID_DEST,
            name: 'Warehouse',
            type: 'destination',
            enabled: true,
            approved: true,
            updated_at: '2026-12-02T00:00:00Z',
            delivery: {
                status: 'ok',
                series: [
                    { name: 'succeeded', points: 2, total: 7, last: 4 },
                    { name: 'failed', points: 1, total: 2, last: 2 },
                ],
                total: 9,
                points: 3,
                succeeded: 7,
                failed: 2,
                filtered: 0,
            },
        },
        {
            id: OTHER_DEST,
            name: 'Unreviewed CRM',
            type: 'destination',
            enabled: false,
            approved: false,
            updated_at: null,
            delivery: {
                status: 'unknown',
                series: [],
                total: null,
                points: 0,
                succeeded: null,
                failed: null,
                filtered: null,
                reason_code: 'metrics_unavailable',
            },
        },
    ],
    fallback_url: 'https://us.posthog.com/project/756020/pipeline/destinations',
    lifecycle_events: [
        { event: 'backend_signup', properties: ['provider', 'surface'] },
        {
            event: 'backend_payment_succeeded',
            properties: ['amount', 'currency', 'plan_key', 'provider', 'surface'],
        },
        { event: 'backend_account_deletion_completed', properties: [] },
    ],
    queue: {
        pending: 2,
        processing: 1,
        completed: 8,
        failed: 1,
        total: 12,
        oldest_pending_age_seconds: 120,
        oldest_processing_age_seconds: 45,
        oldest_failed_age_seconds: 3600,
        last_error_code: 'upstream_error',
    },
    generated_at: '2026-12-30T00:00:00+00:00',
    read_only: false,
    destination_setup: 'operator_only',
    destination_control: 'approved_disable',
    secrets_exposed: false,
}

const disabledResult: AdminPostHogCdpStatus = {
    ...readyResult,
    destinations: readyResult.destinations.map((destination) =>
        destination.id === VALID_DEST
            ? {
                  ...destination,
                  enabled: false,
                  updated_at: '2026-12-31T00:00:00Z',
              }
            : destination,
    ),
}

function findButton(container: HTMLElement, label: string): HTMLButtonElement | null {
    return (
        (Array.from(container.querySelectorAll('button')).find(
            (button) => button.textContent?.trim() === label,
        ) as HTMLButtonElement | undefined) ?? null
    )
}

function setTextValue(element: HTMLTextAreaElement, value: string) {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')?.set
    setter?.call(element, value)
    element.dispatchEvent(new Event('input', { bubbles: true }))
}

async function flushAsync() {
    await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0))
    })
}

describe('admin PostHog CDP status panel (#2172)', () => {
    it('renders config, destinations, lifecycle taxonomy, metrics and queue', () => {
        const html = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: { status: 'ready', result: readyResult },
            }),
        )
        expect(html).toContain('PostHog CDP propagation')
        expect(html).toContain('Configured')
        expect(html).toContain('Warehouse')
        expect(html).toContain('Approved')
        expect(html).toContain('Unreviewed CRM')
        expect(html).toContain('Unapproved')
        expect(html).toContain('3 points')
        expect(html).toContain('7d failed: 2')
        expect(html).toContain('review destination')
        expect(html).toContain('7d succeeded: 7')
        expect(html).toContain('succeeded 7')
        expect(html).toContain('failed 2')
        expect(html).toContain('Unavailable')
        expect(html).toContain('Reason: metrics_unavailable')
        expect(html).not.toContain('7d failed: 0')
        expect(html).toContain('Unknown')
        expect(html).toContain('backend_signup')
        expect(html).toContain('upstream_error')
        expect(html).toContain('Oldest pending')
        expect(html).toContain('>Disable</button>')
        expect(html).not.toContain('Confirm disable')
        expect(html).toContain(
            'href="https://us.posthog.com/project/756020/pipeline/destinations"',
        )
        expect(html).toContain('Operator-only boundary')
        expect(html).toContain('Approved destinations can be disabled')
        expect(html).not.toContain('<input')
        expect(html).not.toContain('<form')
        expect(html).not.toContain('type="url"')
        expect(html).not.toContain('<iframe')
    })

    it('renders disabled/not-configured and retryable error states', () => {
        const disabled = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: {
                    status: 'ready',
                    result: {
                        ...readyResult,
                        status: 'disabled',
                        enabled: false,
                        configured: false,
                        privacy_api_key_configured: false,
                        approved_destination_count: 0,
                        approved_destinations_valid: true,
                        missing: ['POSTHOG_CDP_ENABLED', 'POSTHOG_PRIVACY_API_KEY'],
                        destinations_status: 'not_configured',
                        destinations: [],
                    },
                },
            }),
        )
        expect(disabled).toContain('CDP propagation is disabled')
        expect(disabled).toContain('POSTHOG_CDP_ENABLED')
        expect(disabled).toContain('Destination projection')

        const notConfigured = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: { status: 'not_configured' },
            }),
        )
        expect(notConfigured).toContain('PostHog CDP propagation is not configured')
        expect(
            isPostHogCdpNotConfiguredError({ detail: { code: 'not_configured' } }),
        ).toBe(true)
        expect(isPostHogCdpNotConfiguredError(new Error('HTTP 502: upstream_error'))).toBe(
            false,
        )

        const error = renderToStaticMarkup(
            createElement(AdminPostHogCdp, {
                initialState: { status: 'error', error: 'HTTP 502: status failed' },
            }),
        )
        expect(error).toContain('CDP status unavailable')
        expect(error).toContain('Retry')
        expect(error).toContain('HTTP 502: status failed')
    })

    it('shows disable control only for approved and enabled destinations', async () => {
        const result: AdminPostHogCdpStatus = {
            ...readyResult,
            destinations: [
                readyResult.destinations[0],
                { ...readyResult.destinations[1], enabled: true },
                {
                    ...readyResult.destinations[0],
                    id: '33333333-3333-4333-8333-333333333333',
                    name: 'Approved but off',
                    enabled: false,
                },
            ],
        }
        const container = document.createElement('div')
        const root = createRoot(container)
        ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
        await act(async () => {
            root.render(
                createElement(AdminPostHogCdp, {
                    initialState: { status: 'ready', result },
                }),
            )
        })
        const destinationTable = Array.from(container.querySelectorAll('table')).find(
            (table) =>
                table.querySelector('caption')?.textContent?.includes(
                    'PostHog CDP destination status',
                ),
        )
        expect(destinationTable).toBeDefined()
        const rows = Array.from(destinationTable!.querySelectorAll('tbody tr'))
        const warehouseRow = rows.find((row) => row.textContent?.includes('Warehouse'))
        const unapprovedRow = rows.find((row) => row.textContent?.includes('Unreviewed CRM'))
        const disabledRow = rows.find((row) => row.textContent?.includes('Approved but off'))
        expect(warehouseRow).toBeDefined()
        expect(unapprovedRow).toBeDefined()
        expect(disabledRow).toBeDefined()
        expect(findButton(warehouseRow as HTMLElement, 'Disable')).not.toBeNull()
        expect(findButton(unapprovedRow as HTMLElement, 'Disable')).toBeNull()
        expect(findButton(disabledRow as HTMLElement, 'Disable')).toBeNull()
        expect(unapprovedRow?.textContent).toContain('Operator-only')
        await act(async () => {
            root.unmount()
        })
        container.remove()
    })

    it('wires the admin operations surface, API client and docs without credential inputs', () => {
        const page = read('../app/admin/page.tsx')
        const component = read('../components/admin/AdminPostHogCdp.tsx')
        const apiClient = read('../lib/api-client.ts')
        const route = repoRead('backend/app/api/admin_posthog_controls_routes.py')
        const service = repoRead('backend/app/services/posthog_cdp_service.py')
        const docs = repoRead('docs/POSTHOG.md')

        expect(page).toContain("import AdminPostHogCdp from '@/components/admin/AdminPostHogCdp'")
        expect(page).toContain('{canAdmin && (')
        expect(page).toContain('<AdminPostHogCdp />')
        expect(page).toMatch(/<AdminLazyMount[^>]*>\s*<AdminPostHogCdp \/>/)
        expect(apiClient).toContain('getAdminPostHogCdpStatus')
        expect(apiClient).toContain('disableAdminPostHogCdpDestination')
        expect(apiClient).toContain('/admin/posthog/cdp/status')
        expect(apiClient).toContain('/admin/posthog/cdp/destinations')
        expect(component).toContain('getAdminPostHogCdpStatus')
        expect(component).toContain('disableAdminPostHogCdpDestination')
        expect(component).toContain('Confirm disable')
        expect(component).toContain('reason')
        expect(component).toContain('role="status"')
        expect(component).toContain('role="alert"')
        expect(component).not.toContain('window.confirm')
        expect(component).not.toContain('<input')
        expect(component).not.toContain('<form')
        expect(component).not.toContain('dangerouslySetInnerHTML')
        expect(component).not.toContain('api_key =')
        expect(route).toContain('admin.posthog.cdp.status')
        expect(route).toContain('admin.posthog.cdp.destination.disable')
        expect(route).toContain('posthog_cdp_destination')
        expect(route).toContain('Cache-Control')
        expect(service).toContain('CDP_LIFECYCLE_EVENTS')
        expect(service).toContain('POSTHOG_PRIVACY_API_KEY')
        expect(service).toContain('disable_approved_destination')
        expect(service).not.toContain('POSTHOG_PERSONAL_API_KEY')
        expect(docs).toContain('Lifecycle-only CDP exports and privacy propagation (issue #2172)')
        expect(docs).toContain('Operator destination-side deletion caveat')
        expect(docs).toContain('Admin CDP status and destination disable')
        expect(docs).toContain('hog_function:read')
        expect(docs).toContain('hog_function:write')
        expect(docs).toContain('posthog.cdp_propagation')
    })
})

describe('admin PostHog CDP destination disable interactions', () => {
    let container: HTMLDivElement
    let root: Root

    beforeEach(() => {
        container = document.createElement('div')
        document.body.appendChild(container)
        root = createRoot(container)
        ;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true
        api.getAdminPostHogCdpStatus.mockReset()
        api.disableAdminPostHogCdpDestination.mockReset()
    })

    afterEach(async () => {
        await act(async () => {
            root.unmount()
        })
        container.remove()
    })

    async function renderReady(result: AdminPostHogCdpStatus = readyResult) {
        await act(async () => {
            root.render(
                createElement(AdminPostHogCdp, {
                    initialState: { status: 'ready', result },
                }),
            )
        })
    }

    async function openConfirmation() {
        const trigger = findButton(container, 'Disable')
        expect(trigger).not.toBeNull()
        await act(async () => {
            trigger!.click()
        })
        return container.querySelector('textarea') as HTMLTextAreaElement | null
    }

    it('opens an inline confirmation with reason focus, validates the reason and restores focus on cancel', async () => {
        await renderReady()
        const textarea = await openConfirmation()
        expect(textarea).not.toBeNull()
        expect(document.activeElement).toBe(textarea)
        expect(container.textContent).toContain('Disable approved destination')
        expect(findButton(container, 'Confirm disable')).not.toBeNull()
        expect(findButton(container, 'Cancel')).not.toBeNull()
        expect(api.disableAdminPostHogCdpDestination).not.toHaveBeenCalled()

        await act(async () => {
            findButton(container, 'Confirm disable')!.click()
        })
        expect(api.disableAdminPostHogCdpDestination).not.toHaveBeenCalled()
        const alert = container.querySelector('[role="alert"]')
        expect(alert?.textContent).toContain('at least 3 characters')
        expect(document.activeElement).toBe(textarea)

        await act(async () => {
            setTextValue(textarea!, 'x')
        })
        await act(async () => {
            findButton(container, 'Confirm disable')!.click()
        })
        expect(api.disableAdminPostHogCdpDestination).not.toHaveBeenCalled()
        expect(container.querySelector('[role="alert"]')?.textContent).toContain(
            'at least 3 characters',
        )

        const trigger = findButton(container, 'Cancel')
        await act(async () => {
            trigger!.click()
        })
        expect(container.querySelector('textarea')).toBeNull()
        expect(container.textContent).not.toContain('Confirm disable')
        const disableButton = findButton(container, 'Disable')
        expect(disableButton).not.toBeNull()
        expect(document.activeElement).toBe(disableButton)
    })

    it('submits the reason, shows pending status, refreshes status and focuses success status', async () => {
        let resolveDisable: (value: AdminPostHogCdpDestinationDisableResult) => void = () => {}
        const pending = new Promise<AdminPostHogCdpDestinationDisableResult>((resolve) => {
            resolveDisable = resolve
        })
        api.disableAdminPostHogCdpDestination.mockReturnValue(pending)
        api.getAdminPostHogCdpStatus.mockResolvedValue(disabledResult)
        const confirmSpy = vi.spyOn(window, 'confirm')

        await renderReady()
        const textarea = await openConfirmation()
        await act(async () => {
            setTextValue(textarea!, '  Disable for incident 2172  ')
        })
        await act(async () => {
            findButton(container, 'Confirm disable')!.click()
        })
        expect(api.disableAdminPostHogCdpDestination).toHaveBeenCalledWith(
            VALID_DEST,
            'Disable for incident 2172',
            true,
        )
        expect(container.querySelector('[role="status"]')?.textContent).toContain(
            'Disabling destination',
        )
        expect(findButton(container, 'Confirm disable')?.disabled).toBe(true)
        expect(findButton(container, 'Cancel')?.disabled).toBe(true)
        expect(confirmSpy).not.toHaveBeenCalled()

        await act(async () => {
            resolveDisable({
                id: VALID_DEST,
                enabled: false,
                changed: true,
                updated_at: '2026-12-31T00:00:00Z',
            })
        })
        await flushAsync()

        expect(api.getAdminPostHogCdpStatus).toHaveBeenCalledTimes(1)
        expect(container.querySelector('textarea')).toBeNull()
        const successStatus = Array.from(container.querySelectorAll('[role="status"]')).find(
            (element) => element.textContent?.includes('Disabled PostHog destination'),
        )
        expect(successStatus).toBeDefined()
        expect(successStatus?.textContent).toContain('audited')
        expect(document.activeElement).toBe(successStatus)
        const warehouseRow = Array.from(container.querySelectorAll('tbody tr')).find(
            (row) => row.textContent?.includes('Warehouse'),
        )
        expect(warehouseRow?.textContent).toContain('Disabled')
        expect(findButton(warehouseRow as HTMLElement, 'Disable')).toBeNull()
        confirmSpy.mockRestore()
    })

    it('shows the idempotent already-disabled success message', async () => {
        api.disableAdminPostHogCdpDestination.mockResolvedValue({
            id: VALID_DEST,
            enabled: false,
            changed: false,
            updated_at: null,
        })
        api.getAdminPostHogCdpStatus.mockResolvedValue(disabledResult)
        await renderReady()
        const textarea = await openConfirmation()
        await act(async () => {
            setTextValue(textarea!, 'Already disabled incident cleanup')
        })
        await act(async () => {
            findButton(container, 'Confirm disable')!.click()
        })
        await flushAsync()
        expect(api.getAdminPostHogCdpStatus).toHaveBeenCalledTimes(1)
        expect(container.textContent).toContain('was already disabled')
        expect(container.textContent).not.toContain('Status refreshed')
    })

    it('keeps the confirmation open and shows an alert when disable fails', async () => {
        api.disableAdminPostHogCdpDestination.mockRejectedValue(
            new Error('HTTP 502: upstream_error'),
        )
        api.getAdminPostHogCdpStatus.mockResolvedValue(disabledResult)
        await renderReady()
        const textarea = await openConfirmation()
        await act(async () => {
            setTextValue(textarea!, 'Disable for incident 2172')
        })
        await act(async () => {
            findButton(container, 'Confirm disable')!.click()
        })
        await flushAsync()
        expect(api.getAdminPostHogCdpStatus).not.toHaveBeenCalled()
        expect(container.querySelector('[role="alert"]')?.textContent).toContain(
            'HTTP 502: upstream_error',
        )
        expect(container.querySelector('textarea')).not.toBeNull()
        expect(findButton(container, 'Confirm disable')?.disabled).toBe(false)
        expect(findButton(container, 'Disable')).not.toBeNull()
    })
})
