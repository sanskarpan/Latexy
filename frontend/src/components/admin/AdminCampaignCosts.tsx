'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  apiClient,
  type AdminCampaignCostEntry,
  type AdminCampaignCostReport,
  type AdminCampaignCostReportRow,
} from '@/lib/api-client'
import { parseCampaignCostCsv } from '@/lib/campaign-cost-import'
import { isSupportedCurrency } from '@/lib/currency'
import { AdminCohortToggle, useAdminCohortFilter } from './AdminCohortControl'
import { formatDateTime, formatMinorMoney, formatNumber } from './admin-format'

const ENTRIES_PAGE_SIZE = 200

function isoDate(value: Date): string {
  return value.toISOString().slice(0, 10)
}

function defaultPeriodStart(): string {
  const now = new Date()
  return isoDate(new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1)))
}

function defaultPeriodEnd(): string {
  return isoDate(new Date())
}

function SuppressedCell({ label, minimum }: { label: string; minimum: number }) {
  return (
    <span className="text-fg-3" title={`Hidden: fewer than ${minimum} users in this cohort`}>
      Suppressed · {label}
    </span>
  )
}

function ReportCell({
  row,
  cell,
  value,
  format,
  minimum,
}: {
  row: AdminCampaignCostReportRow | { suppressed_cells: string[] }
  cell: string
  value: number | null
  format: (value: number) => string
  minimum: number
}) {
  if (row.suppressed_cells.includes(cell)) {
    return <SuppressedCell label="<5" minimum={minimum} />
  }
  if (value == null || !Number.isFinite(value)) return <span className="text-fg-3">—</span>
  return <>{format(value)}</>
}

function money(minor: number | null, currency: string): string {
  return minor == null ? '—' : formatMinorMoney(minor, currency)
}

