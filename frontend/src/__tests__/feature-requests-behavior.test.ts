// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const api = vi.hoisted(() => ({
  getFeatureRequests: vi.fn(),
  getTenantFeatureRequests: vi.fn(),
  getFeatureRequest: vi.fn(),
  createFeatureRequest: vi.fn(),
  voteFeatureRequest: vi.fn(),
  listMyTenants: vi.fn(),
  getAdminFeatureRequests: vi.fn(),
  getAdminFeatureRequestMergeTargets: vi.fn(),
  updateAdminFeatureRequest: vi.fn(),
  mergeAdminFeatureRequest: vi.fn(),
  deleteAdminFeatureRequest: vi.fn(),
}))

const session = vi.hoisted(() => ({ useSession: vi.fn() }))

vi.mock('@/lib/api-client', () => ({ apiClient: api }))
vi.mock('@/lib/auth-client', () => session)
vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}))

import AdminFeatureRequests from '@/components/admin/AdminFeatureRequests'
import FeatureRequestDetail from '@/components/FeatureRequestDetail'
import FeatureRequestsBoard from '@/components/FeatureRequestsBoard'
import type { AdminFeatureRequest, PublicFeatureRequest } from '@/lib/api-client'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const requestId = '11111111-1111-4111-8111-111111111111'
const targetId = '22222222-2222-4222-8222-222222222222'

const publicRequest = (overrides: Partial<PublicFeatureRequest> = {}): PublicFeatureRequest => ({
  id: requestId,
  title: 'Add a citation shortcut',
  body: 'A sufficiently long feature request body.',
  visibility: 'public',
  status: 'open',
  vote_count: 2,
  viewer_has_voted: false,
  merged_into_request_id: null,
  created_at: '2026-12-30T00:00:00Z',
  updated_at: '2026-12-30T00:00:00Z',
  closed_at: null,
  ...overrides,
})

const adminRequest = (overrides: Partial<AdminFeatureRequest> = {}): AdminFeatureRequest => ({
  id: requestId,
  title: 'Add a citation shortcut',
  body: 'A sufficiently long feature request body.',
  visibility: 'public',
  tenant_id: null,
  author_user_id: '33333333-3333-4333-8333-333333333333',
  status: 'open',
  merged_into_request_id: null,
  version: 1,
  vote_count: 2,
  created_at: '2026-12-30T00:00:00Z',
  updated_at: '2026-12-30T00:00:00Z',
  closed_at: null,
  moderated_at: null,
  moderated_by: null,
  deleted_at: null,
  ...overrides,
})

const listPayload = (items: PublicFeatureRequest[] = []) => ({
  items,
  total: items.length,
  limit: 10,
  offset: 0,
  has_more: false,
  next_offset: null,
  sort: 'top' as const,
  status: null,
})

const adminListPayload = (items: AdminFeatureRequest[]) => ({
  items,
  total: items.length,
  limit: 20,
  offset: 0,
  has_more: false,
  next_offset: null,
  sort: 'new' as const,
  include_deleted: false,
})

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
  session.useSession.mockReturnValue({
    data: { user: { id: 'signed-in-user' } },
    isPending: false,
  })
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.clearAllMocks()
})

async function flush(ms = 0) {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms))
  })
}

function setTextValue(
  element: HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement,
  value: string,
) {
  const prototype =
    element instanceof HTMLTextAreaElement
      ? HTMLTextAreaElement.prototype
      : element instanceof HTMLSelectElement
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype
  const setter = Object.getOwnPropertyDescriptor(prototype, 'value')?.set
  setter?.call(element, value)
  element.dispatchEvent(new Event('input', { bubbles: true }))
  element.dispatchEvent(new Event('change', { bubbles: true }))
}

function byLabel(label: string) {
  return container.querySelector(`[aria-label="${label}"]`) as
    | HTMLInputElement
    | HTMLTextAreaElement
    | HTMLSelectElement
    | HTMLButtonElement
    | null
}

function buttonWithText(text: string) {
  return Array.from(container.querySelectorAll('button')).find((button) =>
    button.textContent?.includes(text),
  ) as HTMLButtonElement | undefined
}

function confirmCheckbox() {
  const label = Array.from(container.querySelectorAll('label')).find((node) =>
    node.textContent?.includes('Confirm'),
  )
  return label?.querySelector('input[type="checkbox"]') as HTMLInputElement | null
}

