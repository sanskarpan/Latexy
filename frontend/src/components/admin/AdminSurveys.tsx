'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  apiClient,
  type AdminSurveyAggregateRow,
  type AdminSurveyAnalyticsResponse,
  type AdminSurveyDefinition,
  type AdminSurveyListResponse,
  type SurveyKind,
  type SurveyStatus,
} from '@/lib/api-client'

const numberFormatter = new Intl.NumberFormat('en-IN')

function formatCount(value: number | null | undefined): string {
  return typeof value === 'number' && Number.isFinite(value)
    ? numberFormatter.format(value)
    : 'Hidden (<5)'
}

function formatPct(value: number | null | undefined, digits = 1): string {
  return typeof value === 'number' && Number.isFinite(value)
    ? `${value.toFixed(digits)}%`
    : 'Hidden (<5)'
}

function formatScore(value: number | null | undefined, digits = 1): string {
  return typeof value === 'number' && Number.isFinite(value)
    ? value.toFixed(digits)
    : 'Hidden (<5)'
}

function rowMetricLabel(row: AdminSurveyAggregateRow): string {
  if (row.kind === 'nps') {
    return row.nps_score == null ? 'Hidden (<5)' : `${row.nps_score.toFixed(1)} NPS`
  }
  return row.average_score == null
    ? 'Hidden (<5)'
    : `${row.average_score.toFixed(2)} avg · ${formatPct(row.top2_box_pct)} top-2`
}

function MetricCard({
  label,
  value,
  detail,
  suppressed,
}: {
  label: string
  value: string
  detail: string
  suppressed?: boolean
}) {
  return (
    <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
      <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
        {label}
      </p>
      <p className="mt-2 text-2xl font-semibold tracking-tight text-fg">{value}</p>
      <p className="mt-1 text-[11px] leading-relaxed text-fg-3">
        {suppressed ? 'Suppressed: sample below five' : detail}
      </p>
    </div>
  )
}

