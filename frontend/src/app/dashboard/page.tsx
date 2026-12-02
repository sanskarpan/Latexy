'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Link from 'next/link'
import {
  apiClient,
  type CoverLetterStatsResponse,
  type JobResultResponse,
  type JobStateResponse,
  type ResumeStats,
  type UserAnalyticsResponse,
  type UserAnalyticsTimeseriesResponse,
} from '@/lib/api-client'
import { useRequireAuth } from '@/hooks/useRequireAuth'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import LoadingSpinner from '@/components/LoadingSpinner'
import { ActivityAreaChart, FeatureUsageBars, StatusDonutChart } from '@/components/analytics/MetricCharts'
import { JobQueue } from '@/components/JobQueue'
import SessionLoadError from '@/components/SessionLoadError'

const ranges = [
  { label: '7D', days: 7 },
  { label: '30D', days: 30 },
  { label: '90D', days: 90 },
]

// Keep the KPI headings visible while the query is pending; a blank rounded
// box reads as missing data rather than a loading state.
const KPI_LABELS = [
  'Success Rate',
  'Avg Compile Latency',
  'Resume Count',
  'Cover Letters',
  'Usage Velocity',
]

export default function DashboardPage() {
  const { session, isPending: sessionLoading, error: sessionError } = useRequireAuth()
  const { can } = useEntitlements()
  const analyticsEnabled = can('h06')
  const analyticsEnabledRef = useRef(analyticsEnabled)
  analyticsEnabledRef.current = analyticsEnabled
  const analyticsGenerationRef = useRef(0)
  const [jobsLoading, setJobsLoading] = useState(true)
  const [jobsError, setJobsError] = useState<string | null>(null)
  const [jobsReloadNonce, setJobsReloadNonce] = useState(0)
  const [selectedRange, setSelectedRange] = useState(30)
  const [analytics, setAnalytics] = useState<UserAnalyticsResponse | null>(null)
  const [timeseries, setTimeseries] = useState<UserAnalyticsTimeseriesResponse | null>(null)
  const [stats, setStats] = useState<ResumeStats | null>(null)
  const [clStats, setClStats] = useState<CoverLetterStatsResponse | null>(null)
  const [recentJobs, setRecentJobs] = useState<JobStateResponse[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [selectedJob, setSelectedJob] = useState<JobStateResponse | null>(null)
  const [selectedJobResult, setSelectedJobResult] = useState<JobResultResponse | null>(null)
  const [selectedJobResultLoading, setSelectedJobResultLoading] = useState(false)
  const [selectedJobResultError, setSelectedJobResultError] = useState<string | null>(null)

  const fetchDashboardData = useCallback(async () => {
    if (!session || !analyticsEnabledRef.current) return
    const generation = ++analyticsGenerationRef.current
    setLoading(true)
    setError(null)
    try {
      const [analyticsData, timeseriesData, statsData, clStatsData] = await Promise.all([
        apiClient.getMyAnalytics(selectedRange),
        apiClient.getMyAnalyticsTimeseries(selectedRange),
        apiClient.getResumeStats(),
        apiClient.getCoverLetterStats().catch(() => ({ total: 0 })),
      ])

      if (!analyticsEnabledRef.current || analyticsGenerationRef.current !== generation) return
      setAnalytics(analyticsData)
      setTimeseries(timeseriesData)
      setStats(statsData)
      setClStats(clStatsData)
    } catch (err) {
      if (!analyticsEnabledRef.current || analyticsGenerationRef.current !== generation) return
      if (process.env.NODE_ENV === 'development') {
        console.error('Failed to fetch dashboard data', err)
      }
      setError(err instanceof Error ? err.message : 'Failed to load dashboard data')
    } finally {
      if (analyticsGenerationRef.current === generation) setLoading(false)
    }
  }, [session, selectedRange])

  useEffect(() => {
    if (analyticsEnabled) void fetchDashboardData()
    else {
      setAnalytics(null)
      setTimeseries(null)
      setStats(null)
      setClStats(null)
      setError(null)
      setLoading(false)
    }
    return () => { analyticsGenerationRef.current += 1 }
  }, [analyticsEnabled, fetchDashboardData])

  // Job recovery is independent of optional analytics and its failures.
  useEffect(() => {
    if (!session) return
    let active = true
    setJobsLoading(true)
    setJobsError(null)
    apiClient.listJobs().then((data) => {
      if (active) setRecentJobs([...(data.jobs || [])].sort((a, b) => b.last_updated - a.last_updated).slice(0, 10))
    }).catch((err) => {
      if (active) setJobsError(err instanceof Error ? err.message : 'Failed to load recent runs')
    }).finally(() => {
      if (active) setJobsLoading(false)
    })
    return () => { active = false }
  }, [session, jobsReloadNonce])

  useEffect(() => {
    if (!selectedJob) return
    const jobId = selectedJob.job_id
    if (!jobId) return

    let cancelled = false
    setSelectedJobResult(null)
    setSelectedJobResultError(null)
    setSelectedJobResultLoading(true)

    apiClient
      .getJobResult(jobId)
      .then((result) => {
        if (!cancelled) setSelectedJobResult(result)
      })
      .catch((err) => {
        if (!cancelled) setSelectedJobResultError(err instanceof Error ? err.message : 'Failed to load run details')
      })
      .finally(() => {
        if (!cancelled) setSelectedJobResultLoading(false)
      })

    return () => {
      cancelled = true
    }
  }, [selectedJob])

  useEffect(() => {
    if (!selectedJob) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setSelectedJob(null)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [selectedJob])

  const dailySeries = useMemo(() => {
    if (timeseries?.activity_series?.length) {
      return timeseries.activity_series.map((point) => ({ date: point.date, value: point.events }))
    }
    if (!analytics) return []
    return Object.entries(analytics.daily_activity)
      .sort(([left], [right]) => new Date(left).getTime() - new Date(right).getTime())
      .map(([date, value]) => ({ date, value }))
  }, [timeseries, analytics])

  const featureSeries = useMemo(() => {
    if (timeseries?.feature_series?.length) {
      return timeseries.feature_series.map((item) => ({ name: item.feature, value: item.count }))
    }
    if (!analytics) return []
    return Object.entries(analytics.feature_usage).map(([name, value]) => ({ name, value }))
  }, [timeseries, analytics])

  const statusSeries = useMemo(() => {
    if (timeseries?.status_distribution) {
      return Object.entries(timeseries.status_distribution).map(([name, value]) => ({ name, value }))
    }
    const counts: Record<string, number> = { completed: 0, processing: 0, queued: 0, failed: 0, cancelled: 0 }
    recentJobs.forEach((job) => {
      counts[job.status] = (counts[job.status] || 0) + 1
    })
    return Object.entries(counts).map(([name, value]) => ({ name, value }))
  }, [timeseries, recentJobs])

  // When the server hasn't supplied a range-scoped status distribution, the
  // donut falls back to whatever's in recentJobs, which is capped at 10 runs
  // (see fetchDashboardData). Label that scope honestly instead of implying
  // it reflects the full selected range.
  const isStatusSeriesFallback = !timeseries?.status_distribution

  const kpis = useMemo(() => {
    if (!analytics || !stats) return []

    const activeDays = Object.keys(analytics.daily_activity).length
    const avgDailyActions = activeDays > 0 ? (Object.values(analytics.daily_activity).reduce((sum, value) => sum + value, 0) / activeDays).toFixed(1) : '0.0'

    const avgLatency = analytics.avg_compilation_time
    const latencyValue =
      avgLatency === undefined || avgLatency === null || Number.isNaN(avgLatency)
        ? '—'
        : avgLatency < 10
          ? `${avgLatency.toFixed(1)}s`
          : `${Math.round(avgLatency)}s`
    const hasCompilationCounts =
      Number.isFinite(analytics.total_compilations)
      && Number.isFinite(analytics.successful_compilations)
    const successNote = hasCompilationCounts
      ? `${analytics.successful_compilations.toLocaleString()} of ${analytics.total_compilations.toLocaleString()} compiles succeeded`
      : 'Compiled vs submitted jobs'

    return [
      {
        label: 'Success Rate',
        value: Number.isFinite(analytics.success_rate) ? `${Math.round(analytics.success_rate)}%` : '—',
        note: successNote,
        definition: 'Completed compilations divided by every compilation submitted in the selected window. '
          + 'Failed and cancelled jobs stay in the denominator, so they reduce this rate.',
      },
      {
        // ``avg_compilation_time`` is measured inside the LaTeX worker. It is
        // not the user-observed submit-to-terminal p50, which also includes
        // queueing, worker startup, and PDF storage/finalization.
        label: 'Avg pdflatex Time',
        value: latencyValue,
        note: `Engine time · last ${selectedRange} days`,
        definition: 'Average pdflatex engine time for completed compilations. '
          + 'Excludes queue wait, worker startup, PDF storage/finalization, and cache hits, so it is lower than end-to-end submit-to-terminal latency.',
      },
      {
        label: 'Resume Count',
        value: `${stats.total_resumes}`,
        note: 'Documents in workspace',
      },
      {
        label: 'Cover Letters',
        value: `${clStats?.total ?? 0}`,
        note: 'Generated cover letters',
      },
      {
        label: 'Usage Velocity',
        value: `${avgDailyActions}/day`,
        note: 'Average tracked actions',
      },
    ]
  }, [analytics, stats, clStats, selectedRange])

  if (sessionLoading) {
    return (
      <div className="flex h-[70vh] items-center justify-center">
        <LoadingSpinner />
      </div>
    )
  }

  if (sessionError && !session) {
    return <SessionLoadError area="Dashboard" />
  }

  if (!session) {
    return (
      <div className="content-shell">
        <section className="rounded-[var(--radius-lg)] border border-line bg-surface mx-auto max-w-3xl p-8 text-center">
          <p className="font-ui text-xs uppercase tracking-[0.16em] text-fg-3">Dashboard</p>
          <h1 className="mt-2 text-3xl font-semibold text-fg">Run Dashboard</h1>
          <p className="mx-auto mt-3 max-w-xl text-fg-2">
            Sign in to review your saved runs and results.
          </p>
          <div className="mt-6 flex justify-center gap-3">
            <Link href="/login" className="rounded-[var(--radius-md)] bg-accent px-6 py-2.5 text-sm font-semibold text-accent-fg hover:brightness-110">
              Sign In
            </Link>
            <Link href="/" className="rounded-[var(--radius-md)] border border-line-2 px-6 py-2.5 text-sm text-fg hover:bg-surface-2">
              View Public Site
            </Link>
          </div>
        </section>
      </div>
    )
  }

  return (
    <div className="content-shell space-y-6">
      <section className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <p className="font-ui text-xs uppercase tracking-[0.16em] text-fg-3">Dashboard</p>
          <h1 className="mt-2 text-3xl font-semibold tracking-tight text-fg">{analyticsEnabled ? 'Usage Intelligence' : 'Run Dashboard'}</h1>
          <p className="mt-1 text-sm text-fg-2">{analyticsEnabled ? 'Detailed analytics for your personal resume optimization workflow.' : 'Review your existing runs and results.'}</p>
        </div>
        <div className="flex flex-wrap gap-2">
          {analyticsEnabled && ranges.map((range) => (
            <button
              key={range.days}
              onClick={() => setSelectedRange(range.days)}
              aria-pressed={selectedRange === range.days}
              aria-label={`Show last ${range.days} days`}
              className={`rounded-[var(--radius-md)] border px-3 py-1.5 text-xs font-semibold uppercase tracking-[0.12em] transition ${
                selectedRange === range.days
                  ? 'border-accent bg-accent-soft text-accent-strong'
                  : 'border-line bg-surface-2 text-fg-2 hover:border-line-2 hover:text-fg'
              }`}
            >
              {range.label}
            </button>
          ))}
          <Link href="/workspace" className="rounded-[var(--radius-md)] border border-line-2 px-4 py-1.5 text-xs text-fg hover:bg-surface-2">
            Workspace
          </Link>
        </div>
      </section>

      {analyticsEnabled && error && !loading && (
        <div className="flex flex-wrap items-center justify-between gap-3 rounded-[var(--radius-lg)] border border-err/30 bg-err/10 px-4 py-3">
          <div>
            <p className="text-sm font-semibold text-err">Couldn&apos;t load dashboard data</p>
            <p className="text-xs text-err/80">{error}</p>
          </div>
          <button
            onClick={fetchDashboardData}
            className="rounded-[var(--radius-md)] border border-err/40 bg-err/10 px-4 py-1.5 text-xs font-semibold text-err transition hover:bg-err/20"
          >
            Retry
          </button>
        </div>
      )}

      {analyticsEnabled && <section className="grid gap-4 md:grid-cols-2 xl:grid-cols-5">
        {loading ? (
          <div className="contents" role="status" aria-label="Loading dashboard metrics">
            {KPI_LABELS.map((label) => (
              <article key={label} className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                <p className="text-xs uppercase tracking-[0.14em] text-fg-3">{label}</p>
                <div className="mt-2 h-8 w-20 animate-pulse rounded bg-surface-2" aria-hidden="true" />
                <div className="mt-1 h-3 w-28 animate-pulse rounded bg-surface-2" aria-hidden="true" />
              </article>
            ))}
            <span className="sr-only">Loading dashboard metrics…</span>
          </div>
        ) : error ? (
          <article className="rounded-[var(--radius-lg)] border border-dashed border-err/30 bg-surface p-6 text-center md:col-span-2 xl:col-span-5">
            <p className="text-sm font-semibold text-err">Couldn&apos;t load metrics</p>
            <p className="mt-1 text-xs text-fg-3">Your metrics are unavailable right now. Use retry above to try again.</p>
          </article>
        ) : (
          kpis.map((item) => (
              <article key={item.label} className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                <div className="flex items-center gap-1.5">
                  <p className="text-xs uppercase tracking-[0.14em] text-fg-3">{item.label}</p>
                  {item.definition && (
                    <span
                      role="note"
                      tabIndex={0}
                      aria-label={`${item.label} definition: ${item.definition}`}
                      title={item.definition}
                      className="inline-flex h-4 w-4 cursor-help items-center justify-center rounded-full border border-line text-[9px] font-semibold text-fg-3"
                    >
                      ?
                    </span>
                  )}
                </div>
                <p className="mt-2 text-3xl font-semibold text-fg">{item.value}</p>
                <p className="mt-1 text-xs text-fg-2">{item.note}</p>
              </article>
            ))
        )}
      </section>}

      <div className="grid gap-6 xl:grid-cols-[1fr_340px]">
        <section className="space-y-6">
          {analyticsEnabled && <>
          <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="mb-3 flex items-end justify-between gap-4">
              <div>
                <h2 className="text-lg font-semibold text-fg">Activity Trend</h2>
                <p className="text-xs text-fg-3">Daily action density over the selected window</p>
              </div>
              <span className="rounded-[var(--radius-md)] border border-line bg-surface-2 px-2 py-1 text-[10px] uppercase tracking-[0.14em] text-fg-3">
                {selectedRange} day window
              </span>
            </div>
            {loading ? (
              <div className="h-[280px] animate-pulse rounded-[var(--radius-lg)] bg-surface-2" />
            ) : error ? (
              <ChartUnavailable heightClass="h-[280px]" onRetry={fetchDashboardData} />
            ) : (
              <ActivityAreaChart data={dailySeries} />
            )}
          </article>

          <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="mb-3">
              <h2 className="text-lg font-semibold text-fg">Feature Usage Mix</h2>
              <p className="text-xs text-fg-3">Most used actions in your current range</p>
            </div>
            {loading ? (
              <div className="h-[260px] animate-pulse rounded-[var(--radius-lg)] bg-surface-2" />
            ) : error ? (
              <ChartUnavailable heightClass="h-[260px]" onRetry={fetchDashboardData} />
            ) : (
              <FeatureUsageBars data={featureSeries} />
            )}
          </article>

          </>}
          <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <JobQueue maxJobs={10} showFilters={false} showSearch={false} />
          </article>
        </section>

        <aside className="space-y-6">
          {analyticsEnabled && <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold uppercase tracking-[0.12em] text-fg-2">
                {isStatusSeriesFallback ? 'Status of Last 10 Runs' : 'Run Status Distribution'}
              </h2>
              {isStatusSeriesFallback && !loading && !error && (
                <span
                  className="rounded-[var(--radius-md)] border border-line bg-surface-2 px-2 py-0.5 text-[9px] uppercase tracking-[0.1em] text-fg-3"
                  title={`Range-scoped status data wasn't available, so this reflects only the ${recentJobs.length} most recent run${recentJobs.length === 1 ? '' : 's'} rather than the full ${selectedRange}-day window.`}
                >
                  Last 10 only
                </span>
              )}
            </div>
            <div className="mt-4">
              {loading ? (
                <div className="h-[220px] animate-pulse rounded-[var(--radius-lg)] bg-surface-2" />
              ) : error ? (
                <ChartUnavailable heightClass="h-[220px]" onRetry={fetchDashboardData} />
              ) : (
                <StatusDonutChart data={statusSeries} totalLabel={isStatusSeriesFallback ? 'LAST 10' : 'RUNS'} />
              )}
            </div>
          </article>}

          <article className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
            <div className="mb-3 flex items-center justify-between">
              <h2 className="text-sm font-semibold uppercase tracking-[0.12em] text-fg-2">Recent Runs</h2>
              <Link href="/workspace/history" className="text-[10px] uppercase tracking-[0.12em] text-accent-strong hover:brightness-110">
                Full history
              </Link>
            </div>
            {jobsLoading ? (
              <div className="space-y-2">
                {Array.from({ length: 4 }).map((_, index) => (
                  <div key={index} className="h-14 animate-pulse rounded-[var(--radius-md)] bg-surface-2" />
                ))}
              </div>
            ) : jobsError ? (
              <div role="alert" className="space-y-2 text-sm text-err">
                <p>{jobsError}</p>
                <button onClick={() => setJobsReloadNonce((value) => value + 1)} className="underline">Retry recent runs</button>
              </div>
            ) : recentJobs.length === 0 ? (
              <p className="text-sm text-fg-3">No recent jobs recorded.</p>
            ) : (
              <div className="space-y-2">
                {recentJobs.map((job, index) => (
                  <button
                    key={job.job_id ?? `${job.last_updated}-${index}`}
                    type="button"
                    onClick={() => setSelectedJob(job)}
                    disabled={!job.job_id}
                    className="w-full rounded-[var(--radius-md)] border border-line bg-surface-2 p-3 text-left transition hover:border-line-2 hover:brightness-105 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-default disabled:opacity-70 disabled:hover:border-line disabled:hover:brightness-100"
                  >
                    <div className="flex items-start justify-between gap-2">
                      <div>
                        <p className="text-xs uppercase tracking-[0.12em] text-fg-3">{job.stage || 'Pipeline'}</p>
                        <p className="mt-1 text-sm capitalize text-fg">{job.status}</p>
                        <p className="mt-1 text-xs text-fg-3">{new Date(job.last_updated * 1000).toLocaleString()}</p>
                      </div>
                      {job.job_id && <span className="mt-0.5 shrink-0 text-xs text-accent-strong">View →</span>}
                    </div>
                  </button>
                ))}
              </div>
            )}
          </article>
        </aside>
      </div>

      {selectedJob && (
        <JobDetailModal
          job={selectedJob}
          result={selectedJobResult}
          loading={selectedJobResultLoading}
          error={selectedJobResultError}
          onClose={() => setSelectedJob(null)}
        />
      )}
    </div>
  )
}

function JobDetailModal({
  job,
  result,
  loading,
  error,
  onClose,
}: {
  job: JobStateResponse
  result: JobResultResponse | null
  loading: boolean
  error: string | null
  onClose: () => void
}) {
  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4" onClick={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="job-detail-title"
        onClick={(event) => event.stopPropagation()}
        className="w-full max-w-md rounded-[var(--radius-lg)] border border-line bg-surface p-5 shadow-xl"
      >
        <div className="flex items-start justify-between gap-4">
          <div>
            <p className="text-xs uppercase tracking-[0.14em] text-fg-3">{job.stage || 'Pipeline'}</p>
            <h2 id="job-detail-title" className="mt-1 text-lg font-semibold capitalize text-fg">
              Run {job.status}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="rounded-[var(--radius-md)] border border-line-2 px-2 py-1 text-xs text-fg-2 hover:bg-surface-2"
          >
            Close
          </button>
        </div>

        <dl className="mt-4 space-y-2 text-sm">
          <div className="flex justify-between gap-4">
            <dt className="text-fg-3">Last updated</dt>
            <dd className="text-fg">{new Date(job.last_updated * 1000).toLocaleString()}</dd>
          </div>
          {job.job_id && (
            <div className="flex justify-between gap-4">
              <dt className="text-fg-3">Job ID</dt>
              <dd className="font-mono text-xs text-fg">{job.job_id}</dd>
            </div>
          )}
          {typeof job.percent === 'number' && (
            <div className="flex justify-between gap-4">
              <dt className="text-fg-3">Progress</dt>
              <dd className="text-fg">{job.percent}%</dd>
            </div>
          )}
        </dl>

        <div className="mt-4 border-t border-line pt-4">
          {loading ? (
            <p className="text-sm text-fg-3">Loading run result…</p>
          ) : error ? (
            <p className="text-sm text-err">{error}</p>
          ) : result ? (
            <dl className="space-y-2 text-sm">
              {typeof result.ats_score === 'number' && (
                <div className="flex justify-between gap-4">
                  <dt className="text-fg-3">ATS score</dt>
                  <dd className="text-fg">{Math.round(result.ats_score)}</dd>
                </div>
              )}
              {typeof result.compilation_time === 'number' && (
                <div className="flex justify-between gap-4">
                  <dt className="text-fg-3">Compile time</dt>
                  <dd className="text-fg">{result.compilation_time.toFixed(1)}s</dd>
                </div>
              )}
              {typeof result.optimization_time === 'number' && (
                <div className="flex justify-between gap-4">
                  <dt className="text-fg-3">Optimize time</dt>
                  <dd className="text-fg">{result.optimization_time.toFixed(1)}s</dd>
                </div>
              )}
              {result.error && <p className="text-sm text-err">{result.error}</p>}
              {!result.error &&
                typeof result.ats_score !== 'number' &&
                typeof result.compilation_time !== 'number' &&
                typeof result.optimization_time !== 'number' && (
                  <p className="text-sm text-fg-3">No additional result data for this run.</p>
                )}
            </dl>
          ) : (
            <p className="text-sm text-fg-3">No additional result data for this run.</p>
          )}
        </div>

        <Link
          href="/workspace/history"
          className="mt-5 inline-block text-xs uppercase tracking-[0.12em] text-accent-strong hover:brightness-110"
        >
          View full history →
        </Link>
      </div>
    </div>
  )
}

function ChartUnavailable({ heightClass, onRetry }: { heightClass: string; onRetry: () => void }) {
  return (
    <div className={`flex ${heightClass} flex-col items-center justify-center gap-3 rounded-[var(--radius-md)] border border-dashed border-err/30 text-center`}>
      <p className="text-sm font-semibold text-err">Couldn&apos;t load</p>
      <button
        onClick={onRetry}
        className="rounded-[var(--radius-md)] border border-err/40 bg-err/10 px-3 py-1 text-xs font-semibold text-err transition hover:bg-err/20"
      >
        Retry
      </button>
    </div>
  )
}
