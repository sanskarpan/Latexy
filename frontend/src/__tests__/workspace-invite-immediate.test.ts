import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import type { WorkspaceDetailResponse, WorkspaceMemberResponse } from '@/lib/api-client'
import { appendInvitedMember, inviteErrorMessage } from '@/lib/workspace-invite'

const workspace: WorkspaceDetailResponse = {
  id: 'workspace-1',
  name: 'Interaction9 Workspace',
  owner_id: 'owner-1',
  plan_id: 'team',
  max_members: 5,
  member_count: 1,
  resume_count: 0,
  created_at: '2026-12-01T00:00:00Z',
  members: [{ user_id: 'owner-1', role: 'owner', email: 'owner@example.test' }],
}

const invited: WorkspaceMemberResponse = {
  user_id: 'member-2',
  role: 'editor',
  email: 'member@example.test',
}

const workspacePage = readFileSync(
  new URL('../app/workspaces/[workspaceId]/page.tsx', import.meta.url),
  'utf8',
)

describe('workspace invite immediate update', () => {
  it('appends the invite response and increments the owner count synchronously', () => {
    const updated = appendInvitedMember(workspace, invited)!
    expect(updated.member_count).toBe(2)
    expect(updated.members.map((member) => member.user_id)).toEqual(['owner-1', 'member-2'])
  })

  it('is idempotent for replayed responses and respects the seat ceiling', () => {
    const once = appendInvitedMember(workspace, invited)!
    expect(appendInvitedMember(once, invited)).toBe(once)

    const full = { ...workspace, member_count: 5, max_members: 5 }
    expect(appendInvitedMember(full, invited)!.member_count).toBe(5)
  })

  it('turns 409 and failure responses into inline copy', () => {
    expect(inviteErrorMessage(new Error('HTTP 409: Member already exists'))).toEqual({
      duplicate: true,
      message: 'Already a member. The member list was refreshed.',
    })
    expect(inviteErrorMessage(new Error('HTTP 500: Invite service unavailable'))).toEqual({
      duplicate: false,
      message: 'Invite service unavailable',
    })
  })

  it('wires the response into state and exposes labelled, accessible invite controls', () => {
    expect(workspacePage).toContain('setWs((prev) => appendInvitedMember(prev, member))')
    expect(workspacePage).toContain('setReloadNonce((value) => value + 1)')
    expect(workspacePage).toContain('role={inviteFeedback.kind === \'success\' ? \'status\' : \'alert\'}')
    expect(workspacePage).toContain('htmlFor="invite-member-email"')
    expect(workspacePage).toContain('aria-label="Invite member"')
  })
})
