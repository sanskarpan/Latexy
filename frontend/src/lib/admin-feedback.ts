/** Pure filter/query helpers for the admin product-feedback inbox. */

export const ADMIN_FEEDBACK_CATEGORIES = [
  'bug',
  'feature_request',
  'ux',
  'performance',
  'billing',
  'other',
] as const
export type AdminFeedbackCategory = (typeof ADMIN_FEEDBACK_CATEGORIES)[number]

export const ADMIN_FEEDBACK_STATUSES = [
  'new',
  'triaged',
  'in_progress',
  'resolved',
  'closed',
  'duplicate',
] as const
export type AdminFeedbackStatus = (typeof ADMIN_FEEDBACK_STATUSES)[number]

export const ADMIN_FEEDBACK_STATUS_LABELS: Readonly<Record<AdminFeedbackStatus, string>> = {
  new: 'New',
  triaged: 'Triaged',
  in_progress: 'In progress',
  resolved: 'Resolved',
  closed: 'Closed',
  duplicate: 'Duplicate',
}

export const ADMIN_FEEDBACK_CATEGORY_LABELS: Readonly<Record<AdminFeedbackCategory, string>> = {
  bug: 'Bug',
  feature_request: 'Feature request',
  ux: 'UX / usability',
  performance: 'Performance',
  billing: 'Billing',
  other: 'Other',
}

export const ADMIN_FEEDBACK_PAGE_SIZE = 25

export interface AdminFeedbackFilterState {
  status?: string
  assignee?: string
  tag?: string
  category?: string
  tenant_id?: string
  start_date?: string
  end_date?: string
  search?: string
}

export interface AdminFeedbackPaging {
  limit?: number
  offset?: number
}

function appendFilters(query: URLSearchParams, filters: AdminFeedbackFilterState): void {
  const entries: Array<[string, string | undefined]> = [
    ['status', filters.status],
    ['assignee', filters.assignee],
    ['tag', filters.tag],
    ['category', filters.category],
    ['tenant_id', filters.tenant_id],
    ['start_date', filters.start_date],
    ['end_date', filters.end_date],
    ['search', filters.search],
  ]
  for (const [key, value] of entries) {
    const cleaned = value?.trim()
    if (cleaned) query.set(key, cleaned)
  }
}

/** Build the exact query string for both list/detail loading and CSV export. */
export function buildAdminFeedbackQuery(
  filters: AdminFeedbackFilterState,
  paging?: AdminFeedbackPaging,
): string {
  const query = new URLSearchParams()
  appendFilters(query, filters)
  if (paging?.limit != null) query.set('limit', String(paging.limit))
  if (paging?.offset != null) query.set('offset', String(paging.offset))
  return query.toString()
}

/** Export path reuses the same filter serializer as the list request. */
export function adminFeedbackExportPath(filters: AdminFeedbackFilterState): string {
  const qs = buildAdminFeedbackQuery(filters)
  return `/admin/feedback/export.csv${qs ? `?${qs}` : ''}`
}

export function parseFeedbackTags(value: string): string[] {
  const seen = new Set<string>()
  const tags: string[] = []
  for (const raw of value.split(',')) {
    const tag = raw.trim().toLowerCase()
    if (!tag || seen.has(tag)) continue
    seen.add(tag)
    tags.push(tag)
  }
  return tags
}

export function isFeedbackVersionConflict(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)
  return (
    message.includes('409') ||
    message.toLowerCase().includes('changed elsewhere') ||
    message.toLowerCase().includes('version conflict')
  )
}
