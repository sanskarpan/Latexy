import type {
  AdminFeatureRequest,
  FeatureRequestStatus,
  PublicFeatureRequest,
} from './api-client'

export const FEATURE_REQUEST_STATUSES: FeatureRequestStatus[] = [
  'open',
  'under_review',
  'planned',
  'in_progress',
  'completed',
  'declined',
  'duplicate',
]

export const FEATURE_REQUEST_STATUS_LABELS: Record<FeatureRequestStatus, string> = {
  open: 'Open',
  under_review: 'Under review',
  planned: 'Planned',
  in_progress: 'In progress',
  completed: 'Completed',
  declined: 'Declined',
  duplicate: 'Duplicate',
}

export const CLOSED_VOTING_STATUSES: ReadonlySet<FeatureRequestStatus> = new Set([
  'completed',
  'declined',
  'duplicate',
])

export function isClosedForVoting(status: FeatureRequestStatus): boolean {
  return CLOSED_VOTING_STATUSES.has(status)
}

export function statusBadgeTone(status: FeatureRequestStatus): string {
  if (status === 'completed') return 'border-ok/30 bg-ok/10 text-ok'
  if (status === 'declined' || status === 'duplicate') {
    return 'border-line bg-surface-2 text-fg-3'
  }
  if (status === 'in_progress' || status === 'planned') {
    return 'border-accent/30 bg-accent-soft text-accent-strong'
  }
  if (status === 'under_review') return 'border-warn/30 bg-warn/10 text-warn'
  return 'border-line bg-surface text-fg-2'
}

export interface VoteCapableRequest {
  id: string
  vote_count: number
  viewer_has_voted: boolean
  status: FeatureRequestStatus
}

/**
 * Apply one optimistic vote locally. The server remains authoritative; this
 * only prevents a double increment when the caller already voted.
 */
export function applyOptimisticVote<T extends VoteCapableRequest>(
  items: T[],
  requestId: string,
): T[] {
  return items.map((item) => {
    if (item.id !== requestId) return item
    if (item.viewer_has_voted) return { ...item, viewer_has_voted: true }
    return {
      ...item,
      vote_count: item.vote_count + 1,
      viewer_has_voted: true,
    }
  })
}

/** Reconcile an optimistic vote with the canonical count from the API. */
export function reconcileVote<T extends VoteCapableRequest>(
  items: T[],
  requestId: string,
  voteCount: number,
  viewerHasVoted = true,
): T[] {
  return items.map((item) =>
    item.id === requestId
      ? { ...item, vote_count: voteCount, viewer_has_voted: viewerHasVoted }
      : item,
  )
}

export function isVoteAllowed(
  request: Pick<PublicFeatureRequest, 'status' | 'merged_into_request_id'>,
): boolean {
  return !request.merged_into_request_id && !isClosedForVoting(request.status)
}

export function isVersionConflict(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? '')
  return message.includes('409') || /changed elsewhere|version conflict/i.test(message)
}

export interface MergePreview {
  sourceId: string
  targetId: string
  sourceTitle: string
  targetTitle: string
  sourceVoteCount: number
  targetVoteCount: number
  maxVotesAfterMerge: number
  resultingStatus: 'duplicate'
  warning: string
}

export function buildMergePreview(
  source: Pick<AdminFeatureRequest, 'id' | 'title' | 'vote_count' | 'visibility' | 'tenant_id'>,
  target: Pick<AdminFeatureRequest, 'id' | 'title' | 'vote_count' | 'visibility' | 'tenant_id'>,
): MergePreview {
  const sameScope =
    source.visibility === target.visibility && source.tenant_id === target.tenant_id
  return {
    sourceId: source.id,
    targetId: target.id,
    sourceTitle: source.title,
    targetTitle: target.title,
    sourceVoteCount: source.vote_count,
    targetVoteCount: target.vote_count,
    maxVotesAfterMerge: source.vote_count + target.vote_count,
    resultingStatus: 'duplicate',
    warning: sameScope
      ? 'Votes transfer to the target; votes already cast on both requests are deduplicated.'
      : 'Source and target must share visibility and tenant scope before merging.',
  }
}

export function mergeScopesMatch(
  source: Pick<AdminFeatureRequest, 'visibility' | 'tenant_id'>,
  target: Pick<AdminFeatureRequest, 'visibility' | 'tenant_id'>,
): boolean {
  return source.visibility === target.visibility && source.tenant_id === target.tenant_id
}
