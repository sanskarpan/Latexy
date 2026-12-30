'use client'

import { useCallback, useEffect, useMemo, useState } from 'react'
import {
    apiClient,
    type AdminPostHogExperiment,
    type AdminPostHogExperimentListResponse,
    type AdminPostHogSamplesResponse,
    type AdminPostHogStatus,
    type AdminPostHogSurvey,
    type AdminPostHogSurveyListResponse,
    type AdminPostHogSurveyResponsesSummary,
} from '@/lib/api-client'

const numberFormatter = new Intl.NumberFormat('en-IN')

const STATUS_TONE: Record<string, string> = {
    running: 'border-ok/30 bg-ok/10 text-ok',
    draft: 'border-line bg-surface-2 text-fg-3',
    paused: 'border-warn/30 bg-warn/10 text-warn',
    stopped: 'border-err/30 bg-err/10 text-err',
    complete: 'border-line bg-surface-2 text-fg-2',
    archived: 'border-line bg-surface-2 text-fg-3',
    exposure_frozen: 'border-warn/30 bg-warn/10 text-warn',
    unknown: 'border-line bg-surface-2 text-fg-3',
}

function formatCount(value: number | null | undefined): string {
    return Number.isFinite(value ?? NaN) ? numberFormatter.format(Number(value)) : '—'
}

function formatPct(value: number | null | undefined): string {
    return Number.isFinite(value ?? NaN) ? `${Number(value).toFixed(1)}%` : '—'
}

function asErrorMessage(error: unknown, fallback: string): string {
    return error instanceof Error && error.message ? error.message : fallback
}

function targetingLabel(plans: string[], features: string[]): string {
    const parts: string[] = []
    if (plans.length > 0) parts.push(`plans: ${plans.join(', ')}`)
    if (features.length > 0) parts.push(`features: ${features.join(', ')}`)
    return parts.length > 0 ? parts.join(' · ') : 'All eligible consented surfaces'
}

function SampleBadge({
    itemType,
    itemId,
    samples,
}: {
    itemType: 'survey' | 'experiment'
    itemId: string | null
    samples: AdminPostHogSamplesResponse | null
}) {
    if (!itemId) return null
    const sample = samples?.items.find(
        item => item.item_type === itemType && item.item_id === itemId
    )
    if (!sample) {
        return (
            <p className="mt-1 text-[10px] text-fg-3">
                First-party sample: no recorded exposure/completion yet (minimum sample{' '}
                {samples?.minimum_sample ?? 5}).
            </p>
        )
    }
    return (
        <p className="mt-1 text-[10px] text-fg-3">
            First-party sample: {sample.suppressed ? 'suppressed' : formatCount(sample.sample_size)}{' '}
            exposed · {sample.completions == null ? '—' : formatCount(sample.completions)} completed
            {' · '}
            completion {formatPct(sample.completion_rate_pct)}
            {sample.suppressed ? ' · five-user rule applied' : ''}
            {!sample.minimum_sample_met ? ' · minimum sample not met' : ''}
        </p>
    )
}

