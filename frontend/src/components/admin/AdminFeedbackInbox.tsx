'use client'

import { useCallback, useEffect, useMemo, useState } from 'react'
import { toast } from 'sonner'
import {
  apiClient,
  type AdminFeedbackFilters,
  type AdminFeedbackItem,
  type AdminFeedbackListResponse,
  type AdminFeedbackUpdateInput,
  type FeedbackStatus,
} from '@/lib/api-client'
import {
  ADMIN_FEEDBACK_CATEGORIES,
  ADMIN_FEEDBACK_CATEGORY_LABELS,
  ADMIN_FEEDBACK_PAGE_SIZE,
  ADMIN_FEEDBACK_STATUSES,
  ADMIN_FEEDBACK_STATUS_LABELS,
  isFeedbackVersionConflict,
  parseFeedbackTags,
  type AdminFeedbackFilterState,
} from '@/lib/admin-feedback'
import {
  feedbackPersonLink,
  feedbackReplayLink,
  type FeedbackLinkState,
} from '@/lib/analytics/replay-links'
import { analyticsFeedbackLinkConfig } from '@/lib/analytics/posthog'
import { formatDateTime, shortId } from './admin-format'

const EMPTY_FILTERS: AdminFeedbackFilterState = {
  status: '',
  assignee: '',
  tag: '',
  category: '',
  tenant_id: '',
  start_date: '',
  end_date: '',
  search: '',
}

function feedbackUnavailableLabel(reason: string): string {
  switch (reason) {
    case 'no_consent':
      return 'Unavailable — no analytics consent'
    case 'admin_only':
      return 'Unavailable - admin-only investigation links'
    case 'project_not_configured':
      return 'Unavailable — PostHog project not configured'
    case 'missing_session':
      return 'Unavailable — no replay session attached'
    case 'missing_submitter':
      return 'Unavailable — no submitter account'
    case 'invalid_session':
      return 'Unavailable — invalid replay session id'
    case 'invalid_submitter':
      return 'Unavailable — invalid submitter id'
    default:
      return 'Unavailable'
  }
}

function FeedbackLinkRow({
  label,
  state,
  linkLabel,
}: {
  label: string
  state: FeedbackLinkState
  linkLabel: string
}) {
  return (
    <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 p-3">
      <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">{label}</p>
      {state.status === 'available' ? (
        <a
          href={state.href}
          target="_blank"
          rel="noreferrer"
          className="mt-1 inline-flex text-xs font-medium text-accent underline underline-offset-2 hover:brightness-110"
        >
          {linkLabel}
        </a>
      ) : (
        <div className="mt-1 space-y-0.5">
          <p className="text-xs font-medium text-warn">{feedbackUnavailableLabel(state.reason)}</p>
          <p className="text-[10px] text-fg-3">{state.message}</p>
          <p className="text-[10px] text-fg-3">state: {state.reason}</p>
        </div>
      )}
      {state.status === 'available' && (
        <p className="mt-1 text-[10px] text-fg-3">{state.message}</p>
      )}
    </div>
  )
}