describe('feature request detail voting', () => {
  it('casts a vote from the detail page and displays the reconciled count', async () => {
    api.getFeatureRequest.mockResolvedValue(publicRequest())
    api.voteFeatureRequest.mockResolvedValue({
      request_id: requestId,
      status: 'open',
      vote_count: 3,
      viewer_has_voted: true,
      already_voted: false,
    })
    await act(async () => {
      root.render(createElement(FeatureRequestDetail, { requestId }))
    })
    await flush()

    expect(container.textContent).toContain('Add a citation shortcut')
    expect(container.textContent).toContain('2 votes')
    const button = byLabel('Vote for Add a citation shortcut') as HTMLButtonElement
    expect(button).not.toBeNull()
    expect(button.disabled).toBe(false)

    await act(async () => {
      button.click()
    })
    await flush()

    expect(api.voteFeatureRequest).toHaveBeenCalledWith(requestId)
    expect(container.textContent).toContain('Vote recorded.')
    expect(container.textContent).toContain('3 votes')
    expect(button.getAttribute('aria-pressed')).toBe('true')
  })

  it('disables voting on merged or closed requests', async () => {
    api.getFeatureRequest.mockResolvedValue(
      publicRequest({ status: 'completed', vote_count: 0 }),
    )
    await act(async () => {
      root.render(createElement(FeatureRequestDetail, { requestId }))
    })
    await flush()

    const button = byLabel('Vote for Add a citation shortcut') as HTMLButtonElement
    expect(button.disabled).toBe(true)
    expect(container.textContent).toContain('Voting is closed for this request.')
  })
})

