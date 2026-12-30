import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import {
  applyOptimisticVote,
  buildMergePreview,
  isVoteAllowed,
  isVersionConflict,
  mergeScopesMatch,
  reconcileVote,
} from '../lib/feature-requests'
import type { AdminFeatureRequest, PublicFeatureRequest } from '../lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const publicRequest = (overrides: Partial<PublicFeatureRequest> = {}): PublicFeatureRequest => ({
  id: '11111111-1111-4111-8111-111111111111',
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
  id: '11111111-1111-4111-8111-111111111111',
  title: 'Add a citation shortcut',
  body: 'A sufficiently long feature request body.',
  visibility: 'public',
  tenant_id: null,
  author_user_id: '22222222-2222-4222-8222-222222222222',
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

describe('feature request public board', () => {
  const board = read('../components/FeatureRequestsBoard.tsx')
  const detail = read('../components/FeatureRequestDetail.tsx')
  const updates = read('../app/updates/UpdatesContent.tsx')
  const page = read('../app/feature-requests/page.tsx')
  const roadmap = read('../app/roadmap/page.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('renders a metadata-styled public page and links it from updates', () => {
    expect(page).toContain('Feature Requests and Public Roadmap')
    expect(page).toContain("alternates: { canonical: '/feature-requests' }")
    expect(page).toContain('<FeatureRequestsBoard />')
    expect(roadmap).toContain('FeatureRequestsBoard')
    expect(updates).toContain('href="/feature-requests"')
    expect(updates).toContain('href="/roadmap"')
    expect(board).toContain('font-display text-[clamp(2.4rem,6vw,4.6rem)]')
  })

  it('keeps public payloads free of author, tenant and email fields', () => {
    const publicInterface = apiClient.slice(
      apiClient.indexOf('export interface PublicFeatureRequest'),
      apiClient.indexOf('export interface FeatureRequestListResponse'),
    )
    expect(publicInterface).not.toContain('author')
    expect(publicInterface).not.toContain('tenant_id')
    expect(publicInterface).not.toContain('email')
    expect(board).not.toContain('author_user_id')
    expect(board).not.toContain('author_email')
    expect(detail).not.toContain('author_user_id')
    expect(detail).not.toContain('author_email')
  })

  it('renders titles and bodies as escaped React text and wires typed methods', () => {
    expect(board).toContain('{request.title}')
    expect(board).toContain('{request.body}')
    expect(board).not.toContain('dangerouslySetInnerHTML')
    expect(detail).not.toContain('dangerouslySetInnerHTML')
    expect(apiClient).toContain('getFeatureRequests')
    expect(apiClient).toContain('getFeatureRequest')
    expect(apiClient).toContain('createFeatureRequest')
    expect(apiClient).toContain('voteFeatureRequest')
    expect(apiClient).toContain('/feature-requests/${encodeURIComponent(id)}/vote')
  })

  it('has an aria-pressed vote button with optimistic one-vote reconciliation', () => {
    expect(board).toContain('aria-pressed={voted}')
    expect(board).toContain('aria-label={`Vote for ${request.title}`}')
    expect(board).toContain('applyOptimisticVote(items, request.id)')
    expect(board).toContain('reconcileVote(items, request.id, result.vote_count')
    expect(board).toContain('disabled={!voteAllowed || votingId === request.id}')
    expect(board).toContain('isVoteAllowed(request)')
    const item = publicRequest()
    const voted = applyOptimisticVote([item], item.id)
    expect(voted[0].vote_count).toBe(3)
    expect(voted[0].viewer_has_voted).toBe(true)
    const repeated = applyOptimisticVote([voted[0]], item.id)
    expect(repeated[0].vote_count).toBe(3)
    expect(repeated[0].viewer_has_voted).toBe(true)
    const reconciled = reconcileVote([voted[0]], item.id, 4, true)
    expect(reconciled[0]).toMatchObject({ vote_count: 4, viewer_has_voted: true })
  })

  it('only offers tenant scope to authenticated members and never trusts a client claim', () => {
    expect(board).toContain('apiClient')
    expect(board).toContain('.listMyTenants()')
    expect(board).toContain("{tenants.length > 0 ? <option value=\"tenant\">My tenant only</option> : null}")
    expect(board).toContain("visibility === 'tenant' && !tenantId")
    expect(board).toContain('tenant_id: visibility === \'tenant\' ? tenantId : undefined')
    expect(board).not.toContain('localStorage')
    expect(detail).toContain('{request.body}')
  })

  it('rejects voting on merged or closed requests in helper logic', () => {
    expect(isVoteAllowed(publicRequest())).toBe(true)
    expect(isVoteAllowed(publicRequest({ status: 'planned' }))).toBe(true)
    expect(isVoteAllowed(publicRequest({ status: 'completed' }))).toBe(false)
    expect(isVoteAllowed(publicRequest({ status: 'declined' }))).toBe(false)
    expect(isVoteAllowed(publicRequest({ status: 'duplicate' }))).toBe(false)
    expect(
      isVoteAllowed(
        publicRequest({
          status: 'open',
          merged_into_request_id: '33333333-3333-4333-8333-333333333333',
        }),
      ),
    ).toBe(false)
  })
})