export default function AdminFeedbackInbox({ canAdmin = true }: { canAdmin?: boolean }) {
  const [draftFilters, setDraftFilters] = useState<AdminFeedbackFilterState>({ ...EMPTY_FILTERS })
  const [filters, setFilters] = useState<AdminFeedbackFilterState>({ ...EMPTY_FILTERS })
  const [offset, setOffset] = useState(0)
  const [list, setList] = useState<AdminFeedbackListResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<AdminFeedbackItem | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [exporting, setExporting] = useState(false)
  const [conflictMessage, setConflictMessage] = useState<string | null>(null)
  const [editStatus, setEditStatus] = useState<FeedbackStatus>('new')
  const [editAssignee, setEditAssignee] = useState('')
  const [editTags, setEditTags] = useState('')
  const [reason, setReason] = useState('')

  const loadList = useCallback(
    async (activeFilters: AdminFeedbackFilterState, activeOffset: number) => {
      setLoading(true)
      setError(null)
      try {
        const payload = await apiClient.getAdminFeedback({
          ...(activeFilters as AdminFeedbackFilters),
          limit: ADMIN_FEEDBACK_PAGE_SIZE,
          offset: activeOffset,
        })
        setList(payload)
      } catch (err) {
        setError(err instanceof Error ? err.message : 'Failed to load product feedback')
      } finally {
        setLoading(false)
      }
    },
    [],
  )

  useEffect(() => {
    void loadList(filters, offset)
  }, [loadList, filters, offset])

  const loadDetail = useCallback(async (id: string) => {
    setDetailLoading(true)
    try {
      const item = await apiClient.getAdminFeedbackItem(id)
      setSelected(item)
      setEditStatus(item.status)
      setEditAssignee(item.assignee_user_id ?? '')
      setEditTags(item.tags.join(', '))
      setReason('')
      return item
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to load feedback detail')
      return null
    } finally {
      setDetailLoading(false)
    }
  }, [])

  const applyFilters = () => {
    setOffset(0)
    setFilters({ ...draftFilters })
  }

  const clearFilters = () => {
    setDraftFilters({ ...EMPTY_FILTERS })
    setFilters({ ...EMPTY_FILTERS })
    setOffset(0)
  }

  const refreshCurrent = async () => {
    await loadList(filters, offset)
    if (selected) await loadDetail(selected.id)
  }

  const handleSave = async () => {
    if (!canAdmin || !selected) return
    const cleanedReason = reason.trim()
    if (cleanedReason.length < 3) {
      toast.error('Enter a reason of at least 3 characters')
      return
    }
    const nextAssignee = editAssignee.trim() || null
    const nextTags = parseFeedbackTags(editTags)
    const statusChanged = editStatus !== selected.status
    const assigneeChanged = nextAssignee !== (selected.assignee_user_id ?? null)
    const tagsChanged = nextTags.join('\u0000') !== selected.tags.join('\u0000')
    if (!statusChanged && !assigneeChanged && !tagsChanged) {
      toast.error('No feedback changes to save')
      return
    }
    const update: AdminFeedbackUpdateInput = {
      expected_version: selected.version,
      reason: cleanedReason,
    }
    if (statusChanged) update.status = editStatus
    if (assigneeChanged) update.assignee_user_id = nextAssignee
    if (tagsChanged) update.tags = nextTags
    if (statusChanged && (editStatus === 'duplicate' || editStatus === 'closed')) {
      if (!window.confirm(`Mark this feedback as ${editStatus}?`)) return
      Object.assign(update, { confirm: true })
    }
    setSaving(true)
    setConflictMessage(null)
    try {
      const updated = await apiClient.updateAdminFeedback(selected.id, update)
      setSelected(updated)
      setEditStatus(updated.status)
      setEditAssignee(updated.assignee_user_id ?? '')
      setEditTags(updated.tags.join(', '))
      setReason('')
      toast.success('Feedback updated and audited')
      await loadList(filters, offset)
    } catch (err) {
      if (isFeedbackVersionConflict(err)) {
        const message = 'Feedback changed elsewhere (409). Reloading the latest version.'
        setConflictMessage(message)
        toast.error(message)
        const latest = await loadDetail(selected.id)
        if (latest) {
          setSelected(latest)
          setEditStatus(latest.status)
          setEditAssignee(latest.assignee_user_id ?? '')
          setEditTags(latest.tags.join(', '))
        }
        await loadList(filters, offset)
      } else {
        toast.error(err instanceof Error ? err.message : 'Feedback update failed')
      }
    } finally {
      setSaving(false)
    }
  }

  const exportCsv = async () => {
    if (!canAdmin) return
    setExporting(true)
    try {
      // Export uses the same applied filters as the visible list request.
      const blob = await apiClient.downloadAdminFeedbackCsv(filters as AdminFeedbackFilters)
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = 'latexy-product-feedback.csv'
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      URL.revokeObjectURL(url)
      toast.success('Feedback CSV exported (filters preserved)')
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Feedback export failed')
    } finally {
      setExporting(false)
    }
  }

  const feedbackLinkConfig = useMemo(() => analyticsFeedbackLinkConfig(), [])
  const replayLink = useMemo(
    () =>
      selected
        ? feedbackReplayLink({
            config: feedbackLinkConfig,
            analyticsConsentGranted: selected.analytics_consent_granted,
            analyticsSessionId: selected.analytics_session_id,
            submitterUserId: selected.submitter_user_id,
          })
        : null,
    [selected, feedbackLinkConfig],
  )
  const personLink = useMemo(
    () =>
      selected
        ? feedbackPersonLink({
            config: feedbackLinkConfig,
            analyticsConsentGranted: selected.analytics_consent_granted,
            analyticsSessionId: selected.analytics_session_id,
            submitterUserId: selected.submitter_user_id,
          })
        : null,
    [selected, feedbackLinkConfig],
  )

  const items = list?.items ?? []
  const hasPrevious = offset > 0
  const hasNext = Boolean(list?.has_more)

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 className="text-lg font-semibold text-fg">Product feedback inbox</h2>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Triage first-party customer feedback. Messages are plain text and never rendered as HTML.
            Support can read the inbox; only admins can mutate status, assignee, tags or export CSV.
            Replay and person links are admin-only and require a configured PostHog project and recorded analytics consent.
          </p>
        </div>
        {canAdmin && (
          <button
            type="button"
            onClick={() => void exportCsv()}
            disabled={exporting}
            className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-50"
          >
            {exporting ? 'Exporting…' : 'Export CSV (current filters)'}
          </button>
        )}
      </div>

      {!canAdmin && (
        <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/50 px-4 py-3 text-xs text-fg-2">
          Read-only inbox: support can view feedback and details. Triage changes and CSV export are admin-only.
        </div>
      )}

      <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4" aria-label="Feedback filters">
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          <label className="text-[11px] font-medium text-fg-2">
            Status
            <select
              value={draftFilters.status ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, status: event.target.value }))}
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              <option value="">All statuses</option>
              {ADMIN_FEEDBACK_STATUSES.map((status) => (
                <option key={status} value={status}>
                  {ADMIN_FEEDBACK_STATUS_LABELS[status]}
                </option>
              ))}
            </select>
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            Category
            <select
              value={draftFilters.category ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, category: event.target.value }))}
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              <option value="">All categories</option>
              {ADMIN_FEEDBACK_CATEGORIES.map((category) => (
                <option key={category} value={category}>
                  {ADMIN_FEEDBACK_CATEGORY_LABELS[category]}
                </option>
              ))}
            </select>
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            Assignee (me, unassigned or user id)
            <input
              value={draftFilters.assignee ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, assignee: event.target.value }))}
              maxLength={64}
              placeholder="me / unassigned / UUID"
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            />
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            Tag
            <input
              value={draftFilters.tag ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, tag: event.target.value }))}
              maxLength={32}
              placeholder="lowercase-slug"
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            />
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            Tenant id
            <input
              value={draftFilters.tenant_id ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, tenant_id: event.target.value }))}
              maxLength={36}
              placeholder="UUID"
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            />
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            Start date
            <input
              type="date"
              value={draftFilters.start_date ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, start_date: event.target.value }))}
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            />
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            End date
            <input
              type="date"
              value={draftFilters.end_date ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, end_date: event.target.value }))}
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            />
          </label>
          <label className="text-[11px] font-medium text-fg-2">
            Search message
            <input
              value={draftFilters.search ?? ''}
              onChange={(event) => setDraftFilters((prev) => ({ ...prev, search: event.target.value }))}
              maxLength={100}
              placeholder="literal text; % and _ are escaped"
              className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            />
          </label>
        </div>
        <div className="mt-3 flex flex-wrap gap-2">
          <button
            type="button"
            onClick={applyFilters}
            className="rounded bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:brightness-110"
          >
            Apply filters
          </button>
          <button
            type="button"
            onClick={clearFilters}
            className="rounded border border-line px-3 py-1.5 text-xs text-fg-2 hover:bg-surface-2"
          >
            Clear filters
          </button>
          <button
            type="button"
            onClick={() => void refreshCurrent()}
            className="rounded border border-line px-3 py-1.5 text-xs text-fg-2 hover:bg-surface-2"
          >
            Refresh
          </button>
        </div>
      </section>

      <div className="grid gap-5 xl:grid-cols-[minmax(0,1fr)_minmax(0,1.25fr)]">
        <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4" aria-label="Feedback list">
          <div className="mb-3 flex items-center justify-between text-xs text-fg-3">
            <span>
              {list ? `${list.total} feedback item${list.total === 1 ? '' : 's'}` : 'Loading feedback'}
            </span>
            <span>
              Showing {items.length === 0 ? 0 : offset + 1}–{offset + items.length}
            </span>
          </div>
          {loading && <p className="text-xs text-fg-3">Loading feedback…</p>}
          {error && (
            <div className="rounded border border-danger/30 bg-danger/10 p-3 text-xs text-danger">
              {error}
            </div>
          )}
          {!loading && !error && items.length === 0 && (
            <p className="text-xs text-fg-3">No feedback matches these filters.</p>
          )}
          <ul className="space-y-2">
            {items.map((item) => (
              <li key={item.id}>
                <button
                  type="button"
                  onClick={() => void loadDetail(item.id)}
                  className={`w-full rounded-[var(--radius-md)] border p-3 text-left transition ${
                    selected?.id === item.id
                      ? 'border-accent bg-accent-soft/40'
                      : 'border-line bg-surface-2/30 hover:bg-surface-2'
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-fg">
                      {ADMIN_FEEDBACK_CATEGORY_LABELS[item.category]}
                    </span>
                    <span className="rounded-full border border-line px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-fg-2">
                      {ADMIN_FEEDBACK_STATUS_LABELS[item.status]}
                    </span>
                  </div>
                  <p className="mt-1 whitespace-pre-wrap break-words text-xs text-fg-2 line-clamp-3">
                    {item.message}
                  </p>
                  <div className="mt-2 flex flex-wrap gap-1 text-[10px] text-fg-3">
                    <span>{formatDateTime(item.created_at)}</span>
                    {item.route && <span className="font-mono">{item.route}</span>}
                    {item.tags.map((tag) => (
                      <span key={tag} className="rounded border border-line px-1.5 py-0.5">
                        {tag}
                      </span>
                    ))}
                  </div>
                </button>
              </li>
            ))}
          </ul>
          <div className="mt-3 flex items-center justify-between gap-2">
            <button
              type="button"
              disabled={!hasPrevious}
              onClick={() => setOffset(Math.max(0, offset - ADMIN_FEEDBACK_PAGE_SIZE))}
              className="rounded border border-line px-3 py-1 text-xs text-fg-2 disabled:opacity-40"
            >
              Previous
            </button>
            <span className="text-[10px] text-fg-3">Page offset {offset}</span>
            <button
              type="button"
              disabled={!hasNext}
              onClick={() => setOffset(offset + ADMIN_FEEDBACK_PAGE_SIZE)}
              className="rounded border border-line px-3 py-1 text-xs text-fg-2 disabled:opacity-40"
            >
              Next
            </button>
          </div>
        </section>

        <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4" aria-label="Feedback detail">
          {!selected && (
            <p className="text-xs text-fg-3">Select a feedback item to view its full message and triage controls.</p>
          )}
          {detailLoading && <p className="text-xs text-fg-3">Loading feedback detail…</p>}
          {selected && !detailLoading && (
            <div className="space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-2">
                <div>
                  <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">Feedback detail</p>
                  <h3 className="text-sm font-semibold text-fg">
                    {ADMIN_FEEDBACK_CATEGORY_LABELS[selected.category]}
                  </h3>
                  <p className="mt-1 font-mono text-[10px] text-fg-3">{selected.id}</p>
                </div>
                <span className="rounded-full border border-line px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-fg-2">
                  {ADMIN_FEEDBACK_STATUS_LABELS[selected.status]}
                </span>
              </div>

              <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-3">
                <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">Message (plain text)</p>
                <p className="mt-1 whitespace-pre-wrap break-words text-xs leading-relaxed text-fg">
                  {selected.message}
                </p>
              </div>

              <dl className="grid gap-2 text-[11px] sm:grid-cols-2">
                <div>
                  <dt className="text-fg-3">Submitter</dt>
                  <dd className="font-mono text-fg-2">
                    {selected.submitter_user_id ? shortId(selected.submitter_user_id, 12) : 'Unavailable'}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-3">Tenant</dt>
                  <dd className="font-mono text-fg-2">
                    {selected.tenant_id ? shortId(selected.tenant_id, 12) : 'None'}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-3">Route</dt>
                  <dd className="font-mono text-fg-2">{selected.route ?? 'Not captured'}</dd>
                </div>
                <div>
                  <dt className="text-fg-3">Created / updated</dt>
                  <dd className="text-fg-2">
                    {formatDateTime(selected.created_at)} / {formatDateTime(selected.updated_at)}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-3">Consent</dt>
                  <dd className="text-fg-2">
                    {selected.analytics_consent_granted ? 'Granted (verified)' : 'Not granted'}
                    {selected.consent_recorded_at ? ` · ${formatDateTime(selected.consent_recorded_at)}` : ''}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-3">Replay</dt>
                  <dd className="text-fg-2">
                    {selected.replay_available ? 'Available' : 'Unavailable'}
                  </dd>
                </div>
                <div>
                  <dt className="text-fg-3">Version</dt>
                  <dd className="text-fg-2">v{selected.version}</dd>
                </div>
                <div>
                  <dt className="text-fg-3">Tags</dt>
                  <dd className="flex flex-wrap gap-1">
                    {selected.tags.length > 0 ? (
                      selected.tags.map((tag) => (
                        <span key={tag} className="rounded border border-line px-1.5 py-0.5 text-[10px] text-fg-2">
                          {tag}
                        </span>
                      ))
                    ) : (
                      <span className="text-fg-3">No tags</span>
                    )}
                  </dd>
                </div>
              </dl>

              {canAdmin && (
                <div className="grid gap-2 sm:grid-cols-2">
                  {replayLink && (
                    <FeedbackLinkRow
                      label="Consented replay link"
                      state={replayLink}
                      linkLabel="Open session replay"
                    />
                  )}
                  {personLink && (
                    <FeedbackLinkRow
                      label="Person investigation link"
                      state={personLink}
                      linkLabel="Open PostHog person search"
                    />
                  )}
                </div>
              )}

              {canAdmin ? (
                <div className="space-y-3 border-t border-line pt-4">
                  <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">Triage</p>
                  {conflictMessage && (
                    <div role="alert" className="rounded border border-warn/40 bg-warn/10 px-3 py-2 text-xs text-warn">
                      {conflictMessage}
                    </div>
                  )}
                  <div className="grid gap-3 sm:grid-cols-2">
                    <label className="text-[11px] font-medium text-fg-2">
                      Status
                      <select
                        value={editStatus}
                        onChange={(event) => setEditStatus(event.target.value as FeedbackStatus)}
                        className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                      >
                        {ADMIN_FEEDBACK_STATUSES.map((status) => (
                          <option key={status} value={status}>
                            {ADMIN_FEEDBACK_STATUS_LABELS[status]}
                          </option>
                        ))}
                      </select>
                    </label>
                    <label className="text-[11px] font-medium text-fg-2">
                      Assignee user id (blank to unassign)
                      <input
                        value={editAssignee}
                        onChange={(event) => setEditAssignee(event.target.value)}
                        maxLength={36}
                        placeholder="admin or support UUID"
                        className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                      />
                    </label>
                  </div>
                  <label className="block text-[11px] font-medium text-fg-2">
                    Tags (comma separated lowercase slugs, max 8)
                    <input
                      value={editTags}
                      onChange={(event) => setEditTags(event.target.value)}
                      className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                    />
                  </label>
                  <label className="block text-[11px] font-medium text-fg-2">
                    Reason (required, audited)
                    <input
                      value={reason}
                      onChange={(event) => setReason(event.target.value)}
                      maxLength={1000}
                      placeholder="At least 3 characters"
                      className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                    />
                  </label>
                  <p className="text-[10px] text-fg-3">
                    Optimistic concurrency uses expected_version={selected.version}; concurrent edits return 409 and
                    reload the latest version. Duplicate/closed changes ask for confirmation. Audit rows store
                    allowlisted fields plus message length/hash, never the message body.
                  </p>
                  <button
                    type="button"
                    onClick={() => void handleSave()}
                    disabled={saving}
                    className="rounded bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:brightness-110 disabled:opacity-50"
                  >
                    {saving ? 'Saving…' : 'Save triage update'}
                  </button>
                </div>
              ) : (
                <p className="border-t border-line pt-3 text-xs text-fg-3">
                  Support has read-only access. Ask an admin to change status, assignee or tags.
                </p>
              )}
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
