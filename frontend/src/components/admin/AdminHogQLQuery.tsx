'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminHogQLQueryResponse,
  type AdminHogQLTemplateId,
} from '@/lib/api-client'

const DAY_OPTIONS = [7, 30, 90] as const
const WEEK_OPTIONS = [8, 12] as const

const EVENT_OPTIONS = [
  'compilation_tracked',
  'optimization_tracked',
  'checkout_started',
  'feature_used',
  'page_view',
  'backend_signup',
  'backend_resume_created',
  'backend_compile',
  'backend_optimize',
  'backend_export',
  'backend_payment_succeeded',
] as const

export interface AdminHogQLTemplateOption {
  id: AdminHogQLTemplateId
  label: string
  description: string
  category: 'Funnel' | 'Trends' | 'Retention' | 'Replay'
  usesDays: boolean
  usesWeeks: boolean
  usesEvent: boolean
}

export const HOGQL_TEMPLATE_OPTIONS: readonly AdminHogQLTemplateOption[] = [
  {
    id: 'activation_funnel',
    label: 'Activation milestones (independent counts)',
    description:
      'Independent distinct-user counts for the fixed activation milestones; this is not an ordered funnel and users may appear in multiple steps.',
    category: 'Funnel',
    usesDays: true,
    usesWeeks: false,
    usesEvent: false,
  },
  {
    id: 'event_trends',
    label: 'Event trends',
    description: 'Daily aggregate counts for one allowlisted product event.',
    category: 'Trends',
    usesDays: true,
    usesWeeks: false,
    usesEvent: true,
  },
  {
    id: 'weekly_retention',
    label: 'Weekly retention',
    description:
      'Weekly cohorts first seen in the selected window with aggregate week-1 and week-4 return counts; immature cohorts are marked not yet eligible.',
    category: 'Retention',
    usesDays: false,
    usesWeeks: true,
    usesEvent: true,
  },
  {
    id: 'replay_health',
    label: 'Replay health',
    description: 'Daily aggregate replay metadata and console error counts.',
    category: 'Replay',
    usesDays: true,
    usesWeeks: false,
    usesEvent: false,
  },
  {
    id: 'replay_errors',
    label: 'Replay errors',
    description: 'Daily aggregate client exception counts without messages or person data.',
    category: 'Replay',
    usesDays: true,
    usesWeeks: false,
    usesEvent: false,
  },
] as const

export type AdminHogQLPanelStatus =
  | 'idle'
  | 'loading'
  | 'ready'
  | 'not_configured'
  | 'error'

export interface AdminHogQLPanelInitialState {
  status: AdminHogQLPanelStatus
  result?: AdminHogQLQueryResponse | null
  error?: string | null
}

export interface AdminHogQLQueryProps {
  /** Selected admin range; same 7/30/90-day range as the KPI cards. */
  days: number
  /** Optional testable override; production resolves state from the API. */
  initialState?: AdminHogQLPanelInitialState
}

const COUNT_COLUMNS = new Set([
  'count',
  'events',
  'users',
  'cohort_users',
  'retained_week_1',
  'retained_week_4',
  'replays',
  'active_ms',
  'console_error',
  'console_errors',
  'clicks',
  'keypresses',
  'errors',
])

export type HogQLCellStatus =
  | 'ok'
  | 'suppressed'
  | 'suppressed_complementary'
  | 'not_yet_eligible'
  | 'unavailable'
  | string
  | undefined

export function isHogQLNotConfiguredError(error: unknown): boolean {
  if (error && typeof error === 'object') {
    const candidate = error as {
      code?: unknown
      status?: unknown
      detail?: unknown
    }
    if (candidate.code === 'not_configured' || candidate.status === 'not_configured') {
      return true
    }
    const detail = candidate.detail
    if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
      const nested = detail as { code?: unknown; status?: unknown }
      if (nested.code === 'not_configured' || nested.status === 'not_configured') {
        return true
      }
    }
  }
  const message = error instanceof Error ? error.message : String(error ?? '')
  // Only the explicit backend error code opts into the not-configured state;
  // a generic temporary HTTP 503 must stay a retryable error.
  return /\bnot_configured\b/.test(message)
}

