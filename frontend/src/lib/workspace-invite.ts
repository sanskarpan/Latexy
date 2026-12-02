import type { WorkspaceDetailResponse, WorkspaceMemberResponse } from './api-client'

/**
 * Apply the invite response locally so the owner sees the new row and the
 * incremented count without waiting for a full workspace refetch. Idempotent:
 * a replayed or duplicate response never appends the same member twice.
 */
export function appendInvitedMember(
  workspace: WorkspaceDetailResponse | null,
  member: WorkspaceMemberResponse,
): WorkspaceDetailResponse | null {
  if (!workspace) return workspace
  if (workspace.members.some((existing) => existing.user_id === member.user_id)) return workspace
  return {
    ...workspace,
    members: [...workspace.members, member],
    member_count: Math.min(workspace.max_members, workspace.member_count + 1),
  }
}

/** Turn invite failures into copy that can be rendered inline next to the form. */
export function inviteErrorMessage(error: unknown): { duplicate: boolean; message: string } {
  const message = error instanceof Error ? error.message : String(error ?? '')
  if (/HTTP\s*409|\b409\b|already (?:a )?member|already invited/i.test(message)) {
    return { duplicate: true, message: 'Already a member. The member list was refreshed.' }
  }
  return {
    duplicate: false,
    message: message.replace(/^HTTP\s*\d+:\s*/i, '') || 'Failed to invite member',
  }
}
