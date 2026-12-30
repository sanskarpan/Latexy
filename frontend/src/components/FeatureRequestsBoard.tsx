'use client'

import { useCallback, useEffect, useState } from 'react'
import Link from 'next/link'
import { useSession } from '@/lib/auth-client'
import {
  apiClient,
  type FeatureRequestSort,
  type FeatureRequestStatus,
  type FeatureRequestVisibility,
  type PublicFeatureRequest,
  type TenantResponse,
} from '@/lib/api-client'
import {
  FEATURE_REQUEST_STATUSES,
  FEATURE_REQUEST_STATUS_LABELS,
  applyOptimisticVote,
  isVoteAllowed,
  reconcileVote,
  statusBadgeTone,
} from '@/lib/feature-requests'

const PAGE_SIZE = 10

type FeatureRequestScope = 'public' | 'tenant'

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

export default function FeatureRequestsBoard() {
  const { data: session, isPending } = useSession()
  const signedIn = Boolean(session?.user)
  const [requests, setRequests] = useState<PublicFeatureRequest[]>([])
  const [total, setTotal] = useState(0)
  const [hasMore, setHasMore] = useState(false)
  const [statusFilter, setStatusFilter] = useState<FeatureRequestStatus | ''>('')
  const [sort, setSort] = useState<FeatureRequestSort>('top')
  const [scope, setScope] = useState<FeatureRequestScope>('public')
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [votingId, setVotingId] = useState<string | null>(null)
  const [tenants, setTenants] = useState<TenantResponse[]>([])

  const [title, setTitle] = useState('')
  const [body, setBody] = useState('')
  const [visibility, setVisibility] = useState<FeatureRequestVisibility>('public')
  const [tenantId, setTenantId] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const load = useCallback(
    async (overrides?: {
      scope?: FeatureRequestScope
      status?: FeatureRequestStatus | ''
      offset?: number
    }) => {
      const activeScope = overrides?.scope ?? scope
      const activeStatus = overrides?.status !== undefined ? overrides.status : statusFilter
      const activeOffset = overrides?.offset ?? offset
      setLoading(true)
      setError(null)
      try {
        const params = {
          status: activeStatus || undefined,
          sort,
          limit: PAGE_SIZE,
          offset: activeOffset,
        }
        const response =
          activeScope === 'tenant'
            ? await apiClient.getTenantFeatureRequests(params)
            : await apiClient.getFeatureRequests(params)
        setRequests(response.items)
        setTotal(response.total)
        setHasMore(response.has_more)
      } catch (err) {
        setError(errorMessage(err))
      } finally {
        setLoading(false)
      }
    },
    [offset, scope, sort, statusFilter],
  )

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    if (!signedIn) {
      setTenants([])
      setVisibility('public')
      setTenantId('')
      setScope('public')
      return
    }
    let cancelled = false
    void apiClient
      .listMyTenants()
      .then((response) => {
        if (cancelled) return
        setTenants(response)
        if (response.length === 0) {
          setVisibility('public')
          setTenantId('')
          setScope('public')
        }
      })
      .catch(() => {
        if (!cancelled) {
          setTenants([])
          setVisibility('public')
          setTenantId('')
          setScope('public')
        }
      })
    return () => {
      cancelled = true
    }
  }, [signedIn])

  const vote = async (request: PublicFeatureRequest) => {
    if (!signedIn) {
      window.location.href = `/login?redirect=${encodeURIComponent('/feature-requests')}`
      return
    }
    if (!isVoteAllowed(request)) return
    setError(null)
    setNotice(null)
    setVotingId(request.id)
    const previous = requests
    setRequests((items) => applyOptimisticVote(items, request.id))
    try {
      const result = await apiClient.voteFeatureRequest(request.id)
      setRequests((items) =>
        reconcileVote(items, request.id, result.vote_count, result.viewer_has_voted),
      )
      setNotice(
        result.already_voted
          ? 'You already voted for this request.'
          : 'Vote recorded.',
      )
    } catch (err) {
      setRequests(previous)
      setError(errorMessage(err))
    } finally {
      setVotingId(null)
    }
  }

  const submit = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!signedIn) return
    setError(null)
    setNotice(null)
    if (visibility === 'tenant' && !tenantId) {
      setError('Choose one of your tenants for a tenant-scoped request.')
      return
    }
    setSubmitting(true)
    try {
      await apiClient.createFeatureRequest({
        title,
        body,
        visibility,
        tenant_id: visibility === 'tenant' ? tenantId : undefined,
      })
      const nextScope: FeatureRequestScope =
        visibility === 'tenant' ? 'tenant' : 'public'
      setTitle('')
      setBody('')
      setScope(nextScope)
      setStatusFilter('')
      setOffset(0)
      setNotice(
        visibility === 'tenant'
          ? 'Feature request submitted to your tenant board.'
          : 'Feature request submitted.',
      )
      await load({ scope: nextScope, status: '', offset: 0 })
    } catch (err) {
      setError(errorMessage(err))
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="bg-bg text-fg">
      <section className="mx-auto max-w-6xl px-5 py-16 sm:px-8 lg:py-24">
        <div>
          <span className="font-ui text-xs uppercase tracking-[0.18em] text-fg-3">Roadmap</span>
          <h1 className="mt-5 max-w-[18ch] text-balance font-display text-[clamp(2.4rem,6vw,4.6rem)] font-semibold leading-[1.0] tracking-[-0.025em] text-fg">
            Vote on the next <span className="text-accent">Latexy features.</span>
          </h1>
          <p className="mt-6 max-w-[56ch] font-body text-lg text-fg-2">
            Share a product idea, vote once on requests you want most, and follow moderation
            updates from the team. Titles and descriptions are plain text and never require an
            email address.
          </p>
          <p className="mt-3 text-sm text-fg-3">
            See the release log on the{' '}
            <Link className="underline decoration-line underline-offset-4 hover:text-fg" href="/updates">
              product updates page
            </Link>
            .
          </p>
        </div>
      </section>

      <section className="mx-auto grid max-w-6xl gap-8 px-5 pb-24 sm:px-8 lg:grid-cols-[1.6fr_.9fr]">
        <div>
          <div className="flex flex-wrap items-end justify-between gap-3 border-b border-line pb-4">
            <div>
              <h2 className="font-display text-2xl font-semibold text-fg">Feature requests</h2>
              <p className="mt-1 text-sm text-fg-3" aria-live="polite">
                {loading ? 'Loading requests…' : `${total} request${total === 1 ? '' : 's'}`}
              </p>
            </div>
            <div className="flex flex-wrap items-end gap-3">
              {signedIn ? (
                <label className="text-xs font-medium text-fg-2">
                  Board
                  <select
                    aria-label="Feature request board scope"
                    value={scope}
                    onChange={(event) => {
                      setScope(event.target.value as FeatureRequestScope)
                      setOffset(0)
                    }}
                    className="mt-1 block rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-sm text-fg"
                  >
                    <option value="public">Public board</option>
                    <option value="tenant">My tenant requests</option>
                  </select>
                </label>
              ) : null}
              <label className="text-xs font-medium text-fg-2">
                Status
                <select
                  aria-label="Filter feature requests by status"
                  value={statusFilter}
                  onChange={(event) => {
                    setStatusFilter(event.target.value as FeatureRequestStatus | '')
                    setOffset(0)
                  }}
                  className="mt-1 block rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-sm text-fg"
                >
                  <option value="">All statuses</option>
                  {FEATURE_REQUEST_STATUSES.map((status) => (
                    <option key={status} value={status}>
                      {FEATURE_REQUEST_STATUS_LABELS[status]}
                    </option>
                  ))}
                </select>
              </label>
              <label className="text-xs font-medium text-fg-2">
                Sort
                <select
                  aria-label="Sort feature requests"
                  value={sort}
                  onChange={(event) => {
                    setSort(event.target.value as FeatureRequestSort)
                    setOffset(0)
                  }}
                  className="mt-1 block rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-sm text-fg"
                >
                  <option value="top">Most voted</option>
                  <option value="new">Newest</option>
                </select>
              </label>
            </div>
          </div>

          {error ? (
            <div role="alert" className="mt-4 rounded-[var(--radius-md)] border border-err/30 bg-err/10 px-4 py-3 text-sm text-err">
              {error}
            </div>
          ) : null}
          {notice ? (
            <p aria-live="polite" className="mt-4 text-sm text-fg-2">
              {notice}
            </p>
          ) : null}

          <ul className="mt-4 space-y-4">
            {requests.map((request) => {
              const voteAllowed = isVoteAllowed(request)
              const voted = request.viewer_has_voted
              return (
                <li
                  key={request.id}
                  className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
                >
                  <div className="flex flex-wrap items-start justify-between gap-4">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <h3 className="font-display text-xl font-semibold text-fg">{request.title}</h3>
                        <span
                          className={`inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${statusBadgeTone(request.status)}`}
                        >
                          {FEATURE_REQUEST_STATUS_LABELS[request.status]}
                        </span>
                        {request.visibility === 'tenant' ? (
                          <span className="inline-flex rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide text-fg-3">
                            Tenant
                          </span>
                        ) : null}
                      </div>
                      <p className="mt-3 whitespace-pre-wrap break-words font-body text-sm leading-relaxed text-fg-2">
                        {request.body}
                      </p>
                      {request.merged_into_request_id ? (
                        <p className="mt-2 text-xs text-fg-3">
                          Merged into the canonical request.{' '}
                          <Link
                            className="underline underline-offset-4 hover:text-fg"
                            href={`/feature-requests/${request.merged_into_request_id}`}
                          >
                            View canonical request
                          </Link>
                        </p>
                      ) : null}
                    </div>
                    <button
                      type="button"
                      aria-pressed={voted}
                      aria-label={`Vote for ${request.title}`}
                      disabled={!voteAllowed || votingId === request.id}
                      onClick={() => void vote(request)}
                      className={`inline-flex min-w-[5.5rem] flex-col items-center rounded-[var(--radius-md)] border px-3 py-2 text-sm font-semibold transition focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-50 ${
                        voted
                          ? 'border-accent bg-accent-soft text-accent-strong'
                          : 'border-line bg-bg text-fg hover:bg-surface-2'
                      }`}
                    >
                      <span aria-hidden>{voted ? '▲' : '△'}</span>
                      <span>{request.vote_count} votes</span>
                    </button>
                  </div>
                </li>
              )
            })}
            {!loading && requests.length === 0 ? (
              <li className="rounded-[var(--radius-lg)] border border-line bg-surface p-6 text-sm text-fg-3">
                No feature requests match this filter yet.
              </li>
            ) : null}
          </ul>

          <div className="mt-6 flex items-center justify-between gap-3">
            <button
              type="button"
              onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              disabled={loading || offset <= 0}
              className="rounded-[var(--radius-md)] border border-line px-3 py-2 text-sm text-fg-2 hover:bg-surface-2 disabled:opacity-40"
            >
              Previous
            </button>
            <span className="text-xs text-fg-3">
              Page {Math.floor(offset / PAGE_SIZE) + 1}
            </span>
            <button
              type="button"
              onClick={() => setOffset(offset + PAGE_SIZE)}
              disabled={loading || !hasMore}
              className="rounded-[var(--radius-md)] border border-line px-3 py-2 text-sm text-fg-2 hover:bg-surface-2 disabled:opacity-40"
            >
              Next
            </button>
          </div>
        </div>

        <aside className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
          <h2 className="font-display text-2xl font-semibold text-fg">Submit a request</h2>
          {isPending ? (
            <p className="mt-2 text-sm text-fg-3">Checking your session…</p>
          ) : signedIn ? (
            <form onSubmit={(event) => void submit(event)} className="mt-4 space-y-4">
              <label className="block text-xs font-medium text-fg-2">
                Title
                <input
                  aria-label="Feature request title"
                  value={title}
                  onChange={(event) => setTitle(event.target.value)}
                  minLength={5}
                  maxLength={160}
                  required
                  className="mt-1 w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-sm text-fg"
                />
              </label>
              <label className="block text-xs font-medium text-fg-2">
                Details
                <textarea
                  aria-label="Feature request details"
                  value={body}
                  onChange={(event) => setBody(event.target.value)}
                  minLength={20}
                  maxLength={4000}
                  rows={5}
                  required
                  className="mt-1 w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-sm text-fg"
                />
              </label>
              <label className="block text-xs font-medium text-fg-2">
                Visibility
                <select
                  aria-label="Feature request visibility"
                  value={visibility}
                  onChange={(event) => {
                    const next = event.target.value as FeatureRequestVisibility
                    setVisibility(next)
                    if (next === 'tenant' && !tenantId && tenants[0]) {
                      setTenantId(tenants[0].id)
                    }
                  }}
                  className="mt-1 w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-sm text-fg"
                >
                  <option value="public">Public board</option>
                  {tenants.length > 0 ? <option value="tenant">My tenant only</option> : null}
                </select>
              </label>
              {visibility === 'tenant' && tenants.length > 0 ? (
                <label className="block text-xs font-medium text-fg-2">
                  Tenant
                  <select
                    aria-label="Feature request tenant"
                    value={tenantId}
                    onChange={(event) => setTenantId(event.target.value)}
                    className="mt-1 w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-sm text-fg"
                  >
                    {tenants.map((tenant) => (
                      <option key={tenant.id} value={tenant.id}>
                        {tenant.name}
                      </option>
                    ))}
                  </select>
                </label>
              ) : null}
              <button
                type="submit"
                disabled={submitting}
                className="w-full rounded-[var(--radius-md)] border border-accent bg-accent-soft px-4 py-2 text-sm font-semibold text-accent-strong disabled:opacity-50"
              >
                {submitting ? 'Submitting…' : 'Submit request'}
              </button>
              <p className="text-xs leading-relaxed text-fg-3">
                Plain text only. Do not include email addresses, phone numbers, secrets or document
                content.
              </p>
            </form>
          ) : (
            <div className="mt-3 space-y-3">
              <p className="text-sm text-fg-2">
                Sign in to submit a feature request or vote. Reading the board stays available to
                everyone.
              </p>
              <Link
                href="/login?redirect=%2Ffeature-requests"
                className="inline-flex rounded-[var(--radius-md)] border border-accent bg-accent-soft px-3 py-2 text-sm font-semibold text-accent-strong"
              >
                Sign in to participate
              </Link>
            </div>
          )}
        </aside>
      </section>
    </div>
  )
}