function ratio(value: number | null): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value.toFixed(2)}x`
}

function payback(value: number | null): string {
  return value == null || !Number.isFinite(value) ? '—' : `${value.toFixed(1)} mo`
}

function SpendInput({ value, currency }: { value: number | null; currency: string }) {
  if (value == null) return <span>—</span>
  return (
    <span>
      {formatMinorMoney(value, currency)}
      <span className="ml-1 text-[10px] text-fg-3">({formatNumber(value)} minor)</span>
    </span>
  )
}

function CostRow({
  entry,
  onEdit,
  onDelete,
}: {
  entry: AdminCampaignCostEntry
  onEdit: (entry: AdminCampaignCostEntry) => void
  onDelete: (entry: AdminCampaignCostEntry) => void
}) {
  return (
    <tr className="border-b border-line last:border-0">
      <td className="px-4 py-2.5 text-fg-2">
        {entry.period_start} → {entry.period_end}
      </td>
      <td className="px-4 py-2.5 font-medium text-fg">{entry.campaign}</td>
      <td className="px-4 py-2.5 text-fg-2">{entry.source ?? 'not set'}</td>
      <td className="px-4 py-2.5 text-right text-fg-2">
        <SpendInput value={entry.spend_minor} currency={entry.currency} />
      </td>
      <td className="px-4 py-2.5 text-fg-2">{entry.currency}</td>
      <td className="max-w-[220px] truncate px-4 py-2.5 text-fg-3" title={entry.notes ?? ''}>
        {entry.notes ?? '—'}
      </td>
      <td className="px-4 py-2.5 text-fg-3">{formatDateTime(entry.updated_at)}</td>
      <td className="px-4 py-2.5 text-right">
        <div className="inline-flex gap-1.5">
          <button
            type="button"
            onClick={() => onEdit(entry)}
            aria-label={`Edit cost entry for ${entry.campaign} (${entry.period_start} to ${entry.period_end}, ${entry.source ?? 'no source'})`}
            className="rounded border border-line px-2 py-1 text-[11px] font-medium text-fg-2 hover:bg-surface-2"
          >
            Edit
          </button>
          <button
            type="button"
            onClick={() => onDelete(entry)}
            aria-label={`Delete cost entry for ${entry.campaign} (${entry.period_start} to ${entry.period_end}, ${entry.source ?? 'no source'})`}
            className="rounded border border-err/30 px-2 py-1 text-[11px] font-medium text-err hover:bg-err/[0.06]"
          >
            Delete
          </button>
        </div>
      </td>
    </tr>
  )
}

export default function AdminCampaignCosts({ days }: { days: number }) {
  const [report, setReport] = useState<AdminCampaignCostReport | null>(null)
  const [reportLoading, setReportLoading] = useState(true)
  const [reportError, setReportError] = useState<string | null>(null)
  const [currency, setCurrency] = useState('')
  const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
  const reportGeneration = useRef(0)

  const [entries, setEntries] = useState<AdminCampaignCostEntry[]>([])
  const [entriesTotal, setEntriesTotal] = useState(0)
  const [entriesOffset, setEntriesOffset] = useState(0)
  const [entriesError, setEntriesError] = useState<string | null>(null)
  const entriesGeneration = useRef(0)
  const campaignInputRef = useRef<HTMLInputElement | null>(null)

  const [editingId, setEditingId] = useState<string | null>(null)
  const [campaign, setCampaign] = useState('')
  const [source, setSource] = useState('')
  const [periodStart, setPeriodStart] = useState(defaultPeriodStart)
  const [periodEnd, setPeriodEnd] = useState(defaultPeriodEnd)
  const [spendMinor, setSpendMinor] = useState('')
  const [spendCurrency, setSpendCurrency] = useState('INR')
  const [notes, setNotes] = useState('')
  const [reason, setReason] = useState('')
  const [formError, setFormError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)

  const [csvText, setCsvText] = useState('')
  const [importReason, setImportReason] = useState('')
  const [importError, setImportError] = useState<string | null>(null)
  const [importNotice, setImportNotice] = useState<string | null>(null)
  const [importing, setImporting] = useState(false)

  const loadReport = useCallback(async () => {
    const generation = ++reportGeneration.current
    setReportLoading(true)
    setReportError(null)
    try {
      const next = await apiClient.getAdminCampaignRoi({
        days,
        currency: currency || undefined,
        include_internal: includeInternal,
      })
      if (reportGeneration.current === generation) {
        setReport(next)
        setCurrency((current) => current || next.currency)
      }
    } catch (err) {
      if (reportGeneration.current === generation) {
        setReportError(err instanceof Error ? err.message : 'Failed to load campaign ROI')
      }
    } finally {
      if (reportGeneration.current === generation) setReportLoading(false)
    }
  }, [days, currency, includeInternal])

  const loadEntries = useCallback(async (offset = 0) => {
    const generation = ++entriesGeneration.current
    setEntriesError(null)
    try {
      const next = await apiClient.getAdminCampaignCosts({
        limit: ENTRIES_PAGE_SIZE,
        offset,
      })
      if (entriesGeneration.current === generation) {
        setEntries(next.items)
        setEntriesTotal(next.total)
        setEntriesOffset(next.offset)
      }
    } catch (err) {
      if (entriesGeneration.current === generation) {
        setEntriesError(err instanceof Error ? err.message : 'Failed to load cost entries')
      }
    }
  }, [])

  useEffect(() => {
    void loadReport()
  }, [loadReport])

  useEffect(() => {
    void loadEntries(0)
  }, [loadEntries])

  useEffect(() => {
    if (!editingId) return
    const frame = window.requestAnimationFrame(() => {
      campaignInputRef.current?.focus()
      campaignInputRef.current?.scrollIntoView({ block: 'nearest' })
    })
    return () => window.cancelAnimationFrame(frame)
  }, [editingId])

  const resetForm = useCallback(() => {
    setEditingId(null)
    setCampaign('')
    setSource('')
    setPeriodStart(defaultPeriodStart())
    setPeriodEnd(defaultPeriodEnd())
    setSpendMinor('')
    setSpendCurrency(currency || 'INR')
    setNotes('')
    setReason('')
    setFormError(null)
  }, [currency])

  const beginEdit = useCallback((entry: AdminCampaignCostEntry) => {
    setEditingId(entry.id)
    setCampaign(entry.campaign)
    setSource(entry.source ?? '')
    setPeriodStart(entry.period_start)
    setPeriodEnd(entry.period_end)
    setSpendMinor(String(entry.spend_minor))
    setSpendCurrency(entry.currency)
    setNotes(entry.notes ?? '')
    setReason('')
    setFormError(null)
    setNotice(null)
  }, [])

  const submitForm = useCallback(async () => {
    setFormError(null)
    setNotice(null)
    const spendValue = Number(spendMinor)
    if (!campaign.trim()) {
      setFormError('Campaign is required')
      return
    }
    if (!Number.isSafeInteger(spendValue) || spendValue <= 0) {
      setFormError('Spend (minor units) must be a positive whole number')
      return
    }
    if (periodEnd < periodStart) {
      setFormError('Period end must be on or after period start')
      return
    }
    if (!isSupportedCurrency(spendCurrency)) {
      setFormError('Currency must be a supported three-letter ISO-4217 code')
      return
    }
    if (editingId && reason.trim().length < 3) {
      setFormError('A correction reason of at least 3 characters is required')
      return
    }
    setSaving(true)
    try {
      const shared = {
        campaign: campaign.trim(),
        source: source.trim() || null,
        period_start: periodStart,
        period_end: periodEnd,
        spend_minor: spendValue,
        currency: spendCurrency.trim().toUpperCase(),
        notes: notes.trim() || null,
      }
      if (editingId) {
        await apiClient.updateAdminCampaignCost(editingId, {
          ...shared,
          reason: reason.trim(),
        })
        setNotice('Cost entry corrected with audit trail')
      } else {
        await apiClient.createAdminCampaignCost({
          ...shared,
          reason: reason.trim() || undefined,
        })
        setNotice('Cost entry added')
      }
      resetForm()
      await Promise.all([loadEntries(entriesOffset), loadReport()])
    } catch (err) {
      setFormError(err instanceof Error ? err.message : 'Could not save cost entry')
    } finally {
      setSaving(false)
    }
  }, [
    campaign,
    source,
    periodStart,
    periodEnd,
    spendMinor,
    spendCurrency,
    notes,
    reason,
    editingId,
    entriesOffset,
    resetForm,
    loadEntries,
    loadReport,
  ])

  const deleteEntry = useCallback(
    async (entry: AdminCampaignCostEntry) => {
      setEntriesError(null)
      setNotice(null)
      const rawReason = window.prompt(
        'Reason for deleting this cost entry (required, audited, min 3 chars)',
      )
      if (rawReason === null) return
      const deleteReason = rawReason.trim()
      if (deleteReason.length < 3 || deleteReason.length > 500) {
        setEntriesError(
          'Deletion reason must be 3-500 characters; no cost entry was deleted.',
        )
        return
      }
      try {
        await apiClient.deleteAdminCampaignCost(entry.id, deleteReason)
        setNotice('Cost entry deleted with audit trail')
        if (editingId === entry.id) resetForm()
        const nextOffset =
          entries.length === 1 && entriesOffset > 0
            ? Math.max(0, entriesOffset - ENTRIES_PAGE_SIZE)
            : entriesOffset
        await Promise.all([loadEntries(nextOffset), loadReport()])
      } catch (err) {
        setEntriesError(err instanceof Error ? err.message : 'Could not delete cost entry')
      }
    },
    [editingId, entries.length, entriesOffset, resetForm, loadEntries, loadReport],
  )

  const runImport = useCallback(async () => {
    setImportError(null)
    setImportNotice(null)
    const parsed = parseCampaignCostCsv(csvText)
    if (parsed.errors.length > 0) {
      setImportError(parsed.errors.slice(0, 6).join('; '))
      return
    }
    setImporting(true)
    try {
      const result = await apiClient.importAdminCampaignCosts({
        rows: parsed.rows,
        reason: importReason.trim() || undefined,
      })
      setImportNotice(
        `Imported ${formatNumber(result.created)} cost ${result.created === 1 ? 'entry' : 'entries'}`,
      )
      setCsvText('')
      setImportReason('')
      await Promise.all([loadEntries(entriesOffset), loadReport()])
    } catch (err) {
      setImportError(err instanceof Error ? err.message : 'Import failed')
    } finally {
      setImporting(false)
    }
  }, [csvText, importReason, entriesOffset, loadEntries, loadReport])

  const tableRows = useMemo(() => {
    if (!report) return []
    return [...report.rows, report.unattributed]
  }, [report])

  const currencies = report?.available_currencies?.length
    ? report.available_currencies
    : [currency || 'INR']
  const minimum = report?.minimum_cohort_size ?? 5
  const cards = report
    ? [
        {
          label: 'Spend',
          value: formatMinorMoney(report.totals.spend_minor, report.currency),
        },
        {
          label: 'Attributed signups',
          value: report.totals.suppressed_cells.includes('attributed_signups')
            ? 'Suppressed'
            : report.totals.attributed_signups == null
              ? '—'
              : formatNumber(report.totals.attributed_signups),
        },
        {
          label: 'Paid conversions',
          value: report.totals.suppressed_cells.includes('paid_conversions')
            ? 'Suppressed'
            : report.totals.paid_conversions == null
              ? '—'
              : formatNumber(report.totals.paid_conversions),
        },
        {
          label: 'Net revenue',
          value: report.totals.suppressed_cells.includes('revenue_minor')
            ? 'Suppressed'
            : formatMinorMoney(report.totals.revenue_minor ?? 0, report.currency),
        },
        {
          label: 'CAC',
          value: report.totals.suppressed_cells.includes('cac_minor')
            ? 'Suppressed'
            : money(report.totals.cac_minor, report.currency),
        },
        {
          label: 'ROAS',
          value: report.totals.suppressed_cells.includes('roas')
            ? 'Suppressed'
            : ratio(report.totals.roas),
        },
        {
          label: 'Payback',
          value: report.totals.suppressed_cells.includes('payback_months')
            ? 'Suppressed'
            : payback(report.totals.payback_months),
        },
      ]
    : []

  return (
    <section className="space-y-4">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-fg">Campaign costs &amp; ROI</h3>
          <p className="mt-1 max-w-4xl text-xs leading-relaxed text-fg-3">
            Paid-media spend from the audited cost ledger joined to consented first-party signup
            attribution. First-touch only; multi-touch is not inferred. Figures are correlational,
            not causal lift, and are reported in one currency at a time with no FX conversion.
            Cohorts below 5 users are suppressed and totals are hidden when any cell is suppressed.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <AdminCohortToggle
            includeInternal={includeInternal}
            onChange={setIncludeInternal}
            cohort={report?.cohort}
          />
          <label className="text-[11px] text-fg-3">
            Currency
            <select
              aria-label="Campaign ROI currency"
              value={currency || report?.currency || 'INR'}
              onChange={(event) => setCurrency(event.target.value)}
              className="ml-1.5 min-h-[34px] rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
            >
              {currencies.map((code) => (
                <option key={code} value={code}>
                  {code}
                </option>
              ))}
            </select>
          </label>
          {report && (
            <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-[10px] font-semibold text-fg-3">
              {report.period.start_date} → {report.period.end_date} UTC
            </span>
          )}
        </div>
      </div>

      {reportError && (
        <div
          role="alert"
          className="rounded-[var(--radius-md)] border border-err/20 bg-err/[0.06] px-4 py-3 text-xs text-err"
        >
          {reportError}
        </div>
      )}
      {reportLoading && !report && (
        <div role="status" className="py-8 text-center text-sm text-fg-3">
          Loading campaign ROI…
        </div>
      )}

      {report && (
        <>
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-7">
            {cards.map((item) => (
              <div
                key={item.label}
                className="rounded-[var(--radius-lg)] border border-line bg-surface p-4"
              >
                <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
                  {item.label}
                </p>
                <p className="mt-2 text-xl font-semibold tracking-tight text-fg">
                  {item.value}
                </p>
              </div>
            ))}
          </div>

          {report.totals.suppressed && (
            <p className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/[0.06] px-4 py-2.5 text-[11px] leading-relaxed text-fg-2">
              Totals for signups, paid conversions, revenue, CAC, ROAS and payback are hidden
              because at least one cohort cell is suppressed; this prevents recovering small
              cohorts by subtraction. Spend remains visible because it is not user-level data.
            </p>
          )}

          <div className="flex flex-wrap gap-x-4 gap-y-1 text-[10px] text-fg-3">
            <span>{report.attribution.label}</span>
            <span>
              Minimum cohort: {minimum} users; 1–4 user cells, complements, and small no-cost
              campaign rows are suppressed.
            </span>
            <span>Spend entries overlapping the range are included in full without proration.</span>
            <span>No FX conversion; taxes, fees and chargebacks are not normalized.</span>
          </div>

          {report.range_overlap.cost_entries_extending_outside_range > 0 && (
            <p
              role="status"
              className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/[0.06] px-4 py-2.5 text-[11px] leading-relaxed text-fg-2"
            >
              {formatNumber(report.range_overlap.cost_entries_extending_outside_range)} cost{' '}
              {report.range_overlap.cost_entries_extending_outside_range === 1
                ? 'entry extends'
                : 'entries extend'}{' '}
              outside this range (
              {formatMinorMoney(
                report.range_overlap.spend_minor_entries_extending_outside_range,
                report.currency,
              )}{' '}
              included in full). Do not difference adjacent range totals to estimate period spend.
            </p>
          )}

          <div className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
            <div className="border-b border-line px-5 py-4">
              <h4 className="text-sm font-semibold text-fg">By campaign</h4>
              <p className="mt-1 max-w-4xl text-xs leading-relaxed text-fg-3">
                First-touch campaign rows. Unattributed signups are shown explicitly and are never
                guessed from source, notes, or other fields.
              </p>
            </div>
            {tableRows.length === 0 ? (
              <p className="px-5 py-8 text-center text-xs text-fg-3">
                No campaign rows in this period. Add or import a cost entry below.
              </p>
            ) : (
              <div className="overflow-x-auto">
                <table className="w-full min-w-[1080px] border-collapse text-xs">
                  <thead>
                    <tr className="border-b border-line bg-surface-2 text-left text-[10px] uppercase tracking-[0.12em] text-fg-3">
                      <th scope="col" className="px-5 py-2.5 font-semibold">Campaign</th>
                      <th scope="col" className="px-3 py-2.5 font-semibold">Attribution</th>
                      <th scope="col" className="px-3 py-2.5 font-semibold">Sources</th>
                      <th scope="col" className="px-3 py-2.5 text-right font-semibold">Spend</th>
                      <th scope="col" className="px-3 py-2.5 text-right font-semibold">Attributed signups</th>
                      <th scope="col" className="px-3 py-2.5 text-right font-semibold">Paid conversions</th>
                      <th scope="col" className="px-3 py-2.5 text-right font-semibold">Net revenue</th>
                      <th scope="col" className="px-3 py-2.5 text-right font-semibold">CAC</th>
                      <th scope="col" className="px-3 py-2.5 text-right font-semibold">ROAS</th>
                      <th scope="col" className="px-5 py-2.5 text-right font-semibold">Payback</th>
                    </tr>
                  </thead>
                  <tbody>
                    {tableRows.map((row) => (
                      <tr
                        key={row.campaign}
                        className={`border-b border-line last:border-0 ${row.is_unattributed ? 'bg-surface-2/40' : ''}`}
                      >
                        <th scope="row" className="max-w-[220px] px-5 py-2.5 text-left">
                          <span className="block truncate font-medium text-fg" title={row.campaign}>
                            {row.is_unattributed ? 'Unattributed (not guessed)' : row.campaign}
                          </span>
                          {row.is_unattributed && (
                            <span className="mt-0.5 block text-[10px] font-normal text-fg-3">
                              No consented first-touch campaign
                            </span>
                          )}
                          {row.cost_period_extends_outside_range && (
                            <span className="mt-0.5 block text-[10px] font-normal text-warn">
                              Cost period extends outside selected range
                            </span>
                          )}
                        </th>
                        <td className="px-3 py-2.5 text-fg-3">
                          {row.is_unattributed ? 'unattributed' : 'first-touch'}
                        </td>
                        <td className="px-3 py-2.5 text-fg-2">
                          {[...row.cost_sources, ...row.acquisition_sources]
                            .filter((value, index, list) => list.indexOf(value) === index)
                            .join(', ') || '—'}
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg-2">
                          <SpendInput value={row.spend_minor} currency={row.currency} />
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg-2">
                          <ReportCell
                            row={row}
                            cell="attributed_signups"
                            value={row.attributed_signups}
                            format={formatNumber}
                            minimum={minimum}
                          />
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg-2">
                          <ReportCell
                            row={row}
                            cell="paid_conversions"
                            value={row.paid_conversions}
                            format={formatNumber}
                            minimum={minimum}
                          />
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg-2">
                          <ReportCell
                            row={row}
                            cell="revenue_minor"
                            value={row.revenue_minor}
                            format={(value) => money(value, row.currency)}
                            minimum={minimum}
                          />
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg-2">
                          <ReportCell
                            row={row}
                            cell="cac_minor"
                            value={row.cac_minor}
                            format={(value) => money(value, row.currency)}
                            minimum={minimum}
                          />
                        </td>
                        <td className="px-3 py-2.5 text-right text-fg-2">
                          <ReportCell
                            row={row}
                            cell="roas"
                            value={row.roas}
                            format={ratio}
                            minimum={minimum}
                          />
                        </td>
                        <td className="px-5 py-2.5 text-right text-fg-2">
                          <ReportCell
                            row={row}
                            cell="payback_months"
                            value={row.payback_months}
                            format={payback}
                            minimum={minimum}
                          />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            {(report.suppressed.campaigns > 0 || report.suppressed.unattributed > 0) && (
              <p className="border-t border-line px-5 py-2.5 text-[10px] text-fg-3">
                {formatNumber(report.suppressed.total)} cohort(s) are suppressed or hidden
                (minimum {minimum} users).
              </p>
            )}
          </div>

          <details className="rounded-[var(--radius-lg)] border border-line bg-surface px-5 py-3 text-xs text-fg-3">
            <summary className="cursor-pointer font-medium text-fg-2">
              Definitions and caveats
            </summary>
            <ul className="mt-2 list-disc space-y-1.5 pl-5">
              {report.caveats.map((caveat) => (
                <li key={caveat}>{caveat}</li>
              ))}
            </ul>
            <dl className="mt-3 grid gap-1.5 sm:grid-cols-2">
              {Object.entries(report.definitions).map(([key, value]) => (
                <div key={key}>
                  <dt className="font-semibold text-fg-2">{key}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          </details>
        </>
      )}

      <div className="rounded-[var(--radius-lg)] border border-line bg-surface">
        <div className="border-b border-line px-5 py-4">
          <h4 className="text-sm font-semibold text-fg">Campaign cost entries</h4>
          <p className="mt-1 max-w-4xl text-xs leading-relaxed text-fg-3">
            Manual entry and bounded import for paid-media spend. Amounts are integer minor units
            (for example paise or cents) in the selected currency; no FX conversion or tax
            normalization is applied. Every correction and deletion requires a reason and is
            recorded in the admin audit log. Duplicate campaign/source/period/currency entries are
            rejected with a conflict; correct the existing row instead.
          </p>
        </div>

        <div className="grid gap-4 p-5 xl:grid-cols-2">
          <div className="space-y-3">
            <h5 className="text-xs font-semibold uppercase tracking-[0.12em] text-fg-3">
              {editingId ? 'Correct cost entry' : 'Add cost entry'}
            </h5>
            <div className="grid gap-3 sm:grid-cols-2">
              <label className="text-[11px] text-fg-3">
                Campaign slug (utm_campaign)
                <input
                  ref={campaignInputRef}
                  aria-label="Campaign slug"
                  value={campaign}
                  onChange={(event) => setCampaign(event.target.value)}
                  placeholder="launch-2026"
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-[11px] text-fg-3">
                Source (optional)
                <input
                  aria-label="Campaign source"
                  value={source}
                  onChange={(event) => setSource(event.target.value)}
                  placeholder="google"
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-[11px] text-fg-3">
                Period start (UTC)
                <input
                  aria-label="Cost period start"
                  type="date"
                  value={periodStart}
                  onChange={(event) => setPeriodStart(event.target.value)}
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-[11px] text-fg-3">
                Period end (UTC, inclusive)
                <input
                  aria-label="Cost period end"
                  type="date"
                  value={periodEnd}
                  onChange={(event) => setPeriodEnd(event.target.value)}
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-[11px] text-fg-3">
                Spend (minor units)
                <input
                  aria-label="Campaign spend minor units"
                  inputMode="numeric"
                  value={spendMinor}
                  onChange={(event) => setSpendMinor(event.target.value)}
                  placeholder="500000 = 5000.00 INR; JPY has 0 decimals, KWD/BHD 3"
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
              </label>
              <label className="text-[11px] text-fg-3">
                Currency (ISO-4217, e.g. INR, USD, JPY, KWD)
                <input
                  aria-label="Cost currency"
                  value={spendCurrency}
                  onChange={(event) => setSpendCurrency(event.target.value)}
                  maxLength={3}
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs uppercase text-fg"
                />
              </label>
              <label className="text-[11px] text-fg-3 sm:col-span-2">
                Notes (bounded, optional; no PII)
                <input
                  aria-label="Cost notes"
                  aria-describedby="cost-notes-pii-hint"
                  value={notes}
                  onChange={(event) => setNotes(event.target.value)}
                  maxLength={500}
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
                <span id="cost-notes-pii-hint" className="mt-1 block text-[10px] leading-relaxed text-fg-3">
                  Do not include personal data (names, emails, phone numbers, IP addresses, or
                  tokens). Notes are visible to admins and recorded in the audit log.
                </span>
              </label>
              <label className="text-[11px] text-fg-3 sm:col-span-2">
                {editingId ? 'Correction reason (required)' : 'Reason (optional for new entry)'}
                <input
                  aria-label="Cost reason"
                  value={reason}
                  onChange={(event) => setReason(event.target.value)}
                  maxLength={500}
                  className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
                />
              </label>
            </div>
            {formError && (
              <div role="alert" className="rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err">
                {formError}
              </div>
            )}
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={() => void submitForm()}
                disabled={saving}
                className="rounded border border-line bg-accent-soft px-3 py-1.5 text-xs font-medium text-accent-strong disabled:opacity-40"
              >
                {saving ? 'Saving…' : editingId ? 'Save correction' : 'Add cost entry'}
              </button>
              {editingId && (
                <button
                  type="button"
                  onClick={resetForm}
                  className="rounded border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
                >
                  Cancel edit
                </button>
              )}
              {notice && (
                <span role="status" aria-live="polite" className="text-[11px] text-fg-3">
                  {notice}
                </span>
              )}
            </div>
          </div>

          <div className="space-y-3">
            <h5 className="text-xs font-semibold uppercase tracking-[0.12em] text-fg-3">
              Import costs (CSV, max 100 rows)
            </h5>
            <p className="text-[11px] leading-relaxed text-fg-3">
              One row per line: campaign,source,period_start,period_end,spend_minor,currency,notes.
              Quotes are allowed around notes containing commas. The import is all-or-nothing,
              bounded to 100 rows, and rejects duplicate campaign/source/period/currency rows
              (including replays of a previous import). Notes must not contain personal data.
            </p>
            <textarea
              aria-label="Cost import CSV"
              value={csvText}
              onChange={(event) => setCsvText(event.target.value)}
              rows={6}
              placeholder="launch-2026,google,2026-12-01,2026-12-07,500000,INR,search invoice"
              className="w-full rounded border border-line bg-bg px-3 py-2 font-mono text-[11px] text-fg"
            />
            <label className="block text-[11px] text-fg-3">
              Import reason (optional)
              <input
                aria-label="Import reason"
                value={importReason}
                onChange={(event) => setImportReason(event.target.value)}
                maxLength={500}
                className="mt-1 min-h-[36px] w-full rounded border border-line bg-bg px-3 py-1.5 text-xs text-fg"
              />
            </label>
            {importError && (
              <div role="alert" className="rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err">
                {importError}
              </div>
            )}
            {importNotice && (
              <div role="status" aria-live="polite" className="text-[11px] text-fg-3">
                {importNotice}
              </div>
            )}
            <button
              type="button"
              onClick={() => void runImport()}
              disabled={importing || !csvText.trim()}
              className="rounded border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
            >
              {importing ? 'Importing…' : 'Import costs'}
            </button>
          </div>
        </div>

        {entriesError && (
          <div role="alert" className="mx-5 mb-3 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err">
            {entriesError}
          </div>
        )}
        {entries.length === 0 ? (
          <p className="border-t border-line px-5 py-6 text-center text-xs text-fg-3">
            {entriesTotal > 0 ? 'No cost entries on this page.' : 'No cost entries yet.'}
          </p>
        ) : (
          <div className="overflow-x-auto border-t border-line">
            <table className="w-full min-w-[900px] border-collapse text-xs">
              <thead>
                <tr className="border-b border-line bg-surface-2 text-left text-[10px] uppercase tracking-[0.12em] text-fg-3">
                  <th scope="col" className="px-4 py-2.5 font-semibold">Period</th>
                  <th scope="col" className="px-4 py-2.5 font-semibold">Campaign</th>
                  <th scope="col" className="px-4 py-2.5 font-semibold">Source</th>
                  <th scope="col" className="px-4 py-2.5 text-right font-semibold">Spend</th>
                  <th scope="col" className="px-4 py-2.5 font-semibold">Currency</th>
                  <th scope="col" className="px-4 py-2.5 font-semibold">Notes</th>
                  <th scope="col" className="px-4 py-2.5 font-semibold">Updated</th>
                  <th scope="col" className="px-4 py-2.5 text-right font-semibold">Actions</th>
                </tr>
              </thead>
              <tbody>
                {entries.map((entry) => (
                  <CostRow
                    key={entry.id}
                    entry={entry}
                    onEdit={beginEdit}
                    onDelete={(item) => void deleteEntry(item)}
                  />
                ))}
              </tbody>
            </table>
          </div>
        )}
        {entriesTotal > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-3 border-t border-line px-5 py-3 text-[11px] text-fg-3">
            <p role="status" aria-live="polite">
              Showing {formatNumber(entriesOffset + 1)}–
              {formatNumber(Math.min(entriesOffset + entries.length, entriesTotal))} of{' '}
              {formatNumber(entriesTotal)} cost {entriesTotal === 1 ? 'entry' : 'entries'}
            </p>
            {entriesTotal > ENTRIES_PAGE_SIZE && (
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  aria-label="Previous cost entries page"
                  disabled={entriesOffset === 0}
                  onClick={() => void loadEntries(Math.max(0, entriesOffset - ENTRIES_PAGE_SIZE))}
                  className="rounded border border-line px-2.5 py-1 text-[11px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                >
                  Previous
                </button>
                <span>
                  Page {Math.floor(entriesOffset / ENTRIES_PAGE_SIZE) + 1} of{' '}
                  {Math.max(1, Math.ceil(entriesTotal / ENTRIES_PAGE_SIZE))}
                </span>
                <button
                  type="button"
                  aria-label="Next cost entries page"
                  disabled={entriesOffset + ENTRIES_PAGE_SIZE >= entriesTotal}
                  onClick={() => void loadEntries(entriesOffset + ENTRIES_PAGE_SIZE)}
                  className="rounded border border-line px-2.5 py-1 text-[11px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
                >
                  Next
                </button>
              </div>
            )}
          </div>
        )}
      </div>
    </section>
  )
}