export default function AdminPostHogSurveysExperiments() {
    const [status, setStatus] = useState<AdminPostHogStatus | null>(null)
    const [samples, setSamples] = useState<AdminPostHogSamplesResponse | null>(null)
    const [surveyData, setSurveyData] = useState<AdminPostHogSurveyListResponse | null>(null)
    const [experimentData, setExperimentData] =
        useState<AdminPostHogExperimentListResponse | null>(null)
    const [loading, setLoading] = useState(true)
    const [posthogError, setPosthogError] = useState<string | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [notice, setNotice] = useState<string | null>(null)
    const [busy, setBusy] = useState<string | null>(null)
    const [planFilter, setPlanFilter] = useState('')
    const [featureFilter, setFeatureFilter] = useState('')
    const [statusFilter, setStatusFilter] = useState('')
    const [search, setSearch] = useState('')
    const [actionReason, setActionReason] = useState('')
    const [listOffset, setListOffset] = useState(0)
    const [pendingAction, setPendingAction] = useState<{
        itemType: 'survey' | 'experiment'
        itemId: string
        itemName: string
        action: 'pause' | 'stop'
    } | null>(null)
    const [confirmReason, setConfirmReason] = useState('')
    const [selectedSurveyId, setSelectedSurveyId] = useState<string | null>(null)
    const [surveyResponses, setSurveyResponses] =
        useState<AdminPostHogSurveyResponsesSummary | null>(null)

    const planFamilies = useMemo(
        () =>
            surveyData?.catalog.plan_families ??
            experimentData?.catalog.plan_families ??
            ['free', 'basic', 'pro', 'byok', 'team'],
        [surveyData, experimentData]
    )
    const guardrailPolicy = useMemo(
        () =>
            surveyData?.catalog.guardrail_policy ??
            experimentData?.catalog.guardrail_policy ??
            status?.guardrail_policy ??
            [],
        [surveyData, experimentData, status]
    )
    const minimumSample =
        surveyData?.catalog.minimum_sample ??
        experimentData?.catalog.minimum_sample ??
        status?.minimum_sample ??
        5

    const loadSamples = useCallback(async () => {
        try {
            setSamples(await apiClient.getAdminPostHogSamples({ days: 30 }))
        } catch (err) {
            setError(asErrorMessage(err, 'Failed to load first-party survey/experiment samples'))
        }
    }, [])

    const loadPostHog = useCallback(async () => {
        setPosthogError(null)
        const filters = {
            limit: 50,
            offset: listOffset,
            plan: planFilter || undefined,
            feature: featureFilter.trim() || undefined,
            search: search.trim() || undefined,
        }
        // PostHog's survey status filter only accepts draft/running/complete;
        // experiments additionally accept paused/stopped/exposure_frozen/archived.
        const surveyStatus =
            statusFilter === 'draft' ||
            statusFilter === 'running' ||
            statusFilter === 'complete'
                ? statusFilter
                : undefined
        const experimentStatus =
            statusFilter in {
                draft: true,
                running: true,
                paused: true,
                stopped: true,
                complete: true,
                exposure_frozen: true,
                archived: true,
            }
                ? statusFilter
                : undefined
        try {
            const [surveys, experiments] = await Promise.all([
                apiClient.getAdminPostHogSurveys({
                    ...filters,
                    status: surveyStatus,
                }),
                apiClient.getAdminPostHogExperiments({
                    ...filters,
                    status: experimentStatus,
                }),
            ])
            setSurveyData(surveys)
            setExperimentData(experiments)
        } catch (err) {
            setSurveyData(null)
            setExperimentData(null)
            setPosthogError(
                asErrorMessage(
                    err,
                    'PostHog surveys and experiments are unavailable (configured state missing).'
                )
            )
        }
    }, [featureFilter, listOffset, planFilter, search, statusFilter])

    const load = useCallback(async () => {
        setLoading(true)
        setError(null)
        try {
            const nextStatus = await apiClient.getAdminPostHogStatus()
            setStatus(nextStatus)
            await loadSamples()
            if (nextStatus.configured) {
                await loadPostHog()
            } else {
                setSurveyData(null)
                setExperimentData(null)
                setPosthogError(
                    `PostHog admin controls are not configured (503 not_configured). Missing: ${
                        nextStatus.missing.join(', ') || 'POSTHOG_PERSONAL_API_KEY'
                    }`
                )
            }
        } catch (err) {
            setError(asErrorMessage(err, 'Failed to load PostHog surveys and experiments'))
        } finally {
            setLoading(false)
        }
    }, [loadPostHog, loadSamples])

    useEffect(() => {
        void load()
    }, [load])

    const requestMutation = (
        itemType: 'survey' | 'experiment',
        itemId: string | null,
        itemName: string,
        action: 'pause' | 'stop'
    ) => {
        if (!itemId) return
        setError(null)
        setNotice(null)
        setConfirmReason(actionReason)
        setPendingAction({ itemType, itemId, itemName, action })
    }

    const confirmMutation = async () => {
        if (!pendingAction) return
        const { itemType, itemId, action } = pendingAction
        const reason = confirmReason.trim()
        if (reason.length < 3) {
            setError('Enter a reason of at least 3 characters before confirming.')
            return
        }
        setBusy(`${itemType}:${action}:${itemId}`)
        setError(null)
        setNotice(null)
        try {
            if (itemType === 'survey') {
                if (action === 'pause') {
                    await apiClient.pauseAdminPostHogSurvey(itemId, reason, true)
                } else {
                    await apiClient.stopAdminPostHogSurvey(itemId, reason, true)
                }
            } else if (action === 'pause') {
                await apiClient.pauseAdminPostHogExperiment(itemId, reason, true)
            } else {
                await apiClient.stopAdminPostHogExperiment(itemId, reason, true)
            }
            setNotice(
                `${action === 'pause' ? 'Paused' : 'Stopped'} ${itemType} ${itemId}. The change was audited.`
            )
            setPendingAction(null)
            await Promise.all([loadPostHog(), loadSamples()])
        } catch (err) {
            setError(
                asErrorMessage(err, `Could not ${action} the PostHog ${itemType}`)
            )
        } finally {
            setBusy(null)
        }
    }

    const loadResponses = async (survey: AdminPostHogSurvey) => {
        if (!survey.id) return
        setSelectedSurveyId(survey.id)
        setSurveyResponses(null)
        setError(null)
        try {
            setSurveyResponses(
                await apiClient.getAdminPostHogSurveyResponses(survey.id, { limit: 50 })
            )
        } catch (err) {
            setError(
                asErrorMessage(err, 'Could not load aggregate survey responses')
            )
        }
    }

    const configured = Boolean(status?.configured)
    const surveys = surveyData?.surveys ?? []
    const experiments = experimentData?.experiments ?? []
    const experimentSamples = samples?.items.filter(item => item.item_type === 'experiment') ?? []

    return (
        <div className="space-y-5">
            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                <div className="flex flex-wrap items-start justify-between gap-3">
                    <div>
                        <h3 className="text-sm font-semibold text-fg">
                            PostHog surveys and experiments
                        </h3>
                        <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
                            Admin-only allowlisted proxy for configured PostHog surveys and
                            experiments. Survey responses are aggregate-only: free-text answers,
                            distinct ids, session ids, person data, URLs and replay secrets are
                            withheld. Targeting is limited to plan families and registered feature
                            keys. Every count of 1–4 is suppressed by the five-user rule.
                        </p>
                    </div>
                    <span
                        className={
                            configured
                                ? 'rounded-full border border-ok/30 bg-ok/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-ok'
                                : 'rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn'
                        }
                    >
                        {configured ? 'Configured' : 'Not configured'}
                    </span>
                </div>

                {status && !status.configured && (
                    <div
                        role="status"
                        className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
                    >
                        <p className="font-semibold">
                            PostHog admin controls are not configured (503 not_configured).
                        </p>
                        <p className="mt-1 leading-relaxed">
                            Set the server-only <code>POSTHOG_PERSONAL_API_KEY</code>, a valid{' '}
                            <code>POSTHOG_PROJECT_ID</code> and an HTTPS{' '}
                            <code>POSTHOG_API_HOST</code> (or a standard PostHog{' '}
                            <code>POSTHOG_HOST</code>) on the backend. No PostHog request is made
                            and no personal API key is ever sent to the browser.
                        </p>
                        <p className="mt-1 text-[11px]">
                            Missing: {status.missing.join(', ') || 'POSTHOG_PERSONAL_API_KEY'}.
                            First-party exposure/completion samples below still load from the
                            Latexy database.
                        </p>
                    </div>
                )}

                {configured && status?.links && (
                    <div className="mt-4 flex flex-wrap gap-2">
                        <a
                            href={status.links.surveys}
                            target="_blank"
                            rel="noreferrer"
                            className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
                        >
                            Open PostHog surveys
                        </a>
                        <a
                            href={status.links.experiments}
                            target="_blank"
                            rel="noreferrer"
                            className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
                        >
                            Open PostHog experiments
                        </a>
                        <a
                            href={status.links.project}
                            target="_blank"
                            rel="noreferrer"
                            className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
                        >
                            Open PostHog project
                        </a>
                    </div>
                )}

                {posthogError && (
                    <p
                        role="alert"
                        className="mt-4 rounded border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn"
                    >
                        {posthogError}
                    </p>
                )}

                <div className="mt-4 grid gap-3 md:grid-cols-4">
                    <label className="text-[11px] text-fg-2">
                        Targeting plan
                        <select
                            value={planFilter}
                            onChange={event => setPlanFilter(event.target.value)}
                            className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
                        >
                            <option value="">Any plan</option>
                            {planFamilies.map(plan => (
                                <option key={plan} value={plan}>
                                    {plan}
                                </option>
                            ))}
                        </select>
                    </label>
                    <label className="text-[11px] text-fg-2">
                        Targeting feature
                        <input
                            value={featureFilter}
                            onChange={event => setFeatureFilter(event.target.value)}
                            placeholder="e.g. compile"
                            maxLength={64}
                            className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
                        />
                    </label>
                    <label className="text-[11px] text-fg-2">
                        Status
                        <select
                            value={statusFilter}
                            onChange={event => setStatusFilter(event.target.value)}
                            className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
                        >
                            <option value="">Any status</option>
                            <option value="draft">Draft</option>
                            <option value="running">Running</option>
                            <option value="paused">Paused</option>
                            <option value="stopped">Stopped</option>
                            <option value="complete">Complete</option>
                        </select>
                    </label>
                    <label className="text-[11px] text-fg-2">
                        Search
                        <input
                            value={search}
                            onChange={event => setSearch(event.target.value)}
                            placeholder="Name contains…"
                            maxLength={100}
                            className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
                        />
                    </label>
                </div>

                <div className="mt-3 flex flex-wrap items-end gap-3">
                    <label className="min-w-[260px] flex-1 text-[11px] text-fg-2">
                        Lifecycle reason (required to pause or stop)
                        <input
                            value={actionReason}
                            onChange={event => setActionReason(event.target.value)}
                            maxLength={1000}
                            placeholder="Ticket, incident or planning reference"
                            className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
                        />
                    </label>
                    <button
                        type="button"
                        onClick={() => void load()}
                        disabled={loading}
                        className="rounded bg-accent px-3 py-2 text-xs font-medium text-bg disabled:opacity-50"
                    >
                        {loading ? 'Refreshing…' : 'Refresh'}
                    </button>
                </div>

                {error && (
                    <p
                        role="alert"
                        className="mt-3 rounded border border-err/30 bg-err/10 px-3 py-2 text-xs text-err"
                    >
                        {error}
                    </p>
                )}
                {notice && (
                    <p
                        role="status"
                        className="mt-3 rounded border border-ok/30 bg-ok/10 px-3 py-2 text-xs text-ok"
                    >
                        {notice}
                    </p>
                )}
            </section>

            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <h3 className="text-sm font-semibold text-fg">Configured PostHog surveys</h3>
                    <span className="text-[10px] text-fg-3">
                        {surveyData
                            ? `${surveyData.count} shown${
                                  surveyData.filtered_out
                                      ? ` · ${surveyData.filtered_out} filtered by targeting`
                                      : ''
                              }`
                            : configured
                              ? 'Loading…'
                              : 'Unavailable until configured'}
                    </span>
                </div>
                {configured && !loading && surveyData && surveys.length === 0 && (
                    <p className="mt-3 text-xs text-fg-3">
                        No configured PostHog surveys match the current filters.
                    </p>
                )}
                <div className="mt-3 space-y-3">
                    {surveys.map(survey => {
                        const key = survey.id ?? survey.name
                        return (
                            <article
                                key={key}
                                className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-4"
                            >
                                <div className="flex flex-wrap items-start justify-between gap-3">
                                    <div className="min-w-0">
                                        <div className="flex flex-wrap items-center gap-2">
                                            <h4 className="text-sm font-semibold text-fg">
                                                {survey.name}
                                            </h4>
                                            <span
                                                className={`rounded-full border px-2 py-0.5 text-[10px] font-medium ${
                                                    STATUS_TONE[survey.status] ?? STATUS_TONE.unknown
                                                }`}
                                            >
                                                {survey.status}
                                            </span>
                                            <span className="rounded-full border border-line px-2 py-0.5 text-[10px] text-fg-3">
                                                {survey.type}
                                            </span>
                                        </div>
                                        <p className="mt-0.5 font-mono text-[11px] text-fg-3">
                                            {survey.id ?? 'unknown id'}
                                        </p>
                                        {survey.description && (
                                            <p className="mt-1 text-xs text-fg-2">
                                                {survey.description}
                                            </p>
                                        )}
                                        <p className="mt-1 text-[10px] text-fg-3">
                                            Targeting by plan/feature:{' '}
                                            {targetingLabel(
                                                survey.targeting.plans,
                                                survey.targeting.features
                                            )}
                                            {survey.linked_flag_key
                                                ? ` · flag ${survey.linked_flag_key}`
                                                : ''}
                                            {` · ${survey.question_count} question(s)`}
                                        </p>
                                        <SampleBadge
                                            itemType="survey"
                                            itemId={survey.id}
                                            samples={samples}
                                        />
                                    </div>
                                    <div className="flex flex-wrap gap-2">
                                        <button
                                            type="button"
                                            onClick={() => void loadResponses(survey)}
                                            className="rounded border border-line px-2.5 py-1.5 text-xs text-fg-2 hover:bg-surface-2"
                                        >
                                            Aggregate responses
                                        </button>
                                        <button
                                            type="button"
                                            onClick={() =>
                                                requestMutation('survey', survey.id, survey.name, 'pause')
                                            }
                                            disabled={busy !== null || !survey.id}
                                            className="rounded border border-warn/40 px-2.5 py-1.5 text-xs text-warn disabled:opacity-50"
                                        >
                                            Pause survey
                                        </button>
                                        <button
                                            type="button"
                                            onClick={() =>
                                                requestMutation('survey', survey.id, survey.name, 'stop')
                                            }
                                            disabled={busy !== null || !survey.id}
                                            className="rounded border border-err/40 px-2.5 py-1.5 text-xs text-err disabled:opacity-50"
                                        >
                                            Stop survey
                                        </button>
                                    </div>
                                </div>
                            </article>
                        )
                    })}
                </div>
                {configured && surveyData && (
                    <div className="mt-3 flex items-center justify-end gap-2">
                        <button
                            type="button"
                            onClick={() => setListOffset(Math.max(0, listOffset - 50))}
                            disabled={busy !== null || listOffset === 0}
                            className="rounded border border-line px-2.5 py-1.5 text-xs text-fg-2 disabled:opacity-50"
                        >
                            Previous page
                        </button>
                        <button
                            type="button"
                            onClick={() => {
                                if (surveyData.next_offset != null) {
                                    setListOffset(surveyData.next_offset)
                                }
                            }}
                            disabled={busy !== null || !surveyData.has_more}
                            className="rounded border border-line px-2.5 py-1.5 text-xs text-fg-2 disabled:opacity-50"
                        >
                            Next page
                        </button>
                    </div>
                )}
            </section>

            {selectedSurveyId && surveyResponses && (
                <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                    <div className="flex flex-wrap items-baseline justify-between gap-2">
                        <h3 className="text-sm font-semibold text-fg">
                            Aggregate responses · {selectedSurveyId}
                        </h3>
                        <span className="text-[10px] text-fg-3">
                            mode: {surveyResponses.mode} · free-text withheld ·{' '}
                            {surveyResponses.page_suppressed
                                ? 'page suppressed (<5 respondents)'
                                : `${formatCount(surveyResponses.returned)} sampled response(s)`}
                            {surveyResponses.has_more ? ' · more available' : ''}
                        </span>
                    </div>
                    <p className="mt-1 text-[10px] text-fg-3">
                        Row-level fields withheld:{' '}
                        {surveyResponses.row_level_fields_withheld.join(', ')}. Pages and
                        questions below five respondents are suppressed; small score buckets are
                        dropped entirely.
                    </p>
                    <div className="mt-3 space-y-2">
                        {surveyResponses.questions.length === 0 && (
                            <p className="text-xs text-fg-3">
                                No numeric/allowlisted answers in this page, or all counts were
                                suppressed.
                            </p>
                        )}
                        {surveyResponses.questions.map(question => (
                            <div
                                key={question.question_id}
                                className="rounded border border-line bg-surface-2/30 px-3 py-2 text-xs text-fg-2"
                            >
                                <p className="font-medium text-fg">
                                    {question.question_id}{' '}
                                    <span className="text-[10px] text-fg-3">
                                        ({question.question_type})
                                    </span>
                                </p>
                                <p className="mt-1 text-[10px] text-fg-3">
                                    Answered:{' '}
                                    {question.answered_suppressed
                                        ? 'suppressed (<5)'
                                        : formatCount(question.answered)}{' '}
                                    · numeric answers:{' '}
                                    {question.numeric_answers_suppressed
                                        ? 'suppressed (<5)'
                                        : formatCount(question.numeric_answers)}{' '}
                                    · boolean answers:{' '}
                                    {question.boolean_answers_suppressed
                                        ? 'suppressed (<5)'
                                        : formatCount(question.boolean_answers)}{' '}
                                    · text answers withheld:{' '}
                                    {question.text_answers_withheld_suppressed
                                        ? 'suppressed (<5)'
                                        : formatCount(question.text_answers_withheld)}
                                </p>
                                {Object.keys(question.score_counts).length > 0 && (
                                    <p className="mt-1 font-mono text-[10px] text-fg-3">
                                        {Object.entries(question.score_counts)
                                            .map(([score, count]) => `${score}: ${count}`)
                                            .join(' · ')}
                                    </p>
                                )}
                                {question.score_counts_suppressed && (
                                    <p className="mt-1 text-[10px] text-fg-3">
                                        Score buckets suppressed because a bucket had fewer than
                                        five respondents.
                                    </p>
                                )}
                            </div>
                        ))}
                    </div>
                </section>
            )}

            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <h3 className="text-sm font-semibold text-fg">Configured PostHog experiments</h3>
                    <span className="text-[10px] text-fg-3">
                        {experimentData
                            ? `${experimentData.count} shown${
                                  experimentData.filtered_out
                                      ? ` · ${experimentData.filtered_out} filtered by targeting`
                                      : ''
                              }`
                            : configured
                              ? 'Loading…'
                              : 'Unavailable until configured'}
                    </span>
                </div>
                {configured && !loading && experimentData && experiments.length === 0 && (
                    <p className="mt-3 text-xs text-fg-3">
                        No configured PostHog experiments match the current filters.
                    </p>
                )}
                <div className="mt-3 space-y-3">
                    {experiments.map(experiment => {
                        const key = experiment.id ?? experiment.name
                        return (
                            <article
                                key={key}
                                className="rounded-[var(--radius-md)] border border-line bg-surface-2/30 p-4"
                            >
                                <div className="flex flex-wrap items-start justify-between gap-3">
                                    <div className="min-w-0">
                                        <div className="flex flex-wrap items-center gap-2">
                                            <h4 className="text-sm font-semibold text-fg">
                                                {experiment.name}
                                            </h4>
                                            <span
                                                className={`rounded-full border px-2 py-0.5 text-[10px] font-medium ${
                                                    STATUS_TONE[experiment.status] ??
                                                    STATUS_TONE.unknown
                                                }`}
                                            >
                                                {experiment.status}
                                            </span>
                                            {experiment.conclusion && (
                                                <span className="rounded-full border border-line px-2 py-0.5 text-[10px] text-fg-3">
                                                    conclusion: {experiment.conclusion}
                                                </span>
                                            )}
                                        </div>
                                        <p className="mt-0.5 font-mono text-[11px] text-fg-3">
                                            {experiment.id ?? 'unknown id'}
                                            {experiment.feature_flag_key
                                                ? ` · flag ${experiment.feature_flag_key}`
                                                : ''}
                                        </p>
                                        {experiment.description && (
                                            <p className="mt-1 text-xs text-fg-2">
                                                {experiment.description}
                                            </p>
                                        )}
                                        <p className="mt-1 text-[10px] text-fg-3">
                                            Targeting by plan/feature:{' '}
                                            {targetingLabel(
                                                experiment.targeting.plans,
                                                experiment.targeting.features
                                            )}
                                            {experiment.variants.length > 0
                                                ? ` · variants: ${experiment.variants
                                                      .map(
                                                          variant =>
                                                              `${variant.key}${
                                                                  variant.rollout_percentage != null
                                                                      ? ` (${variant.rollout_percentage}%)`
                                                                      : ''
                                                              }`
                                                      )
                                                      .join(', ')}`
                                                : ''}
                                        </p>
                                        <p className="mt-1 text-[10px] text-fg-3">
                                            Guardrails:{' '}
                                            {experiment.guardrails.length > 0
                                                ? experiment.guardrails.join(', ')
                                                : guardrailPolicy
                                                      .map(item => item.label)
                                                      .join(', ') || 'compile error rate, checkout abandonment'}
                                            {' · '}minimum sample {minimumSample} per group
                                        </p>
                                        <SampleBadge
                                            itemType="experiment"
                                            itemId={experiment.id}
                                            samples={samples}
                                        />
                                    </div>
                                    <div className="flex flex-wrap gap-2">
                                        <button
                                            type="button"
                                            onClick={() =>
                                                requestMutation(
                                                    'experiment',
                                                    experiment.id,
                                                    experiment.name,
                                                    'pause'
                                                )
                                            }
                                            disabled={busy !== null || !experiment.id}
                                            className="rounded border border-warn/40 px-2.5 py-1.5 text-xs text-warn disabled:opacity-50"
                                        >
                                            Pause experiment
                                        </button>
                                        <button
                                            type="button"
                                            onClick={() =>
                                                requestMutation(
                                                    'experiment',
                                                    experiment.id,
                                                    experiment.name,
                                                    'stop'
                                                )
                                            }
                                            disabled={busy !== null || !experiment.id}
                                            className="rounded border border-err/40 px-2.5 py-1.5 text-xs text-err disabled:opacity-50"
                                        >
                                            Stop experiment
                                        </button>
                                    </div>
                                </div>
                            </article>
                        )
                    })}
                </div>
                {configured && experimentData && (
                    <div className="mt-3 flex items-center justify-end gap-2">
                        <button
                            type="button"
                            onClick={() => setListOffset(Math.max(0, listOffset - 50))}
                            disabled={busy !== null || listOffset === 0}
                            className="rounded border border-line px-2.5 py-1.5 text-xs text-fg-2 disabled:opacity-50"
                        >
                            Previous page
                        </button>
                        <button
                            type="button"
                            onClick={() => {
                                if (experimentData.next_offset != null) {
                                    setListOffset(experimentData.next_offset)
                                }
                            }}
                            disabled={busy !== null || !experimentData.has_more}
                            className="rounded border border-line px-2.5 py-1.5 text-xs text-fg-2 disabled:opacity-50"
                        >
                            Next page
                        </button>
                    </div>
                )}
            </section>

            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                    <h3 className="text-sm font-semibold text-fg">
                        First-party exposure and completion samples
                    </h3>
                    <span className="text-[10px] text-fg-3">
                        last 30 days · minimum sample {samples?.minimum_sample ?? minimumSample} ·
                        1–4 suppressed
                    </span>
                </div>
                <p className="mt-1 text-xs leading-relaxed text-fg-3">
                    Consent-gated first-party ledger (no PostHog dependency). This table remains
                    available when PostHog is unavailable, so exposure/completion coverage is never
                    zero-filled from missing credentials.
                </p>
                {samples && samples.items.length > 0 ? (
                    <div className="mt-3 overflow-x-auto">
                        <table className="w-full min-w-[700px] border-collapse text-xs">
                            <thead>
                                <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                                    <th scope="col" className="py-2 pr-3 text-left font-semibold">
                                        Item
                                    </th>
                                    <th scope="col" className="px-3 py-2 text-left font-semibold">
                                        Sample size
                                    </th>
                                    <th scope="col" className="px-3 py-2 text-left font-semibold">
                                        Exposures
                                    </th>
                                    <th scope="col" className="px-3 py-2 text-left font-semibold">
                                        Completions
                                    </th>
                                    <th scope="col" className="px-3 py-2 text-left font-semibold">
                                        Completion rate
                                    </th>
                                    <th scope="col" className="px-3 py-2 text-left font-semibold">
                                        Guardrail
                                    </th>
                                </tr>
                            </thead>
                            <tbody>
                                {samples.items.map(item => {
                                    const policy =
                                        guardrailPolicy[0]?.label ??
                                        'compile error rate / checkout abandonment'
                                    return (
                                        <tr
                                            key={`${item.item_type}:${item.item_id}`}
                                            className="border-t border-line align-top"
                                        >
                                            <th scope="row" className="py-2 pr-3 text-left font-normal">
                                                <span className="font-medium text-fg">
                                                    {item.item_id}
                                                </span>
                                                <span className="block font-mono text-[10px] text-fg-3">
                                                    {item.item_type}
                                                </span>
                                            </th>
                                            <td className="px-3 py-2 text-fg-2">
                                                {item.suppressed
                                                    ? 'Suppressed (<5)'
                                                    : formatCount(item.sample_size)}
                                            </td>
                                            <td className="px-3 py-2 text-fg-2">
                                                {formatCount(item.exposures)}
                                            </td>
                                            <td className="px-3 py-2 text-fg-2">
                                                {formatCount(item.completions)}
                                            </td>
                                            <td className="px-3 py-2 text-fg-2">
                                                {formatPct(item.completion_rate_pct)}
                                                {!item.minimum_sample_met && (
                                                    <span className="block text-[10px] text-fg-3">
                                                        Minimum sample not met
                                                    </span>
                                                )}
                                            </td>
                                            <td className="px-3 py-2 text-fg-2">
                                                {policy}
                                                {item.score_avg != null && (
                                                    <span className="block text-[10px] text-fg-3">
                                                        Average score {item.score_avg.toFixed(1)}
                                                    </span>
                                                )}
                                            </td>
                                        </tr>
                                    )
                                })}
                            </tbody>
                        </table>
                    </div>
                ) : (
                    <p className="mt-3 text-xs text-fg-3">
                        No consent-covered survey/experiment exposure or completion has been
                        recorded in the last 30 days.
                    </p>
                )}
                {samples?.window_capped && (
                    <p className="mt-2 text-[10px] text-amber-600" role="status">
                        Latest-window cap applied: only the most recent {samples.max_event_rows}{' '}
                        events were counted.
                    </p>
                )}
                {experimentSamples.length > 0 && (
                    <p className="mt-2 text-[10px] text-fg-3">
                        Plan and feature breakdowns use complementary suppression so totals cannot
                        reveal a hidden 1–4 group; no per-user row is returned.
                    </p>
                )}
            </section>

            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                <h3 className="text-sm font-semibold text-fg">Guardrails and privacy policy</h3>
                <ul className="mt-2 space-y-1.5 text-[11px] leading-relaxed text-fg-2">
                    <li>
                        Consent-gated: exposure/completion capture requires an explicit analytics
                        grant and stops on denial or withdrawal.
                    </li>
                    <li>
                        No document surfaces: <code>/workspace*</code>, <code>/try</code>,{' '}
                        <code>/r/*</code>, <code>/u/*</code>, <code>/share/*</code> and{' '}
                        <code>/portfolio/*</code> never record survey/experiment events.
                    </li>
                    <li>
                        No free-text PII: survey responses are aggregated server-side; text answers,
                        distinct ids, person data, URLs and replay secrets are withheld. Sample
                        counts of 1–4 and results below the minimum sample are suppressed.
                    </li>
                    <li>
                        Tenant isolation: capture is scoped to the authenticated account and admin
                        output is aggregate-only, with no cross-tenant or per-user rows.
                    </li>
                    <li>
                        No token exposure: the PostHog personal API key stays server-side and is
                        never returned or logged. Missing configuration fails closed with 503
                        not_configured.
                    </li>
                </ul>
                {guardrailPolicy.length > 0 && (
                    <div className="mt-3 grid gap-2 sm:grid-cols-2">
                        {guardrailPolicy.map(item => (
                            <div
                                key={item.key}
                                className="rounded border border-line bg-surface-2/30 px-3 py-2"
                            >
                                <p className="text-xs font-medium text-fg">{item.label}</p>
                                <p className="mt-0.5 text-[10px] text-fg-3">{item.definition}</p>
                            </div>
                        ))}
                    </div>
                )}
            </section>

            {pendingAction && (
                <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
                    <div
                        role="dialog"
                        aria-modal="true"
                        aria-labelledby="posthog-confirm-title"
                        className="w-full max-w-md rounded-[var(--radius-lg)] border border-line bg-surface p-5 shadow-xl"
                    >
                        <h3 id="posthog-confirm-title" className="text-sm font-semibold text-fg">
                            {pendingAction.action === 'pause' ? 'Pause' : 'Stop'}{' '}
                            {pendingAction.itemType} “{pendingAction.itemName}”?
                        </h3>
                        <p className="mt-2 text-xs leading-relaxed text-fg-2">
                            Confirm {pendingAction.action} for {pendingAction.itemType}{' '}
                            <span className="font-medium text-fg">{pendingAction.itemName}</span>{' '}
                            <span className="font-mono text-[10px] text-fg-3">
                                ({pendingAction.itemId})
                            </span>
                            . This changes the live PostHog configuration and writes an audit row.
                        </p>
                        <label className="mt-3 block text-[11px] text-fg-2">
                            Reason (required)
                            <textarea
                                value={confirmReason}
                                onChange={event => setConfirmReason(event.target.value)}
                                maxLength={1000}
                                rows={3}
                                placeholder="Ticket, incident or planning reference"
                                className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
                            />
                        </label>
                        <div className="mt-4 flex flex-wrap justify-end gap-2">
                            <button
                                type="button"
                                onClick={() => setPendingAction(null)}
                                disabled={busy !== null}
                                className="rounded border border-line px-3 py-1.5 text-xs text-fg-2 disabled:opacity-50"
                            >
                                Cancel
                            </button>
                            <button
                                type="button"
                                onClick={() => void confirmMutation()}
                                disabled={busy !== null || confirmReason.trim().length < 3}
                                className={`rounded px-3 py-1.5 text-xs font-medium text-bg disabled:opacity-50 ${
                                    pendingAction.action === 'pause' ? 'bg-warn' : 'bg-err'
                                }`}
                            >
                                Confirm {pendingAction.action} {pendingAction.itemType}
                            </button>
                        </div>
                    </div>
                </div>
            )}
        </div>
    )
}
