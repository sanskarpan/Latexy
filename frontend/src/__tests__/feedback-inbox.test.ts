import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import {
  isFeedbackBlockedPath,
  isFeedbackMessageValid,
  sanitizeFeedbackRoute,
  FEEDBACK_CATEGORIES,
} from '@/lib/feedback'
import {
  adminFeedbackExportPath,
  buildAdminFeedbackQuery,
  isFeedbackVersionConflict,
  parseFeedbackTags,
} from '@/lib/admin-feedback'
import { feedbackReplayLink } from '@/lib/analytics/replay-links'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('product feedback customer widget', () => {
  const widget = read('../components/FeedbackWidget.tsx')
  const layout = read('../app/layout.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('mounts only from the authenticated root layout on non-document surfaces', () => {
    expect(layout).toContain("import FeedbackWidget from '@/components/FeedbackWidget'")
    expect(layout).toContain('<FeedbackWidget />')
    expect(widget).toContain('useSession()')
    expect(widget).toContain('usePathname()')
    expect(widget).toContain('if (!authenticated || blocked) return null')
    expect(widget).toContain('isFeedbackBlockedPath(pathname)')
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
    expect(FEEDBACK_CATEGORIES).toEqual([
      'bug',
      'feature_request',
      'ux',
      'performance',
      'billing',
      'other',
    ])
    expect(isFeedbackMessageValid('too short')).toBe(false)
    expect(isFeedbackMessageValid('This message is long enough.')).toBe(true)
    expect(isFeedbackMessageValid('x'.repeat(4001))).toBe(false)
    expect(widget).toContain('maxLength={FEEDBACK_MESSAGE_MAX}')
    expect(widget).toContain('const [attachReplay, setAttachReplay] = useState(false)')
    expect(widget).toContain('disabled={!consentGranted || submitting}')
    expect(widget).toContain('readAnalyticsConsent()')
    expect(widget).toContain('ANALYTICS_CONSENT_EVENT')
    expect(widget).toContain('consentAnonymousId()')
    expect(widget).toContain('consentSessionId()')
    expect(widget).toContain('currentAnalyticsSessionId()')
    expect(widget).toContain('analytics_session_id: replaySession')
    expect(widget).toContain('consent_session_id: consentSession')
    expect(widget).toContain('sanitizeFeedbackRoute(pathname)')
    expect(widget).toContain('data-ph-no-capture')
    expect(widget).not.toContain('dangerouslySetInnerHTML')
  })

  it('uses the authenticated api-client intake method and never logs message text', () => {
    expect(apiClient).toContain("async createFeedback(body: FeedbackCreateInput)")
    expect(apiClient).toContain("this.request<FeedbackCreateResponse>('/feedback'")
    expect(widget).toContain('await apiClient.createFeedback(')
    expect(widget).not.toContain('console.log')
    expect(widget).not.toContain('localStorage.setItem')
  })
})

describe('admin product feedback inbox', () => {
  const component = read('../components/admin/AdminFeedbackInbox.tsx')
  const page = read('../app/admin/page.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('wires an admin/support feedback tab with support read-only controls', () => {
    expect(page).toContain("import AdminFeedbackInbox from '@/components/admin/AdminFeedbackInbox'")
    expect(page).toContain("{ id: 'feedback', label: 'Feedback' }")
    expect(page).toContain("<AdminFeedbackInbox canAdmin={canAdmin} />")
    expect(component).toContain('Read-only inbox')
    expect(component).toContain('only admins can mutate status, assignee, tags or export CSV')
    expect(component).toContain('{canAdmin && (')
  })

  it('exposes typed filter, list, detail, patch and export methods', () => {
    expect(apiClient).toContain('getAdminFeedback(params?: AdminFeedbackFilters)')
    expect(apiClient).toContain('getAdminFeedbackItem(id: string)')
    expect(apiClient).toContain('updateAdminFeedback(')
    expect(apiClient).toContain('downloadAdminFeedbackCsv(params?: AdminFeedbackFilters)')
    expect(apiClient).toContain('/admin/feedback/export.csv')
    expect(apiClient).toContain('expected_version: number')
    expect(apiClient).toContain('analytics_consent_granted')
    expect(apiClient).toContain('replay_available')
  })

  it('handles filters, source escaping and filter-preserving CSV export', () => {
    expect(component).toContain('Status')
    expect(component).toContain('Category')
    expect(component).toContain('Assignee (me, unassigned or user id)')
    expect(component).toContain('Tag')
    expect(component).toContain('Tenant id')
    expect(component).toContain('Start date')
    expect(component).toContain('End date')
    expect(component).toContain('Search message')
    expect(component).toContain('literal text; % and _ are escaped')
    expect(component).toContain('apiClient.downloadAdminFeedbackCsv(filters')
    expect(component).toContain('filters preserved')
    const filters = { status: 'triaged', category: 'bug', search: '100%' }
    expect(buildAdminFeedbackQuery(filters, { limit: 25, offset: 50 })).toContain('status=triaged')
    expect(buildAdminFeedbackQuery(filters, { limit: 25, offset: 50 })).toContain('search=100%25')
    expect(adminFeedbackExportPath(filters)).toBe(
      '/admin/feedback/export.csv?status=triaged&category=bug&search=100%25',
    )
  })

  it('requires reason, surfaces version conflicts and asks confirm for duplicate/closed', () => {
    expect(component).toContain('Enter a reason of at least 3 characters')
    expect(component).toContain('expected_version: selected.version')
    expect(component).toContain("editStatus === 'duplicate' || editStatus === 'closed'")
    expect(component).toContain('window.confirm')
    expect(component).toContain('confirm: true')
    expect(component).toContain('isFeedbackVersionConflict(err)')
    expect(component).toContain('Feedback changed elsewhere (409). Reloading the latest version.')
    expect(component).toContain('conflictMessage')
    expect(isFeedbackVersionConflict(new Error('HTTP 409: Feedback changed elsewhere'))).toBe(true)
    expect(isFeedbackVersionConflict(new Error('HTTP 500'))).toBe(false)
    expect(parseFeedbackTags('ui, UI, billing-followup')).toEqual(['ui', 'billing-followup'])
  })

  it('renders messages as plain text and links replay/person only with consent and config', () => {
    expect(component).toContain('{selected.message}')
    expect(component).toContain('whitespace-pre-wrap')
    expect(component).not.toContain('dangerouslySetInnerHTML')
    expect(component).not.toContain('innerHTML')
    expect(component).toContain('feedbackReplayLink({')
    expect(component).toContain('admin-only investigation links')
    expect(component).toContain('{canAdmin && (\n                <div className="grid gap-2 sm:grid-cols-2">')
    expect(component).toContain('feedbackPersonLink({')
    expect(component).toContain('analyticsConsentGranted: selected.analytics_consent_granted')
    expect(component).toContain('analyticsSessionId: selected.analytics_session_id')
    expect(component).toContain('submitterUserId: selected.submitter_user_id')
    expect(component).toContain('analyticsFeedbackLinkConfig()')
    expect(component).toContain('state.status === \'available\'')
    expect(component).toContain('state.reason')
    expect(component).toContain('no_consent')
    const noConsent = feedbackReplayLink({
      config: { projectId: '756020', days: 30 },
      analyticsConsentGranted: false,
      analyticsSessionId: 'session-123',
    })
    expect(noConsent.status).toBe('unavailable')
    expect(component).not.toContain('POSTHOG_API_KEY')
    expect(component).not.toContain('personal_api_key')
  })
})