function BreakdownTable({
  title,
  rows,
  firstColumnLabel,
  firstColumn,
}: {
  title: string
  rows: AdminSurveyAggregateRow[]
  firstColumnLabel: string
  firstColumn: (row: AdminSurveyAggregateRow) => string
}) {
  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="border-b border-line px-4 py-3">
        <h3 className="text-xs font-semibold text-fg">{title}</h3>
      </div>
      <div className="overflow-x-auto">
        <table className="min-w-full text-left text-xs">
          <caption className="sr-only">{title}</caption>
          <thead className="bg-surface-2 text-[10px] uppercase tracking-[0.14em] text-fg-3">
            <tr>
              <th scope="col" className="px-3 py-2 font-semibold">{firstColumnLabel}</th>
              <th scope="col" className="px-3 py-2 font-semibold">Kind</th>
              <th scope="col" className="px-3 py-2 text-right font-semibold">Sample</th>
              <th scope="col" className="px-3 py-2 text-right font-semibold">Score</th>
              <th scope="col" className="px-3 py-2 font-semibold">Suppressed cells</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-line">
            {rows.map((row, index) => (
              <tr key={`${firstColumn(row)}:${row.kind}:${index}`}>
                <td className="px-3 py-1.5 font-medium text-fg">{firstColumn(row)}</td>
                <td className="px-3 py-1.5 uppercase text-fg-3">{row.kind}</td>
                <td className="px-3 py-1.5 text-right text-fg-2">{formatCount(row.sample_size)}</td>
                <td className="px-3 py-1.5 text-right text-fg-2">{rowMetricLabel(row)}</td>
                <td className="px-3 py-1.5 text-[10px] text-fg-3">
                  {row.suppressed
                    ? row.suppressed_cells.join(', ') || 'suppressed'
                    : '—'}
                </td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={5} className="px-3 py-4 text-center text-fg-3">
                  No responses in this period.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function splitList(value: string): string[] {
  return Array.from(
    new Set(
      value
        .split(',')
        .map((item) => item.trim())
        .filter(Boolean),
    ),
  )
}

export default function AdminSurveys() {
  const [analytics, setAnalytics] = useState<AdminSurveyAnalyticsResponse | null>(null)
  const [surveyList, setSurveyList] = useState<AdminSurveyListResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [days, setDays] = useState(30)
  const [surveyFilter, setSurveyFilter] = useState('')
  const [kindFilter, setKindFilter] = useState<'' | SurveyKind>('')
  const [planFilter, setPlanFilter] = useState('')
  const [featureFilter, setFeatureFilter] = useState('')
  const [reason, setReason] = useState('')
  const [creating, setCreating] = useState(false)
  const [mutationError, setMutationError] = useState<string | null>(null)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [editName, setEditName] = useState('')
  const [editPrompt, setEditPrompt] = useState('')
  const [editStatus, setEditStatus] = useState<SurveyStatus>('draft')
  const [editCooldown, setEditCooldown] = useState(30)
  const [editCap, setEditCap] = useState(1)
  const [newSurvey, setNewSurvey] = useState({
    key: '',
    name: '',
    prompt: '',
    kind: 'nps' as SurveyKind,
    status: 'draft' as 'draft' | 'active' | 'paused',
    planFamilies: [] as string[],
    featureKeys: '',
    triggerEvent: 'page_view',
    surface: 'dashboard',
    cooldownDays: 30,
    displayCap: 1,
  })
  const generation = useRef(0)

  const catalog = surveyList?.catalog
  const planFamilies = catalog?.plan_families ?? ['free', 'basic', 'pro', 'byok', 'team']
  const triggerEvents = catalog?.trigger_events ?? ['page_view']
  const surfaces = catalog?.surfaces ?? ['dashboard']
  const featureKeys = useMemo(() => catalog?.feature_keys ?? [], [catalog])

  const load = useCallback(async () => {
    const current = ++generation.current
    setLoading(true)
    setError(null)
    try {
      const [analyticsData, definitions] = await Promise.all([
        apiClient.getAdminSurveyAnalytics({
          days,
          survey_id: surveyFilter || undefined,
          kind: kindFilter || undefined,
          plan_family: planFilter || undefined,
          feature_key: featureFilter || undefined,
        }),
        apiClient.getAdminSurveys({ limit: 100 }),
      ])
      if (generation.current !== current) return
      setAnalytics(analyticsData)
      setSurveyList(definitions)
    } catch (err) {
      if (generation.current !== current) return
      setError(err instanceof Error ? err.message : 'Failed to load survey analytics')
    } finally {
      if (generation.current === current) setLoading(false)
    }
  }, [days, surveyFilter, kindFilter, planFilter, featureFilter])

  useEffect(() => {
    void load()
    return () => {
      generation.current += 1
    }
  }, [load])

  const cleanReason = reason.trim()

  const createSurvey = async () => {
    setMutationError(null)
    if (cleanReason.length < 3) {
      setMutationError('Enter a reason for survey changes (at least 3 characters)')
      return
    }
    setCreating(true)
    try {
      await apiClient.createAdminSurvey({
        key: newSurvey.key.trim(),
        name: newSurvey.name.trim(),
        prompt: newSurvey.prompt.trim(),
        kind: newSurvey.kind,
        status: newSurvey.status,
        target_plan_families: newSurvey.planFamilies,
        target_feature_keys: splitList(newSurvey.featureKeys),
        trigger_event: newSurvey.triggerEvent,
        surface: newSurvey.surface,
        cooldown_days: newSurvey.cooldownDays,
        display_cap: newSurvey.displayCap,
        reason: cleanReason,
      })
      setNewSurvey({
        key: '',
        name: '',
        prompt: '',
        kind: 'nps',
        status: 'draft',
        planFamilies: [],
        featureKeys: '',
        triggerEvent: 'page_view',
        surface: 'dashboard',
        cooldownDays: 30,
        displayCap: 1,
      })
      await load()
    } catch (err) {
      setMutationError(err instanceof Error ? err.message : 'Failed to create survey')
    } finally {
      setCreating(false)
    }
  }

  const startEdit = (row: AdminSurveyDefinition) => {
    setEditingId(row.id)
    setEditName(row.name)
    setEditPrompt(row.prompt)
    setEditStatus(row.status)
    setEditCooldown(row.cooldown_days)
    setEditCap(row.display_cap)
    setMutationError(null)
  }

  const saveEdit = async (row: AdminSurveyDefinition) => {
    setMutationError(null)
    if (cleanReason.length < 3) {
      setMutationError('Enter a reason for survey changes (at least 3 characters)')
      return
    }
    try {
      await apiClient.updateAdminSurvey(row.id, {
        expected_version: row.version,
        reason: cleanReason,
        name: editName.trim(),
        prompt: editPrompt.trim(),
        status: editStatus,
        cooldown_days: editCooldown,
        display_cap: editCap,
      })
      setEditingId(null)
      await load()
    } catch (err) {
      setMutationError(err instanceof Error ? err.message : 'Failed to update survey')
    }
  }

  const archiveSurvey = async (row: AdminSurveyDefinition) => {
    setMutationError(null)
    if (cleanReason.length < 3) {
      setMutationError('Enter a reason for survey changes (at least 3 characters)')
      return
    }
    try {
      await apiClient.archiveAdminSurvey(row.id, {
        expected_version: row.version,
        reason: cleanReason,
      })
      await load()
    } catch (err) {
      setMutationError(err instanceof Error ? err.message : 'Failed to archive survey')
    }
  }

  const summary = analytics?.summary
  const nps = summary?.nps
  const csat = summary?.csat
  const trendRows = analytics ? [...analytics.trends.nps, ...analytics.trends.csat] : []
  trendRows.sort((a, b) => `${a.date}:${a.kind}`.localeCompare(`${b.date}:${b.kind}`))

  return (
    <div className="space-y-6">
      <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-fg">In-app surveys</h2>
            <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
              Aggregate-only NPS and CSAT reporting. Responses are pseudonymous,
              consent-gated at write time, and store a score only. No account id,
              email, respondent key, IP address, user agent or free-text comment is
              available here. Samples below five are fully suppressed; small buckets
              hide a complementary bucket so subtraction cannot recover them.
            </p>
          </div>
          <button
            type="button"
            onClick={() => void load()}
            disabled={loading}
            className="rounded border border-line px-2.5 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
          >
            Refresh
          </button>
        </div>

        <div className="mt-4 grid gap-2 sm:grid-cols-2 lg:grid-cols-5">
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Days
            <select
              value={days}
              onChange={(event) => setDays(Number(event.target.value))}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              {[7, 30, 90, 365].map((value) => (
                <option key={value} value={value}>{value} days</option>
              ))}
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Survey
            <select
              value={surveyFilter}
              onChange={(event) => setSurveyFilter(event.target.value)}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              <option value="">All surveys</option>
              {(surveyList?.surveys ?? []).map((survey) => (
                <option key={survey.id} value={survey.id}>{survey.key}</option>
              ))}
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Kind
            <select
              value={kindFilter}
              onChange={(event) => setKindFilter(event.target.value as '' | SurveyKind)}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              <option value="">NPS + CSAT</option>
              <option value="nps">NPS</option>
              <option value="csat">CSAT</option>
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Plan family
            <select
              value={planFilter}
              onChange={(event) => setPlanFilter(event.target.value)}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              <option value="">All plans</option>
              {planFamilies.map((family) => (
                <option key={family} value={family}>{family}</option>
              ))}
            </select>
          </label>
          <label className="text-[10px] font-semibold uppercase tracking-wider text-fg-3">
            Feature
            <select
              value={featureFilter}
              onChange={(event) => setFeatureFilter(event.target.value)}
              className="mt-1 block w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              <option value="">All features</option>
              {featureKeys.map((key) => (
                <option key={key} value={key}>{key}</option>
              ))}
            </select>
          </label>
        </div>
      </section>

      {error && (
        <p role="alert" className="rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err">
          {error}
        </p>
      )}
      {mutationError && (
        <p role="alert" className="rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err">
          {mutationError}
        </p>
      )}

      {analytics && summary && nps && csat && (
        <>
          <section className="space-y-3">
            <div className="flex flex-wrap items-center gap-2 text-[10px] text-fg-3">
              <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1">
                {analytics.days} days · UTC half-open · minimum sample {analytics.minimum_sample}
              </span>
              <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1">
                suppressed cells: {analytics.suppressed_cells}
              </span>
              {analytics.suppressed && (
                <span className="rounded-full border border-warn/30 bg-warn/10 px-2.5 py-1 text-warn">
                  Some cells hidden to protect small cohorts
                </span>
              )}
            </div>
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
              <MetricCard
                label="NPS"
                value={formatScore(nps.nps_score)}
                detail={`${formatCount(nps.promoters)} promoters · ${formatCount(nps.detractors)} detractors`}
                suppressed={nps.suppressed}
              />
              <MetricCard
                label="CSAT average"
                value={formatScore(csat.average_score, 2)}
                detail={`${formatCount(csat.sample_size)} responses`}
                suppressed={csat.suppressed}
              />
              <MetricCard
                label="CSAT top-2-box"
                value={formatPct(csat.top2_box_pct)}
                detail="Score 4 or 5"
                suppressed={csat.suppressed}
              />
              <MetricCard
                label="Responses"
                value={formatCount(summary.total_responses)}
                detail="NPS and CSAT combined in period"
                suppressed={summary.total_responses === null}
              />
            </div>
            <p className="text-[10px] leading-relaxed text-fg-3">
              {analytics.definitions.nps} {analytics.definitions.csat}{' '}
              CSV/JSON exports are intentionally absent: only aggregate summaries are served.
            </p>
          </section>

          <div className="grid gap-4 lg:grid-cols-2">
            <BreakdownTable
              title="Trend by UTC day"
              rows={trendRows}
              firstColumnLabel="Date"
              firstColumn={(row) => row.date ?? '—'}
            />
            <BreakdownTable
              title="Plan family breakdown"
              rows={analytics.by_plan}
              firstColumnLabel="Plan family"
              firstColumn={(row) => row.plan_family ?? '—'}
            />
          </div>
          <div className="grid gap-4 lg:grid-cols-2">
            <BreakdownTable
              title="Feature breakdown"
              rows={analytics.by_feature}
              firstColumnLabel="Feature"
              firstColumn={(row) => row.feature_label ?? row.feature_key ?? 'No feature'}
            />
            <BreakdownTable
              title="Survey breakdown"
              rows={analytics.by_survey}
              firstColumnLabel="Survey"
              firstColumn={(row) => row.survey_key ?? '—'}
            />
          </div>
        </>
      )}

      <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
        <div className="border-b border-line px-5 py-4">
          <h3 className="text-sm font-semibold text-fg">Survey definitions</h3>
          <p className="mt-1 text-xs leading-relaxed text-fg-3">
            Create, update and archive definitions. Every mutation requires a reason,
            uses optimistic versioning, and writes an audit row in the same transaction.
          </p>
          <label className="mt-3 block text-[11px] text-fg-2">
            Reason for survey changes (required)
            <input
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              maxLength={1000}
              placeholder="Ticket or incident reference (required)"
              className="mt-1 block w-full max-w-xl rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
            />
          </label>
        </div>

        <div className="space-y-4 border-b border-line p-5">
          <h4 className="text-xs font-semibold text-fg">Create survey definition</h4>
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            <label className="text-[11px] text-fg-2">
              Key (lowercase slug)
              <input
                value={newSurvey.key}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, key: event.target.value }))}
                maxLength={64}
                placeholder="q4_nps"
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              />
            </label>
            <label className="text-[11px] text-fg-2">
              Name
              <input
                value={newSurvey.name}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, name: event.target.value }))}
                maxLength={120}
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              />
            </label>
            <label className="text-[11px] text-fg-2">
              Kind
              <select
                value={newSurvey.kind}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, kind: event.target.value as SurveyKind }))}
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              >
                <option value="nps">NPS (0-10)</option>
                <option value="csat">CSAT (1-5)</option>
              </select>
            </label>
            <label className="text-[11px] text-fg-2 sm:col-span-2">
              Prompt
              <input
                value={newSurvey.prompt}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, prompt: event.target.value }))}
                maxLength={500}
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              />
            </label>
            <label className="text-[11px] text-fg-2">
              Status
              <select
                value={newSurvey.status}
                onChange={(event) =>
                  setNewSurvey((prev) => ({
                    ...prev,
                    status: event.target.value as 'draft' | 'active' | 'paused',
                  }))
                }
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              >
                <option value="draft">draft</option>
                <option value="active">active</option>
                <option value="paused">paused</option>
              </select>
            </label>
            <label className="text-[11px] text-fg-2">
              Trigger event
              <select
                value={newSurvey.triggerEvent}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, triggerEvent: event.target.value }))}
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              >
                {triggerEvents.map((event) => (
                  <option key={event} value={event}>{event}</option>
                ))}
              </select>
            </label>
            <label className="text-[11px] text-fg-2">
              Surface
              <select
                value={newSurvey.surface}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, surface: event.target.value }))}
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              >
                {surfaces.map((surface) => (
                  <option key={surface} value={surface}>{surface}</option>
                ))}
              </select>
            </label>
            <label className="text-[11px] text-fg-2">
              Cooldown days
              <input
                type="number"
                min={0}
                max={365}
                value={newSurvey.cooldownDays}
                onChange={(event) =>
                  setNewSurvey((prev) => ({ ...prev, cooldownDays: Number(event.target.value) }))
                }
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              />
            </label>
            <label className="text-[11px] text-fg-2">
              Display cap
              <input
                type="number"
                min={1}
                max={20}
                value={newSurvey.displayCap}
                onChange={(event) =>
                  setNewSurvey((prev) => ({ ...prev, displayCap: Number(event.target.value) }))
                }
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              />
            </label>
            <label className="text-[11px] text-fg-2">
              Target feature keys (comma separated, optional)
              <input
                value={newSurvey.featureKeys}
                onChange={(event) => setNewSurvey((prev) => ({ ...prev, featureKeys: event.target.value }))}
                placeholder="compile, ats_score"
                className="mt-1 block w-full rounded border border-line bg-bg px-2.5 py-1.5 text-xs text-fg"
              />
            </label>
          </div>
          <fieldset className="text-[11px] text-fg-2">
            <legend className="font-semibold text-fg-3">Target plan families (empty = all)</legend>
            <div className="mt-1 flex flex-wrap gap-3">
              {planFamilies.map((family) => (
                <label key={family} className="inline-flex items-center gap-1">
                  <input
                    type="checkbox"
                    checked={newSurvey.planFamilies.includes(family)}
                    onChange={(event) =>
                      setNewSurvey((prev) => ({
                        ...prev,
                        planFamilies: event.target.checked
                          ? [...prev.planFamilies, family]
                          : prev.planFamilies.filter((item) => item !== family),
                      }))
                    }
                  />
                  {family}
                </label>
              ))}
            </div>
          </fieldset>
          <button
            type="button"
            onClick={() => void createSurvey()}
            disabled={creating}
            className="rounded-[var(--radius-md)] bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:opacity-90 disabled:opacity-40"
          >
            {creating ? 'Creating…' : 'Create survey'}
          </button>
        </div>

        <div className="overflow-x-auto">
          <table className="min-w-full text-left text-xs">
            <caption className="sr-only">Survey definitions with edit and archive controls</caption>
            <thead className="bg-surface-2 text-[10px] uppercase tracking-[0.14em] text-fg-3">
              <tr>
                <th scope="col" className="px-3 py-2 font-semibold">Key</th>
                <th scope="col" className="px-3 py-2 font-semibold">Name</th>
                <th scope="col" className="px-3 py-2 font-semibold">Kind</th>
                <th scope="col" className="px-3 py-2 font-semibold">Status</th>
                <th scope="col" className="px-3 py-2 font-semibold">Version</th>
                <th scope="col" className="px-3 py-2 font-semibold">Targeting</th>
                <th scope="col" className="px-3 py-2 font-semibold">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-line">
              {(surveyList?.surveys ?? []).map((row) => (
                <tr key={row.id} className="align-top">
                  <td className="px-3 py-2 font-mono text-[11px] text-fg">{row.key}</td>
                  <td className="px-3 py-2 text-fg">
                    {editingId === row.id ? (
                      <div className="space-y-2">
                        <input
                          aria-label="Survey name"
                          value={editName}
                          onChange={(event) => setEditName(event.target.value)}
                          className="block w-full rounded border border-line bg-bg px-2 py-1 text-xs"
                        />
                        <input
                          aria-label="Survey prompt"
                          value={editPrompt}
                          onChange={(event) => setEditPrompt(event.target.value)}
                          className="block w-full rounded border border-line bg-bg px-2 py-1 text-xs"
                        />
                        <div className="flex flex-wrap gap-2">
                          <select
                            aria-label="Survey status"
                            value={editStatus}
                            onChange={(event) => setEditStatus(event.target.value as SurveyStatus)}
                            className="rounded border border-line bg-bg px-2 py-1 text-xs"
                          >
                            {(catalog?.statuses ?? ['draft', 'active', 'paused', 'archived']).map((status) => (
                              <option key={status} value={status}>{status}</option>
                            ))}
                          </select>
                          <input
                            aria-label="Cooldown days"
                            type="number"
                            min={0}
                            max={365}
                            value={editCooldown}
                            onChange={(event) => setEditCooldown(Number(event.target.value))}
                            className="w-20 rounded border border-line bg-bg px-2 py-1 text-xs"
                          />
                          <input
                            aria-label="Display cap"
                            type="number"
                            min={1}
                            max={20}
                            value={editCap}
                            onChange={(event) => setEditCap(Number(event.target.value))}
                            className="w-20 rounded border border-line bg-bg px-2 py-1 text-xs"
                          />
                        </div>
                      </div>
                    ) : (
                      <>
                        <span className="font-medium text-fg">{row.name}</span>
                        <span className="mt-0.5 block text-[10px] text-fg-3">{row.prompt}</span>
                      </>
                    )}
                  </td>
                  <td className="px-3 py-2 uppercase text-fg-3">{row.kind}</td>
                  <td className="px-3 py-2 text-fg-2">{row.status}</td>
                  <td className="px-3 py-2 text-fg-3">v{row.version}</td>
                  <td className="px-3 py-2 text-[10px] text-fg-3">
                    plans: {row.target_plan_families.join(', ') || 'all'}
                    <br />
                    features: {row.target_feature_keys.join(', ') || 'all'}
                    <br />
                    cooldown {row.cooldown_days}d · cap {row.display_cap}
                  </td>
                  <td className="px-3 py-2">
                    <div className="flex flex-wrap gap-1">
                      {editingId === row.id ? (
                        <>
                          <button
                            type="button"
                            onClick={() => void saveEdit(row)}
                            className="rounded border border-line px-2 py-1 text-[10px] font-medium text-fg hover:bg-surface-2"
                          >
                            Save changes
                          </button>
                          <button
                            type="button"
                            onClick={() => setEditingId(null)}
                            className="rounded border border-line px-2 py-1 text-[10px] text-fg-2 hover:bg-surface-2"
                          >
                            Cancel
                          </button>
                        </>
                      ) : (
                        <button
                          type="button"
                          onClick={() => startEdit(row)}
                          disabled={row.status === 'archived'}
                          className="rounded border border-line px-2 py-1 text-[10px] font-medium text-fg hover:bg-surface-2 disabled:opacity-40"
                        >
                          Edit
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => void archiveSurvey(row)}
                        disabled={row.status === 'archived'}
                        className="rounded border border-line px-2 py-1 text-[10px] font-medium text-err hover:bg-surface-2 disabled:opacity-40"
                      >
                        Archive
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
              {(surveyList?.surveys ?? []).length === 0 && (
                <tr>
                  <td colSpan={7} className="px-3 py-5 text-center text-fg-3">
                    No survey definitions yet.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
}