describe('admin feature request moderation', () => {
  const admin = read('../components/admin/AdminFeatureRequests.tsx')
  const page = read('../app/admin/page.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('is wired as an admin-only tab', () => {
    expect(page).toContain("import AdminFeatureRequests from '@/components/admin/AdminFeatureRequests'")
    expect(page).toContain("{ id: 'feature-requests', label: 'Feature Requests' }")
    expect(page).toContain("tab === 'feature-requests' && <AdminFeatureRequests />")
  })

  it('offers moderation filters, reason/confirm and optimistic version conflict handling', () => {
    expect(admin).toContain('Filter feature requests by status')
    expect(admin).toContain('Filter feature requests by visibility')
    expect(admin).toContain('Filter feature requests by tenant')
    expect(admin).toContain('Filter feature requests by author')
    expect(admin).toContain('Search feature request title or body')
    expect(admin).toContain('Include deleted')
    expect(admin).toContain('expected_version: selected.version')
    expect(admin).toContain('changed elsewhere. Reloading the latest version.')
    expect(admin).toContain('isVersionConflict(err)')
    expect(admin).toContain('Reason for feature request edit')
    expect(admin).toContain('Tick the confirmation box')
    expect(admin).toContain('confirm: true')
    expect(apiClient).toContain('updateAdminFeatureRequest')
    expect(apiClient).toContain('deleteAdminFeatureRequest')
  })

  it('provides a merge preview with scope validation and safe audit wording', () => {
    expect(admin).toContain('Merge preview')
    expect(admin).toContain('buildMergePreview(selected, mergeTarget)')
    expect(admin).toContain('mergeScopesMatch(selected, mergeTarget)')
    expect(admin).toContain('mergePreview.warning')
    expect(admin).toContain('transferred_votes')
    expect(admin).toContain('deduped_votes')
    expect(admin).toContain('mergeAdminFeatureRequest')
    expect(admin).toContain('Soft delete request')
    expect(admin).toContain('window.confirm')
    expect(admin).toContain('Bodies never enter the audit log')
    expect(admin).not.toContain('dangerouslySetInnerHTML')
    expect(admin).not.toContain('author_email')
    expect(admin).not.toContain('author_name')
  })

  it('computes merge previews and conflict detection behaviorally', () => {
    const source = adminRequest({ id: 'source', vote_count: 3 })
    const target = adminRequest({ id: 'target', vote_count: 2 })
    const preview = buildMergePreview(source, target)
    expect(preview.maxVotesAfterMerge).toBe(5)
    expect(preview.resultingStatus).toBe('duplicate')
    expect(preview.warning).toContain('deduplicated')
    expect(mergeScopesMatch(source, target)).toBe(true)
    const tenantTarget = adminRequest({
      id: 'target',
      visibility: 'tenant',
      tenant_id: '44444444-4444-4444-8444-444444444444',
    })
    expect(mergeScopesMatch(source, tenantTarget)).toBe(false)
    expect(buildMergePreview(source, tenantTarget).warning).toContain('share visibility')
    expect(isVersionConflict(new Error('HTTP 409: Feature request changed elsewhere'))).toBe(true)
    expect(isVersionConflict(new Error('HTTP 422: invalid'))).toBe(false)
  })
})
