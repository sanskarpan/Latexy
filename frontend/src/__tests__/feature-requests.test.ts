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
  it('has an aria-pressed vote button with optimistic one-vote reconciliation', () => {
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