describe('feature request board tenant scope', () => {
  it('shows submitted tenant requests by switching to the member-scoped tenant list', async () => {
    api.getFeatureRequests.mockResolvedValue(listPayload([]))
    api.listMyTenants.mockResolvedValue([{ id: 'tenant-1', name: 'Acme' }])
    const tenantRequest = publicRequest({
      id: '44444444-4444-4444-8444-444444444444',
      title: 'Tenant-only citation export idea',
      visibility: 'tenant',
    })
    api.getTenantFeatureRequests.mockResolvedValue(listPayload([tenantRequest]))
    api.createFeatureRequest.mockResolvedValue(tenantRequest)

    await act(async () => {
      root.render(createElement(FeatureRequestsBoard))
    })
    await flush()
    expect(api.getFeatureRequests).toHaveBeenCalled()

    await act(async () => {
      setTextValue(byLabel('Feature request title') as HTMLInputElement, 'Tenant-only citation export idea')
      setTextValue(
        byLabel('Feature request details') as HTMLTextAreaElement,
        'A detailed tenant-scoped request that should be easy to find after submitting.',
      )
    })
    await act(async () => {
      setTextValue(byLabel('Feature request visibility') as HTMLSelectElement, 'tenant')
    })
    await flush()
    const form = container.querySelector('form') as HTMLFormElement
    await act(async () => {
      form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    await flush(20)

    expect(api.createFeatureRequest).toHaveBeenCalledWith(
      expect.objectContaining({ visibility: 'tenant', tenant_id: 'tenant-1' }),
    )
    expect(api.getTenantFeatureRequests).toHaveBeenCalled()
    expect(container.textContent).toContain('Tenant-only citation export idea')
    expect(
      (byLabel('Feature request board scope') as HTMLSelectElement).value,
    ).toBe('tenant')
  })
})

describe('admin feature request moderation behavior', () => {
  it('closes the stale edit form after a version conflict so old values cannot be resubmitted', async () => {
    api.getAdminFeatureRequests.mockResolvedValue(adminListPayload([adminRequest()]))
    api.updateAdminFeatureRequest.mockRejectedValue(
      new Error('HTTP 409: Feature request changed elsewhere'),
    )

    await act(async () => {
      root.render(createElement(AdminFeatureRequests))
    })
    await flush()
    await act(async () => {
      buttonWithText('Edit')!.click()
    })
    expect(byLabel('Reason for feature request edit')).not.toBeNull()

    await act(async () => {
      setTextValue(byLabel('Edit feature request title') as HTMLInputElement, 'Stale edited title')
      setTextValue(byLabel('Reason for feature request edit') as HTMLInputElement, 'Trying stale edit')
      confirmCheckbox()!.click()
    })
    await act(async () => {
      buttonWithText('Save moderation changes')!.click()
    })
    await flush(20)

    expect(api.updateAdminFeatureRequest).toHaveBeenCalledTimes(1)
    expect(byLabel('Reason for feature request edit')).toBeNull()
  })

  it('keeps the opened edit snapshot version when the list reloads under the panel', async () => {
    const original = adminRequest({ version: 1, title: 'Original title' })
    const reloaded = adminRequest({ version: 2, title: 'Reloaded elsewhere' })
    api.getAdminFeatureRequests
      .mockResolvedValueOnce(adminListPayload([original]))
      .mockResolvedValue(adminListPayload([reloaded]))
    api.updateAdminFeatureRequest.mockRejectedValue(
      new Error('HTTP 409: Feature request changed elsewhere'),
    )

    await act(async () => {
      root.render(createElement(AdminFeatureRequests))
    })
    await flush()
    await act(async () => {
      buttonWithText('Edit')!.click()
    })
    await act(async () => {
      setTextValue(
        byLabel('Search feature request title or body') as HTMLInputElement,
        'reload',
      )
    })
    await flush(20)

    expect(container.textContent).toContain('Original title')
    expect(container.textContent).toContain('version 1')
    await act(async () => {
      setTextValue(byLabel('Edit feature request title') as HTMLInputElement, 'Edited from snapshot')
      setTextValue(byLabel('Reason for feature request edit') as HTMLInputElement, 'Using stale snapshot')
      confirmCheckbox()!.click()
    })
    await act(async () => {
      buttonWithText('Save moderation changes')!.click()
    })
    await flush(20)

    expect(api.updateAdminFeatureRequest).toHaveBeenCalledTimes(1)
    expect(api.updateAdminFeatureRequest).toHaveBeenCalledWith(
      requestId,
      expect.objectContaining({ expected_version: 1, title: 'Edited from snapshot' }),
    )
    expect(byLabel('Reason for feature request edit')).toBeNull()
  })

  it('sends only changed fields when editing a merged request', async () => {
    const merged = adminRequest({
      status: 'duplicate',
      merged_into_request_id: targetId,
      version: 2,
    })
    api.getAdminFeatureRequests.mockResolvedValue(adminListPayload([merged]))
    api.updateAdminFeatureRequest.mockResolvedValue({
      ...merged,
      title: 'Clarified merged title',
      version: 3,
    })

    await act(async () => {
      root.render(createElement(AdminFeatureRequests))
    })
    await flush()
    await act(async () => {
      buttonWithText('Edit')!.click()
    })
    await act(async () => {
      setTextValue(byLabel('Edit feature request title') as HTMLInputElement, 'Clarified merged title')
      setTextValue(byLabel('Reason for feature request edit') as HTMLInputElement, 'Clarify merged title')
      confirmCheckbox()!.click()
    })
    await act(async () => {
      buttonWithText('Save moderation changes')!.click()
    })
    await flush(20)

    expect(api.updateAdminFeatureRequest).toHaveBeenCalledTimes(1)
    const [id, payload] = api.updateAdminFeatureRequest.mock.calls[0]
    expect(id).toBe(requestId)
    expect(payload).toMatchObject({
      expected_version: 2,
      title: 'Clarified merged title',
      reason: 'Clarify merged title',
      confirm: true,
    })
    expect(payload).not.toHaveProperty('status')
    expect(payload).not.toHaveProperty('visibility')
    expect(payload).not.toHaveProperty('tenant_id')
  })

  it('loads merge targets beyond the current page from the dedicated search endpoint', async () => {
    const source = adminRequest({ id: requestId })
    const target = adminRequest({ id: targetId, title: 'Canonical duplicate target' })
    api.getAdminFeatureRequests.mockResolvedValue(adminListPayload([source]))
    api.getAdminFeatureRequestMergeTargets.mockResolvedValue({
      items: [target],
      total: 1,
      limit: 100,
      source_visibility: 'public',
      source_tenant_id: null,
    })

    await act(async () => {
      root.render(createElement(AdminFeatureRequests))
    })
    await flush()
    await act(async () => {
      buttonWithText('Merge')!.click()
    })
    await flush(220)

    expect(api.getAdminFeatureRequestMergeTargets).toHaveBeenCalledWith(
      requestId,
      expect.objectContaining({ search: undefined, limit: 100 }),
    )
    const select = byLabel('Merge target feature request') as HTMLSelectElement
    expect(select.textContent).toContain('Canonical duplicate target')
  })
})
