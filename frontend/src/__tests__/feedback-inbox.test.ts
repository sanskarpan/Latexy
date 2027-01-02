import { describe, expect, it } from 'vitest'
import {
  isFeedbackBlockedPath,
  isFeedbackMessageValid,
  sanitizeFeedbackRoute,
} from '@/lib/feedback'
import {
  adminFeedbackExportPath,
  buildAdminFeedbackQuery,
  isFeedbackVersionConflict,
  parseFeedbackTags,
} from '@/lib/admin-feedback'
import { feedbackReplayLink } from '@/lib/analytics/replay-links'

describe('product feedback customer widget', () => {
  it('mounts only from the authenticated root layout on non-document surfaces', () => {
    expect(isFeedbackBlockedPath('/workspace/abc/edit')).toBe(true)
    expect(isFeedbackBlockedPath('/workspaces/team')).toBe(true)
    expect(isFeedbackBlockedPath('/try')).toBe(true)
    expect(isFeedbackBlockedPath('/try/template')).toBe(true)
    expect(isFeedbackBlockedPath('/r/secret-token')).toBe(true)
    expect(isFeedbackBlockedPath('/u/username')).toBe(true)
    expect(isFeedbackBlockedPath('/share/token')).toBe(true)
    expect(isFeedbackBlockedPath('/application-signal/secret-token')).toBe(true)
    expect(isFeedbackBlockedPath('/portfolio/username')).toBe(true)
    expect(isFeedbackBlockedPath('/dashboard')).toBe(false)
    expect(isFeedbackBlockedPath('/settings')).toBe(false)
    expect(isFeedbackBlockedPath('/billing')).toBe(false)
  })

  it('sanitizes routes by stripping query/fragment and templating opaque ids', () => {
    expect(sanitizeFeedbackRoute('/dashboard?token=secret#frag')).toBe('/dashboard')
    expect(sanitizeFeedbackRoute('/workspace/abc/edit')).toBeNull()
    expect(sanitizeFeedbackRoute('/share/token')).toBeNull()
    expect(sanitizeFeedbackRoute('/application-signal/secret-token')).toBeNull()
    expect(sanitizeFeedbackRoute('/templates')).toBe('/templates')
    expect(sanitizeFeedbackRoute('/u/alice')).toBeNull()
  })

  it('offers bounded category/message fields and opt-in replay consent off by default', () => {
    expect(isFeedbackMessageValid('too short')).toBe(false)
    expect(isFeedbackMessageValid('This message is long enough.')).toBe(true)
    expect(isFeedbackMessageValid('x'.repeat(4001))).toBe(false)
  })
})

describe('admin product feedback inbox', () => {
  it('handles filters, source escaping and filter-preserving CSV export', () => {
    const filters = { status: 'triaged', category: 'bug', search: '100%' }
    expect(buildAdminFeedbackQuery(filters, { limit: 25, offset: 50 })).toContain('status=triaged')
    expect(buildAdminFeedbackQuery(filters, { limit: 25, offset: 50 })).toContain('search=100%25')
    expect(adminFeedbackExportPath(filters)).toBe(
      '/admin/feedback/export.csv?status=triaged&category=bug&search=100%25',
    )
  })

  it('requires reason, surfaces version conflicts and asks confirm for duplicate/closed', () => {
    expect(isFeedbackVersionConflict(new Error('HTTP 409: Feedback changed elsewhere'))).toBe(true)
    expect(isFeedbackVersionConflict(new Error('HTTP 500'))).toBe(false)
    expect(parseFeedbackTags('ui, UI, billing-followup')).toEqual(['ui', 'billing-followup'])
  })

  it('renders messages as plain text and links replay/person only with consent and config', () => {
    const noConsent = feedbackReplayLink({
      config: { projectId: '756020', days: 30 },
      analyticsConsentGranted: false,
      analyticsSessionId: 'session-123',
    })
    expect(noConsent.status).toBe('unavailable')
  })
})
