'use client'

import { useCallback, useEffect, useMemo, useState } from 'react'
import { toast } from 'sonner'
import {
  apiClient,
  type AdminFeatureRequest,
  type AdminFeatureRequestSort,
  type AdminFeatureRequestUpdateInput,
  type FeatureRequestStatus,
  type FeatureRequestVisibility,
} from '@/lib/api-client'
import {
  FEATURE_REQUEST_STATUSES,
  FEATURE_REQUEST_STATUS_LABELS,
  buildMergePreview,
  isVersionConflict,
  mergeScopesMatch,
  statusBadgeTone,
} from '@/lib/feature-requests'
import { formatDateTime, shortId } from './admin-format'

const PAGE_SIZE = 20

type PanelMode = 'edit' | 'merge' | 'delete' | null

function messageOf(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

export default function AdminFeatureRequests() {
  const [items, setItems] = useState<AdminFeatureRequest[]>([])
  const [total, setTotal] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const [statusFilter, setStatusFilter] = useState<FeatureRequestStatus | ''>('')
  const [visibilityFilter, setVisibilityFilter] = useState<FeatureRequestVisibility | ''>('')
  const [tenantFilter, setTenantFilter] = useState('')
  const [authorFilter, setAuthorFilter] = useState('')
  const [search, setSearch] = useState('')
  const [sort, setSort] = useState<AdminFeatureRequestSort>('new')
  const [includeDeleted, setIncludeDeleted] = useState(false)

  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [activeItem, setActiveItem] = useState<AdminFeatureRequest | null>(null)
  const [panel, setPanel] = useState<PanelMode>(null)
  const [reason, setReason] = useState('')
  const [confirm, setConfirm] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)

  const [editTitle, setEditTitle] = useState('')
  const [editBody, setEditBody] = useState('')
  const [editStatus, setEditStatus] = useState<FeatureRequestStatus>('open')
  const [editVisibility, setEditVisibility] = useState<FeatureRequestVisibility>('public')
  const [editTenantId, setEditTenantId] = useState('')

  const [mergeTargetId, setMergeTargetId] = useState('')
  const [mergeTargetSearch, setMergeTargetSearch] = useState('')
  const [mergeTargets, setMergeTargets] = useState<AdminFeatureRequest[]>([])
  const [mergeTargetsLoading, setMergeTargetsLoading] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const response = await apiClient.getAdminFeatureRequests({
        status: statusFilter || undefined,
        visibility: visibilityFilter || undefined,
        tenantId: tenantFilter.trim() || undefined,
        authorUserId: authorFilter.trim() || undefined,
        search: search.trim() || undefined,
        sort,
        includeDeleted,
        limit: PAGE_SIZE,
        offset,
      })
      setItems(response.items)
      setTotal(response.total)
      setHasMore(response.has_more)
    } catch (err) {
      setError(messageOf(err))
    } finally {
      setLoading(false)
    }
  }, [
    authorFilter,
    includeDeleted,
    offset,
    search,
    sort,
    statusFilter,
    tenantFilter,
    visibilityFilter,
  ])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    if (panel !== 'merge' || !selectedId) {
      setMergeTargets([])
      return
    }
    let cancelled = false
    const timer = setTimeout(() => {
      setMergeTargetsLoading(true)
      void apiClient
        .getAdminFeatureRequestMergeTargets(selectedId, {
          search: mergeTargetSearch.trim() || undefined,
          limit: 100,
        })
        .then((response) => {
          if (!cancelled) setMergeTargets(response.items)
        })
        .catch((err: unknown) => {
          if (!cancelled) {
            setMergeTargets([])
            setError(messageOf(err))
          }
        })
        .finally(() => {
          if (!cancelled) setMergeTargetsLoading(false)
        })
    }, 150)
    return () => {
      cancelled = true
      clearTimeout(timer)
    }
  }, [mergeTargetSearch, panel, selectedId])

  // Snapshot the row when a moderation panel opens so list reloads cannot
  // silently swap in a newer version while the form still holds older values.
  const selected = activeItem
  const mergeTarget = useMemo(
    () => mergeTargets.find((item) => item.id === mergeTargetId) ?? null,
    [mergeTargetId, mergeTargets],
  )
  const mergePreview = useMemo(
    () => (selected && mergeTarget && selected.id !== mergeTarget.id
      ? buildMergePreview(selected, mergeTarget)
      : null),
    [mergeTarget, selected],
  )

  const openPanel = (item: AdminFeatureRequest, mode: Exclude<PanelMode, null>) => {
    setSelectedId(item.id)
    setActiveItem(item)
    setPanel(mode)
    setReason('')
    setConfirm(false)
    setError(null)
    setNotice(null)
    if (mode === 'edit') {
      setEditTitle(item.title)
      setEditBody(item.body)
      setEditStatus(item.status)
      setEditVisibility(item.visibility)
      setEditTenantId(item.tenant_id ?? '')
    }
    if (mode === 'merge') {
      setMergeTargetId('')
      setMergeTargetSearch('')
      setMergeTargets([])
    }
  }

  const handleFailure = async (err: unknown, actionLabel: string) => {
    if (isVersionConflict(err)) {
      const message = 'Feature request changed elsewhere. Reloading the latest version.'
      setNotice(message)
      toast.error(message)
      // Close the stale form so a second Save cannot send old values against
      // the refreshed version.
      setPanel(null)
      setSelectedId(null)
      setActiveItem(null)
      setConfirm(false)
      setReason('')
      setMergeTargetId('')
      setMergeTargetSearch('')
      await load()
      return
    }
    const message = messageOf(err)
    setError(message)
    toast.error(`${actionLabel} failed: ${message}`)
  }

  const saveEdit = async () => {
    if (!selected) return
    if (!reason.trim()) {
      setError('Enter a reason of at least 3 characters for this audited action')
      return
    }
    if (!confirm) {
      setError('Tick the confirmation box before saving this moderation change')
      return
    }
    const payload: AdminFeatureRequestUpdateInput = {
      expected_version: selected.version,
      reason: reason.trim(),
      confirm: true,
    }
    if (editTitle !== selected.title) payload.title = editTitle
    if (editBody !== selected.body) payload.body = editBody
    if (editStatus !== selected.status) payload.status = editStatus
    if (editVisibility !== selected.visibility) payload.visibility = editVisibility
    const nextTenantId = editVisibility === 'tenant' ? editTenantId.trim() || null : null
    const currentTenantId = selected.tenant_id ?? null
    if (editVisibility === selected.visibility && nextTenantId !== currentTenantId) {
      payload.tenant_id = nextTenantId
    } else if (editVisibility !== selected.visibility && editVisibility === 'tenant') {
      payload.tenant_id = nextTenantId
    }
    const hasChanges =
      payload.title !== undefined ||
      payload.body !== undefined ||
      payload.status !== undefined ||
      payload.visibility !== undefined ||
      payload.tenant_id !== undefined
    if (!hasChanges) {
      setError('No feature request changes to save')
      return
    }
    setBusy('edit')
    setError(null)
    setNotice(null)
    try {
      await apiClient.updateAdminFeatureRequest(selected.id, payload)
      toast.success('Feature request updated and audited')
      setPanel(null)
      await load()
    } catch (err) {
      await handleFailure(err, 'Update')
    } finally {
      setBusy(null)
    }
  }

  const saveMerge = async () => {
    if (!selected || !mergeTarget || !mergePreview) return
    if (!reason.trim()) {
      setError('Enter a reason of at least 3 characters for this audited merge')
      return
    }
    if (!confirm) {
      setError('Tick the confirmation box before merging feature requests')
      return
    }
    if (!mergeScopesMatch(selected, mergeTarget)) {
      setError('Source and target must share visibility and tenant scope')
      return
    }
    setBusy('merge')
    setError(null)
    setNotice(null)
    try {
      const result = await apiClient.mergeAdminFeatureRequest(selected.id, {
        target_request_id: mergeTarget.id,
        expected_version: selected.version,
        reason: reason.trim(),
        confirm: true,
      })
      toast.success(
        `Merged ${result.source.id.slice(0, 8)} into ${result.target.id.slice(0, 8)} · ` +
          `${result.transferred_votes} transferred, ${result.deduped_votes} deduped`,
      )
      setPanel(null)
      await load()
    } catch (err) {
      await handleFailure(err, 'Merge')
    } finally {
      setBusy(null)
    }
  }

  const softDelete = async () => {
    if (!selected) return
    if (!reason.trim()) {
      setError('Enter a reason of at least 3 characters for this soft delete')
      return
    }
    if (!confirm) {
      setError('Tick the confirmation box before soft-deleting this request')
      return
    }
    if (!window.confirm('Soft-delete this feature request? The row is retained for audit.')) {
      return
    }
    setBusy('delete')
    setError(null)
    setNotice(null)
    try {
      await apiClient.deleteAdminFeatureRequest(selected.id, {
        expected_version: selected.version,
        reason: reason.trim(),
        confirm: true,
      })
      toast.success('Feature request soft-deleted and audited')
      setPanel(null)
      await load()
    } catch (err) {
      await handleFailure(err, 'Delete')
    } finally {
      setBusy(null)
    }
  }

  return (
    <section className="space-y-4">
      <div>
        <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Product</p>
        <h2 className="mt-1 text-xl font-semibold text-fg">Feature Requests</h2>
        <p className="mt-1 text-sm text-fg-2">
          Moderate public and tenant feature requests, merge duplicates and transfer votes with
          optimistic concurrency. Bodies never enter the audit log; only lengths and SHA-256
          digests are recorded.
        </p>
      </div>

      <div className="flex flex-wrap items-end gap-2 rounded-[var(--radius-lg)] border border-line bg-surface p-3">
        <label className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Status
          <select
            aria-label="Filter feature requests by status"
            value={statusFilter}
            onChange={(event) => {
              setStatusFilter(event.target.value as FeatureRequestStatus | '')
              setOffset(0)
            }}
            className="mt-1 block rounded border border-line bg-bg px-2 py-1 text-xs text-fg"
          >
            <option value="">All statuses</option>
            {FEATURE_REQUEST_STATUSES.map((status) => (
              <option key={status} value={status}>
                {FEATURE_REQUEST_STATUS_LABELS[status]}
              </option>
            ))}
          </select>
        </label>
        <label className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Visibility
          <select
            aria-label="Filter feature requests by visibility"
            value={visibilityFilter}
            onChange={(event) => {
              setVisibilityFilter(event.target.value as FeatureRequestVisibility | '')
              setOffset(0)
            }}
            className="mt-1 block rounded border border-line bg-bg px-2 py-1 text-xs text-fg"
          >
            <option value="">All scopes</option>
            <option value="public">Public</option>
            <option value="tenant">Tenant</option>
          </select>
        </label>
        <label className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Tenant id
          <input
            aria-label="Filter feature requests by tenant"
            value={tenantFilter}
            onChange={(event) => {
              setTenantFilter(event.target.value)
              setOffset(0)
            }}
            placeholder="tenant uuid"
            className="mt-1 block w-44 rounded border border-line bg-bg px-2 py-1 text-xs text-fg"
          />
        </label>
        <label className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Author id
          <input
            aria-label="Filter feature requests by author"
            value={authorFilter}
            onChange={(event) => {
              setAuthorFilter(event.target.value)
              setOffset(0)
            }}
            placeholder="author uuid"
            className="mt-1 block w-44 rounded border border-line bg-bg px-2 py-1 text-xs text-fg"
          />
        </label>
        <label className="min-w-[180px] flex-1 text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Search
          <input
            aria-label="Search feature request title or body"
            value={search}
            onChange={(event) => {
              setSearch(event.target.value)
              setOffset(0)
            }}
            maxLength={100}
            placeholder="bounded text search"
            className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1 text-xs text-fg"
          />
        </label>
        <label className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Sort
          <select
            aria-label="Sort feature requests"
            value={sort}
            onChange={(event) => {
              setSort(event.target.value as AdminFeatureRequestSort)
              setOffset(0)
            }}
            className="mt-1 block rounded border border-line bg-bg px-2 py-1 text-xs text-fg"
          >
            <option value="new">Newest</option>
            <option value="top">Most voted</option>
            <option value="updated">Recently updated</option>
            <option value="status">Status</option>
          </select>
        </label>
        <label className="flex items-center gap-1.5 pb-1 text-xs text-fg-2">
          <input
            type="checkbox"
            checked={includeDeleted}
            onChange={(event) => {
              setIncludeDeleted(event.target.checked)
              setOffset(0)
            }}
          />
          Include deleted
        </label>
      </div>

      {error ? (
        <div role="alert" className="rounded border border-err/30 bg-err/10 px-3 py-2 text-xs text-err">
          {error}
        </div>
      ) : null}
      {notice ? (
        <div aria-live="polite" className="rounded border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          {notice}
        </div>
      ) : null}

      <div className="overflow-x-auto rounded-[var(--radius-lg)] border border-line bg-surface">
        <table className="w-full min-w-[960px] border-collapse text-sm">
          <thead>
            <tr className="border-b border-line text-left text-[10px] uppercase tracking-wide text-fg-3">
              <th className="px-3 py-2">Request</th>
              <th className="px-3 py-2">Status</th>
              <th className="px-3 py-2">Visibility</th>
              <th className="px-3 py-2">Author</th>
              <th className="px-3 py-2">Votes</th>
              <th className="px-3 py-2">Updated</th>
              <th className="px-3 py-2">Actions</th>
            </tr>
          </thead>
          <tbody>
            {items.map((item) => (
              <tr key={item.id} className="border-b border-line align-top last:border-b-0">
                <td className="max-w-[320px] px-3 py-2">
                  <p className="font-medium text-fg">{item.title}</p>
                  <p className="mt-1 line-clamp-3 whitespace-pre-wrap break-words text-xs text-fg-3">
                    {item.body}
                  </p>
                  {item.merged_into_request_id ? (
                    <p className="mt-1 text-[10px] text-warn">
                      merged into {shortId(item.merged_into_request_id, 8)}
                    </p>
                  ) : null}
                  {item.deleted_at ? (
                    <p className="mt-1 text-[10px] text-err">
                      soft-deleted {formatDateTime(item.deleted_at)}
                    </p>
                  ) : null}
                </td>
                <td className="px-3 py-2">
                  <span
                    className={`inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${statusBadgeTone(item.status)}`}
                  >
                    {FEATURE_REQUEST_STATUS_LABELS[item.status]}
                  </span>
                </td>
                <td className="px-3 py-2 text-xs text-fg-2">
                  {item.visibility}
                  {item.tenant_id ? (
                    <span className="mt-1 block font-mono text-[10px] text-fg-3">
                      {shortId(item.tenant_id, 8)}
                    </span>
                  ) : null}
                </td>
                <td className="px-3 py-2 font-mono text-[10px] text-fg-3">
                  {shortId(item.author_user_id, 8)}
                </td>
                <td className="px-3 py-2 font-mono text-xs text-fg">{item.vote_count}</td>
                <td className="px-3 py-2 text-[10px] text-fg-3">
                  {formatDateTime(item.updated_at)}
                  <span className="mt-0.5 block">v{item.version}</span>
                </td>
                <td className="px-3 py-2">
                  <div className="flex flex-wrap gap-1">
                    <button
                      type="button"
                      onClick={() => openPanel(item, 'edit')}
                      className="rounded border border-line px-2 py-0.5 text-[10px] text-fg-2 hover:bg-surface-2"
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      onClick={() => openPanel(item, 'merge')}
                      disabled={Boolean(item.merged_into_request_id) || Boolean(item.deleted_at)}
                      className="rounded border border-line px-2 py-0.5 text-[10px] text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                    >
                      Merge
                    </button>
                    <button
                      type="button"
                      onClick={() => openPanel(item, 'delete')}
                      disabled={Boolean(item.deleted_at)}
                      className="rounded border border-err/30 px-2 py-0.5 text-[10px] text-err hover:bg-err/5 disabled:opacity-40"
                    >
                      Delete
                    </button>
                  </div>
                </td>
              </tr>
            ))}
            {!loading && items.length === 0 ? (
              <tr>
                <td colSpan={7} className="px-3 py-6 text-center text-xs text-fg-3">
                  No feature requests match these filters.
                </td>
              </tr>
            ) : null}
          </tbody>
        </table>
      </div>

      <div className="flex items-center justify-between gap-2 text-xs text-fg-3">
        <span>
          {loading ? 'Loading…' : `${total} request${total === 1 ? '' : 's'} · page ${Math.floor(offset / PAGE_SIZE) + 1}`}
        </span>
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
            disabled={loading || offset <= 0}
            className="rounded border border-line px-2 py-1 text-fg-2 disabled:opacity-40"
          >
            Previous
          </button>
          <button
            type="button"
            onClick={() => setOffset(offset + PAGE_SIZE)}
            disabled={loading || !hasMore}
            className="rounded border border-line px-2 py-1 text-fg-2 disabled:opacity-40"
          >
            Next
          </button>
        </div>
      </div>

      {selected && panel ? (
        <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <p className="text-[10px] uppercase tracking-[0.18em] text-fg-3">
                {panel === 'edit' ? 'Moderate request' : panel === 'merge' ? 'Merge duplicate' : 'Soft delete request'}
              </p>
              <h3 className="mt-1 text-sm font-semibold text-fg">{selected.title}</h3>
              <p className="mt-0.5 font-mono text-[10px] text-fg-3">
                {selected.id} · version {selected.version}
              </p>
            </div>
            <button
              type="button"
              onClick={() => {
                setPanel(null)
                setSelectedId(null)
                setActiveItem(null)
              }}
              className="rounded border border-line px-2 py-1 text-[10px] text-fg-3"
            >
              Close
            </button>
          </div>

          {panel === 'edit' ? (
            <div className="mt-4 grid gap-3 md:grid-cols-2">
              <label className="text-xs text-fg-2">
                Title
                <input
                  aria-label="Edit feature request title"
                  value={editTitle}
                  onChange={(event) => setEditTitle(event.target.value)}
                  maxLength={160}
                  className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-xs text-fg-2">
                Status
                <select
                  aria-label="Edit feature request status"
                  value={editStatus}
                  onChange={(event) => setEditStatus(event.target.value as FeatureRequestStatus)}
                  className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                >
                  {FEATURE_REQUEST_STATUSES.map((status) => (
                    <option key={status} value={status}>
                      {FEATURE_REQUEST_STATUS_LABELS[status]}
                    </option>
                  ))}
                </select>
              </label>
              <label className="text-xs text-fg-2 md:col-span-2">
                Body
                <textarea
                  aria-label="Edit feature request body"
                  value={editBody}
                  onChange={(event) => setEditBody(event.target.value)}
                  rows={4}
                  maxLength={4000}
                  className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-xs text-fg-2">
                Visibility
                <select
                  aria-label="Edit feature request visibility"
                  value={editVisibility}
                  onChange={(event) =>
                    setEditVisibility(event.target.value as FeatureRequestVisibility)
                  }
                  className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                >
                  <option value="public">Public</option>
                  <option value="tenant">Tenant</option>
                </select>
              </label>
              {editVisibility === 'tenant' ? (
                <label className="text-xs text-fg-2">
                  Tenant id
                  <input
                    aria-label="Edit feature request tenant id"
                    value={editTenantId}
                    onChange={(event) => setEditTenantId(event.target.value)}
                    placeholder="tenant uuid"
                    className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 font-mono text-xs text-fg"
                  />
                </label>
              ) : null}
              <label className="text-xs text-fg-2 md:col-span-2">
                Reason
                <input
                  aria-label="Reason for feature request edit"
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  maxLength={1000}
                  placeholder="Required audited reason"
                  className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="flex items-center gap-2 text-xs text-fg-2 md:col-span-2">
                <input
                  type="checkbox"
                  checked={confirm}
                  onChange={(event) => setConfirm(event.target.checked)}
                />
                Confirm this moderation change (expected_version {selected.version})
              </label>
              <div className="md:col-span-2">
                <button
                  type="button"
                  onClick={() => void saveEdit()}
                  disabled={busy === 'edit'}
                  className="rounded border border-accent bg-accent-soft px-3 py-1.5 text-xs font-semibold text-accent-strong disabled:opacity-40"
                >
                  {busy === 'edit' ? 'Saving…' : 'Save moderation changes'}
                </button>
              </div>
            </div>
          ) : null}

          {panel === 'merge' ? (
            <div className="mt-4 space-y-3">
              <label className="block text-xs text-fg-2">
                Search merge targets
                <input
                  aria-label="Search merge targets"
                  value={mergeTargetSearch}
                  onChange={(event) => setMergeTargetSearch(event.target.value)}
                  maxLength={100}
                  placeholder="Search title or description across the board"
                  className="mt-1 w-full max-w-xl rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="block text-xs text-fg-2">
                Merge into target request
                <select
                  aria-label="Merge target feature request"
                  value={mergeTargetId}
                  onChange={(event) => setMergeTargetId(event.target.value)}
                  disabled={mergeTargetsLoading}
                  className="mt-1 w-full max-w-xl rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg disabled:opacity-50"
                >
                  <option value="">
                    {mergeTargetsLoading ? 'Loading targets…' : 'Choose target…'}
                  </option>
                  {mergeTargets.map((item) => (
                    <option key={item.id} value={item.id}>
                      {item.title} · {item.status} · {item.vote_count} votes · {item.visibility}
                    </option>
                  ))}
                </select>
                {!mergeTargetsLoading && mergeTargets.length === 0 ? (
                  <span className="mt-1 block text-[10px] text-fg-3">
                    No merge targets match the same visibility and tenant scope.
                  </span>
                ) : null}
              </label>
              {mergePreview ? (
                <div className="rounded border border-line bg-bg p-3 text-xs text-fg-2">
                  <p className="font-semibold text-fg">Merge preview</p>
                  <p className="mt-1">
                    “{mergePreview.sourceTitle}” ({mergePreview.sourceVoteCount} votes) → “
                    {mergePreview.targetTitle}” ({mergePreview.targetVoteCount} votes)
                  </p>
                  <p className="mt-1">
                    Source becomes {mergePreview.resultingStatus}; at most{' '}
                    {mergePreview.maxVotesAfterMerge} votes remain after deduplication.
                  </p>
                  <p className="mt-1 text-fg-3">{mergePreview.warning}</p>
                  {!mergeScopesMatch(selected, mergeTarget!) ? (
                    <p className="mt-1 text-err">
                      Source and target must share the same visibility and tenant scope.
                    </p>
                  ) : null}
                </div>
              ) : null}
              <label className="block text-xs text-fg-2">
                Reason
                <input
                  aria-label="Reason for feature request merge"
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  maxLength={1000}
                  placeholder="Required audited reason"
                  className="mt-1 w-full max-w-xl rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="flex items-center gap-2 text-xs text-fg-2">
                <input
                  type="checkbox"
                  checked={confirm}
                  onChange={(event) => setConfirm(event.target.checked)}
                />
                Confirm merge for expected_version {selected.version}; votes transfer and source
                becomes duplicate
              </label>
              <button
                type="button"
                onClick={() => void saveMerge()}
                disabled={
                  busy === 'merge' ||
                  !mergeTarget ||
                  !mergePreview ||
                  !mergeScopesMatch(selected, mergeTarget)
                }
                className="rounded border border-accent bg-accent-soft px-3 py-1.5 text-xs font-semibold text-accent-strong disabled:opacity-40"
              >
                {busy === 'merge' ? 'Merging…' : 'Merge requests'}
              </button>
            </div>
          ) : null}

          {panel === 'delete' ? (
            <div className="mt-4 space-y-3">
              <p className="text-xs text-fg-2">
                Soft delete keeps the row for audit and hides it from the public board. The source
                votes remain linked for review until retention cleanup.
              </p>
              <label className="block text-xs text-fg-2">
                Reason
                <input
                  aria-label="Reason for feature request soft delete"
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  maxLength={1000}
                  placeholder="Required audited reason"
                  className="mt-1 w-full max-w-xl rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="flex items-center gap-2 text-xs text-fg-2">
                <input
                  type="checkbox"
                  checked={confirm}
                  onChange={(event) => setConfirm(event.target.checked)}
                />
                Confirm soft delete for expected_version {selected.version}
              </label>
              <button
                type="button"
                onClick={() => void softDelete()}
                disabled={busy === 'delete'}
                className="rounded border border-err/40 px-3 py-1.5 text-xs font-semibold text-err disabled:opacity-40"
              >
                {busy === 'delete' ? 'Deleting…' : 'Soft delete request'}
              </button>
            </div>
          ) : null}
        </div>
      ) : null}
    </section>
  )
}