export function normalizeHogQLDays(days: number): number {
  return (DAY_OPTIONS as readonly number[]).includes(days) ? days : 30
}

export function hogQLCellLabel(
  column: string,
  value: string | number | boolean | null | undefined,
  status?: HogQLCellStatus | { suppressed?: boolean; status?: HogQLCellStatus },
): string {
  const resolvedStatus = typeof status === 'string' ? status : status?.status
  const suppressed = typeof status === 'object' && status?.suppressed === true
  if (resolvedStatus === 'suppressed' || suppressed) return 'Suppressed (<5)'
  if (resolvedStatus === 'suppressed_complementary') return 'Suppressed (complementary)'
  if (resolvedStatus === 'not_yet_eligible') return 'Not yet eligible'
  if (value == null) {
    if (resolvedStatus === 'unavailable' || COUNT_COLUMNS.has(column)) return 'Unavailable'
    return '—'
  }
  if (typeof value === 'number') {
    return Number.isFinite(value) ? new Intl.NumberFormat('en-IN').format(value) : '—'
  }
  if (typeof value === 'boolean') return value ? 'Yes' : 'No'
  return String(value)
}

export function HogQLResultsTable({ result }: { result: AdminHogQLQueryResponse }) {
  return (
    <div className="overflow-x-auto rounded-[var(--radius-md)] border border-line">
      <table className="min-w-full divide-y divide-line text-left text-xs">
        <caption className="sr-only">
          Aggregate PostHog results for the {result.label} template
        </caption>
        <thead className="bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
          <tr>
            {result.columns.map((column) => (
              <th key={column} scope="col" className="whitespace-nowrap px-3 py-2 font-semibold">
                {column}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-line">
          {result.rows.map((row, index) => (
            <tr key={`${result.template}-${index}`} className="text-fg-2">
              {result.columns.map((column) => {
                const statusRaw = row[`${column}_status`]
                const status =
                  typeof statusRaw === 'string'
                    ? statusRaw
                    : column === 'count' && row.suppressed === true
                      ? 'suppressed'
                      : undefined
                return (
                  <td key={column} className="whitespace-nowrap px-3 py-2 font-mono text-[11px]">
                    {hogQLCellLabel(column, row[column], status)}
                  </td>
                )
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {result.rows.length === 0 && (
        <p className="px-3 py-4 text-xs text-fg-3">
          No aggregate rows passed the five-entity suppression threshold.
        </p>
      )}
    </div>
  )
}

export function HogQLNotConfiguredNotice() {
  return (
    <div
      role="status"
      className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs text-warn"
    >
      <p className="font-semibold">PostHog HogQL queries are not configured</p>
      <p className="mt-1 leading-relaxed">
        The admin template proxy is disabled on this deployment because the server-only
        PostHog personal API key is missing or the API host is not a valid HTTPS URL. No
        query was sent to PostHog and no key is exposed to the browser. Configure the
        backend personal API key secret and an HTTPS PostHog API host to enable these
        aggregate templates.
      </p>
    </div>
  )
}

export function AdminHogQLQuery({ days, initialState }: AdminHogQLQueryProps) {
  const initialTemplateId =
    HOGQL_TEMPLATE_OPTIONS.find((entry) => entry.id === initialState?.result?.template)?.id ??
    'activation_funnel'
  const [templateId, setTemplateId] = useState<AdminHogQLTemplateId>(initialTemplateId)
  const [selectedDays, setSelectedDays] = useState<number>(normalizeHogQLDays(days))
  const [weeks, setWeeks] = useState<number>(8)
  const [event, setEvent] = useState<string>('compilation_tracked')
  const [status, setStatus] = useState<AdminHogQLPanelStatus>(initialState?.status ?? 'idle')
  const [result, setResult] = useState<AdminHogQLQueryResponse | null>(
    initialState?.result ?? null,
  )
  const [error, setError] = useState<string | null>(initialState?.error ?? null)
  const requestGeneration = useRef(0)
  const selectedTemplate =
    HOGQL_TEMPLATE_OPTIONS.find((entry) => entry.id === templateId) ?? HOGQL_TEMPLATE_OPTIONS[0]

  useEffect(() => {
    setSelectedDays(normalizeHogQLDays(days))
  }, [days])

  const buildParams = useCallback((): Record<string, string | number> => {
    const params: Record<string, string | number> = {}
    if (selectedTemplate.usesDays) params.days = selectedDays
    if (selectedTemplate.usesWeeks) params.weeks = weeks
    if (selectedTemplate.usesEvent) params.event = event
    return params
  }, [event, selectedDays, selectedTemplate, weeks])

  const loadQuery = useCallback(async () => {
    const generation = ++requestGeneration.current
    setStatus('loading')
    setError(null)
    try {
      const next = await apiClient.queryAdminHogQL({
        template: selectedTemplate.id,
        params: buildParams(),
      })
      if (requestGeneration.current !== generation) return
      setResult(next)
      setStatus('ready')
    } catch (err) {
      if (requestGeneration.current !== generation) return
      setResult(null)
      if (isHogQLNotConfiguredError(err)) {
        setStatus('not_configured')
        setError(null)
      } else {
        setStatus('error')
        setError(err instanceof Error ? err.message : 'Failed to run the PostHog template')
      }
    }
  }, [buildParams, selectedTemplate.id])

  useEffect(() => {
    return () => {
      requestGeneration.current += 1
    }
  }, [])

  const loading = status === 'loading'
  const notConfigured = status === 'not_configured'
  const disabled = loading || notConfigured

  return (
    <section
      aria-labelledby="posthog-hogql-heading"
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-5"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id="posthog-hogql-heading" className="text-sm font-semibold text-fg">
            PostHog HogQL templates
          </h3>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Server-side read-only templates for funnels, trends, retention, and replay metadata
            or errors. The browser chooses a template and validated parameters only; no arbitrary
            SQL editor is provided, and raw queries are rejected by the backend allowlist.
          </p>
        </div>
        <span
          className={
            notConfigured
              ? 'rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-warn'
              : 'rounded-full border border-ok/30 bg-ok/10 px-2.5 py-1 text-[10px] font-semibold uppercase tracking-wider text-ok'
          }
        >
          {notConfigured ? 'Not configured' : 'Server-proxied templates'}
        </span>
      </div>

      <div className="mt-4 grid gap-3 rounded-[var(--radius-md)] border border-line bg-surface-2/40 p-4 sm:grid-cols-2 lg:grid-cols-4">
        <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
          Template
          <select
            aria-label="HogQL template"
            value={templateId}
            disabled={disabled}
            onChange={(changeEvent) =>
              setTemplateId(changeEvent.target.value as AdminHogQLTemplateId)
            }
            className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
          >
            {HOGQL_TEMPLATE_OPTIONS.map((option) => (
              <option key={option.id} value={option.id}>
                {option.category} · {option.label}
              </option>
            ))}
          </select>
        </label>

        {selectedTemplate.usesDays && (
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Window
            <select
              aria-label="Query window in days"
              value={selectedDays}
              disabled={disabled}
              onChange={(changeEvent) => setSelectedDays(Number(changeEvent.target.value))}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
            >
              {DAY_OPTIONS.map((option) => (
                <option key={option} value={option}>
                  Last {option} days
                </option>
              ))}
            </select>
          </label>
        )}

        {selectedTemplate.usesWeeks && (
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Cohort weeks
            <select
              aria-label="Retention cohort weeks"
              value={weeks}
              disabled={disabled}
              onChange={(changeEvent) => setWeeks(Number(changeEvent.target.value))}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
            >
              {WEEK_OPTIONS.map((option) => (
                <option key={option} value={option}>
                  {option} weeks
                </option>
              ))}
            </select>
          </label>
        )}

        {selectedTemplate.usesEvent && (
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Event
            <select
              aria-label="Allowlisted PostHog event"
              value={event}
              disabled={disabled}
              onChange={(changeEvent) => setEvent(changeEvent.target.value)}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs font-normal normal-case tracking-normal text-fg"
            >
              {EVENT_OPTIONS.map((option) => (
                <option key={option} value={option}>
                  {option}
                </option>
              ))}
            </select>
          </label>
        )}

        <div className="flex items-end">
          <button
            type="button"
            disabled={disabled}
            onClick={() => void loadQuery()}
            className="w-full rounded-[var(--radius-md)] bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {loading ? 'Running allowlisted template…' : 'Run template'}
          </button>
        </div>
      </div>

      <p className="mt-2 text-[11px] leading-relaxed text-fg-3">
        {selectedTemplate.description} Queries run only when you press Run template. Read-only,
        audited, rate-limited, and bounded by the backend. Project id, credentials, SQL, and
        timeout are fixed server-side.
      </p>

      {notConfigured && <HogQLNotConfiguredNotice />}

      {status === 'error' && error && (
        <div
          role="alert"
          className="mt-4 rounded-[var(--radius-md)] border border-err/30 bg-err/10 px-4 py-3 text-xs text-err"
        >
          <p className="font-semibold">Query unavailable</p>
          <p className="mt-1 leading-relaxed">{error}</p>
          <p className="mt-1 text-[11px] text-fg-3">
            This can be a temporary upstream error; use Run template to retry. Upstream error
            bodies are never echoed. Check the admin audit log for the audited failure code.
          </p>
        </div>
      )}

      {status === 'ready' && result && (
        <div className="mt-4 space-y-3">
          <div className="flex flex-wrap items-center gap-2 text-[11px] text-fg-3">
            <span className="rounded border border-line bg-bg px-2 py-0.5 font-mono">
              {result.template}
            </span>
            <span>{result.row_count} aggregate rows</span>
            <span>min cohort {result.min_cohort_size}</span>
            <span>{result.suppressed_count} suppressed</span>
            {result.suppression.complementary_suppressed_cells > 0 && (
              <span>{result.suppression.complementary_suppressed_cells} complementary suppressed</span>
            )}
            {result.truncated && (
              <span className="rounded border border-warn/30 bg-warn/10 px-2 py-0.5 text-warn">
                Truncated to {result.limit} rows
              </span>
            )}
          </div>
          <HogQLResultsTable result={result} />
          <p className="text-[10px] leading-relaxed text-fg-3">
            Aggregate-only output. No emails, names, per-user rows, distinct identifiers,
            document content, raw SQL, or upstream error bodies are returned. Groups below{' '}
            {result.min_cohort_size} are suppressed; complementary suppression hides a large
            retained cell when its remainder against the cohort total would be 1-4. Retention
            cohorts are first seen in the selected window, and immature cohorts show Not yet
            eligible. Activation counts are independent milestone counts, not an ordered funnel.
          </p>
        </div>
      )}

      {status === 'loading' && (
        <p role="status" className="mt-4 text-xs text-fg-3">
          Running server-side template…
        </p>
      )}

      <div className="mt-4 grid gap-2 border-t border-line pt-3 text-[11px] leading-relaxed text-fg-3 sm:grid-cols-2">
        <p>
          <span className="font-semibold text-fg-2">Allowlist only.</span> Unknown templates,
          extra fields, writes, DDL, multiple statements, and PII tables or columns are rejected
          before any PostHog request. There is no raw SQL field or browser-side query editor.
        </p>
        <p>
          <span className="font-semibold text-fg-2">Bounded and audited.</span> Requests are
          rate-limited per actor, use a fixed project id and server-only key, cap rows, timeout,
          and response size, and record the actor, template, and parameters hash in the admin
          audit log.
        </p>
      </div>
    </section>
  )
}

export default AdminHogQLQuery
