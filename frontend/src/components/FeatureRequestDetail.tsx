'use client'

import { useEffect, useState } from 'react'
import Link from 'next/link'
import { useSession } from '@/lib/auth-client'
import { apiClient, type PublicFeatureRequest } from '@/lib/api-client'
import {
    FEATURE_REQUEST_STATUS_LABELS,
    isVoteAllowed,
    reconcileVote,
    statusBadgeTone,
} from '@/lib/feature-requests'

export default function FeatureRequestDetail({ requestId }: { requestId: string }) {
    const { data: session } = useSession()
    const signedIn = Boolean(session?.user)
    const [request, setRequest] = useState<PublicFeatureRequest | null>(null)
    const [loading, setLoading] = useState(true)
    const [error, setError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const [voteError, setVoteError] = useState<string | null>(null)
    const [voting, setVoting] = useState(false)

    useEffect(() => {
        let cancelled = false
        setLoading(true)
        setError(null)
        setNotice(null)
        setVoteError(null)
        void apiClient
            .getFeatureRequest(requestId)
            .then((response) => {
                if (!cancelled) setRequest(response)
            })
            .catch((err: unknown) => {
                if (!cancelled) {
                    setRequest(null)
                    setError(err instanceof Error ? err.message : 'Feature request not found')
                }
            })
            .finally(() => {
                if (!cancelled) setLoading(false)
            })
        return () => {
            cancelled = true
        }
    }, [requestId])

    const vote = async () => {
        if (!request) return
        if (!signedIn) {
            window.location.href = `/login?redirect=${encodeURIComponent(`/feature-requests/${requestId}`)}`
            return
        }
        if (!isVoteAllowed(request) || voting) return
        setVoting(true)
        setVoteError(null)
        setNotice(null)
        const previous = request
        if (!request.viewer_has_voted) {
            setRequest({
                ...request,
                viewer_has_voted: true,
                vote_count: request.vote_count + 1,
            })
        }
        try {
            const result = await apiClient.voteFeatureRequest(request.id)
            setRequest((current) =>
                current
                    ? (reconcileVote(
                          [current],
                          request.id,
                          result.vote_count,
                          result.viewer_has_voted,
                      )[0] ?? current)
                    : current,
            )
            setNotice(
                result.already_voted
                    ? 'You already voted for this request.'
                    : 'Vote recorded.',
            )
        } catch (err) {
            setRequest(previous)
            setVoteError(err instanceof Error ? err.message : String(err))
        } finally {
            setVoting(false)
        }
    }

    const voteAllowed = request ? isVoteAllowed(request) : false
    const voted = Boolean(request?.viewer_has_voted)

    return (
        <div className="bg-bg text-fg">
            <section className="mx-auto max-w-3xl px-5 py-16 sm:px-8 lg:py-24">
                <Link
                    href="/feature-requests"
                    className="text-sm text-fg-3 underline decoration-line underline-offset-4 hover:text-fg"
                >
                    Back to feature requests
                </Link>
                {loading ? (
                    <p className="mt-6 text-sm text-fg-3">Loading feature request…</p>
                ) : error || !request ? (
                    <div
                        role="alert"
                        className="mt-6 rounded-[var(--radius-md)] border border-line bg-surface px-4 py-3 text-sm text-fg-2"
                    >
                        {error || 'Feature request not found'}
                    </div>
                ) : (
                    <article className="mt-6 rounded-[var(--radius-lg)] border border-line bg-surface p-6">
                        <div className="flex flex-wrap items-center gap-2">
                            <h1 className="font-display text-3xl font-semibold text-fg">
                                {request.title}
                            </h1>
                            <span
                                className={`inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${statusBadgeTone(request.status)}`}
                            >
                                {FEATURE_REQUEST_STATUS_LABELS[request.status]}
                            </span>
                        </div>
                        <p className="mt-4 whitespace-pre-wrap break-words font-body leading-relaxed text-fg-2">
                            {request.body}
                        </p>
                        {request.requested_id && request.requested_id !== request.id ? (
                            <p className="mt-4 text-sm text-fg-3">
                                This merged request now redirects to the canonical request shown
                                here.
                            </p>
                        ) : null}
                        {request.merged_into_request_id &&
                        request.merged_into_request_id !== request.id ? (
                            <p className="mt-4 text-sm text-fg-3">
                                This request was merged into the canonical request.{' '}
                                <Link
                                    className="underline underline-offset-4 hover:text-fg"
                                    href={`/feature-requests/${request.merged_into_request_id}`}
                                >
                                    View canonical request
                                </Link>
                            </p>
                        ) : null}
                        <div className="mt-5 flex flex-wrap items-center gap-3">
                            <button
                                type="button"
                                aria-pressed={voted}
                                aria-label={`Vote for ${request.title}`}
                                disabled={!voteAllowed || voting}
                                onClick={() => void vote()}
                                className={`inline-flex min-w-[6.5rem] flex-col items-center rounded-[var(--radius-md)] border px-3 py-2 text-sm font-semibold transition focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-50 ${
                                    voted
                                        ? 'border-accent bg-accent-soft text-accent-strong'
                                        : 'border-line bg-bg text-fg hover:bg-surface-2'
                                }`}
                            >
                                <span aria-hidden>{voted ? '▲' : '△'}</span>
                                <span>
                                    {request.vote_count} vote
                                    {request.vote_count === 1 ? '' : 's'}
                                </span>
                            </button>
                            <p className="text-sm text-fg-3" aria-live="polite">
                                {notice
                                    ? notice
                                    : voted
                                      ? 'You voted for this request.'
                                      : !voteAllowed
                                        ? 'Voting is closed for this request.'
                                        : signedIn
                                          ? 'One vote per account.'
                                          : 'Sign in to vote.'}
                            </p>
                        </div>
                        {voteError ? (
                            <p role="alert" className="mt-3 text-sm text-err">
                                {voteError}
                            </p>
                        ) : null}
                    </article>
                )}
            </section>
        </div>
    )
}
