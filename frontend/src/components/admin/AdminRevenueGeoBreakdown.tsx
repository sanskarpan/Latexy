'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminRevenueGeoBreakdown,
  type AdminRevenueGeoSlice,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from './AdminCohortControl'
import { formatMoney, formatNumber } from './admin-format'

type AppliedFilters = {
  currency: string
  country: string
  paymentMethod: string
}

const METHOD_OPTIONS = [
  { value: '', label: 'All methods' },
  { value: 'CARD', label: 'Card' },
  { value: 'UPI', label: 'UPI' },
  { value: 'NETBANKING', label: 'Net banking' },
  { value: 'WALLET', label: 'Wallet' },
  { value: 'BANK_TRANSFER', label: 'Bank transfer' },
  { value: 'OTHER', label: 'Other' },
  { value: 'UNKNOWN', label: 'Unknown' },
] as const

function countryLabel(row: AdminRevenueGeoSlice): string {
  if (row.country === 'unknown') return 'Unknown country'
  return row.country_label ?? row.country ?? 'Unknown country'
}

function methodLabel(row: AdminRevenueGeoSlice): string {
  return row.payment_method_label ?? row.payment_method ?? 'Unknown'
}

function currencyMinorFactor(currency?: string): number {
  if (!currency || !/^[A-Za-z]{3}$/.test(currency)) return 100
  try {
    const digits = new Intl.NumberFormat('en', {
      style: 'currency',
      currency: currency.toUpperCase(),
    }).resolvedOptions().maximumFractionDigits
    return 10 ** (digits ?? 2)
  } catch {
    return 100
  }
}

function majorText(
  value: number | null | undefined,
  currency?: string,
  formatter: (major: number, currency?: string) => string = formatMoney,
): string {
  if (value == null) return 'Suppressed'
  if (!currency) return formatNumber(value)
  return formatter(value / currencyMinorFactor(currency), currency)
}

function minorText(value: number | null | undefined, currency?: string): string {
  if (value == null) return 'Suppressed'
  if (currency) return `${majorText(value, currency)} (${formatNumber(value)} minor)`
  return formatNumber(value)
}

function countText(value: number | null | undefined): string {
  return value == null ? 'Suppressed' : formatNumber(value)
}

function BreakdownTable({
  title,
  description,
  rows,
  dimension,
}: {
  title: string
  description: string
  rows: AdminRevenueGeoSlice[]
  dimension: 'country' | 'method'
}) {
  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="border-b border-line px-5 py-4">
        <h4 className="text-sm font-semibold text-fg">{title}</h4>
        <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">{description}</p>
      </div>
      {rows.length === 0 ? (
        <p className="px-5 py-8 text-center text-sm text-fg-3">
          No revenue rows match these filters in the selected period.
        </p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[820px] border-collapse text-sm">
            <caption className="sr-only">{title}</caption>
            <thead>
              <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                <th scope="col" className="px-4 py-2.5 text-left font-semibold">
                  {dimension === 'country' ? 'Country' : 'Payment method'}
                </th>
                <th scope="col" className="px-4 py-2.5 text-left font-semibold">
                  Currency
                </th>
                <th scope="col" className="px-4 py-2.5 text-right font-semibold">
                  Gross
                </th>
                <th scope="col" className="px-4 py-2.5 text-right font-semibold">
                  Refunds
                </th>
                <th scope="col" className="px-4 py-2.5 text-right font-semibold">
                  Net
                </th>
                <th scope="col" className="px-4 py-2.5 text-right font-semibold">
                  Payments
                </th>
                <th scope="col" className="px-4 py-2.5 text-right font-semibold">
                  Distinct payers
                </th>
              </tr>
            </thead>
            <tbody>
              {rows.map(row => {
                const label =
                  dimension === 'country' ? countryLabel(row) : methodLabel(row)
                const key = `${row.currency}-${row.country ?? row.payment_method ?? label}`
                return (
                  <tr key={key} className="border-t border-line">
                    <td className="px-4 py-2.5 text-xs font-semibold text-fg">
                      {label}
                      {row.suppressed && (
                        <span className="ml-2 text-[10px] font-normal text-fg-3">
                          Suppressed (&lt;5 distinct payers)
                        </span>
                      )}
                    </td>
                    <td className="px-4 py-2.5 font-mono text-xs text-fg-2">
                      {row.currency}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs text-fg">
                      {minorText(row.gross_minor, row.currency)}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs text-fg-2">
                      {minorText(row.refunds_minor, row.currency)}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs font-semibold text-fg">
                      {minorText(row.net_minor, row.currency)}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs text-fg-3">
                      {countText(row.payments_count)}
                    </td>
                    <td className="px-4 py-2.5 text-right text-xs text-fg-3">
                      {countText(row.distinct_payers)}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

export default function AdminRevenueGeoBreakdown({
  days,
  start,
  end,
  refreshKey = 0,
}: {
  days: number
  start?: string
  end?: string
  refreshKey?: number
}) {
  const [draft, setDraft] = useState<AppliedFilters>({
    currency: '',
    country: '',
    paymentMethod: '',
  })
  const [applied, setApplied] = useState<AppliedFilters>({
    currency: '',
    country: '',
    paymentMethod: '',
  })
  const [data, setData] = useState<AdminRevenueGeoBreakdown | null>(null)
  const [loading, setLoading] = useState(true)
  const [downloading, setDownloading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
  const generation = useRef(0)

  const load = useCallback(async () => {
    const current = ++generation.current
    void refreshKey
    setLoading(true)
    setError(null)
    try {
      const next = await apiClient.getAdminRevenueGeoBreakdown({
        days,
        start,
        end,
        currency: applied.currency.trim().toUpperCase() || undefined,
        country: applied.country.trim() || undefined,
        payment_method: applied.paymentMethod || undefined,
        include_internal: includeInternal,
      })
      if (generation.current === current) setData(next)
    } catch (err) {
      if (generation.current === current) {
        setError(
          err instanceof Error ? err.message : 'Failed to load revenue geography breakdown',
        )
      }
    } finally {
      if (generation.current === current) setLoading(false)
    }
  }, [applied, days, end, includeInternal, refreshKey, start])

  useEffect(() => {
    void load()
  }, [load])

  const downloadCsv = useCallback(async () => {
    setDownloading(true)
    setError(null)
    try {
      const blob = await apiClient.downloadAdminRevenueGeoBreakdownCsv({
        days,
        start,
        end,
        currency: applied.currency.trim().toUpperCase() || undefined,
        country: applied.country.trim() || undefined,
        payment_method: applied.paymentMethod || undefined,
        include_internal: includeInternal,
      })
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `revenue-breakdown-${String(data?.period_start ?? 'start').slice(0, 10)}-${String(data?.period_end ?? 'end').slice(0, 10)}.csv`
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      URL.revokeObjectURL(url)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to export revenue CSV')
    } finally {
      setDownloading(false)
    }
  }, [applied, data, days, end, includeInternal, start])

  const reconciliation = data?.reconciliation
  const badgeTone =
    reconciliation?.dimension_filtered
      ? 'border-line bg-surface-2 text-fg-2'
      : reconciliation?.balanced
        ? 'border-ok/30 bg-ok/10 text-ok'
        : 'border-err/30 bg-err/10 text-err'
  const badgeLabel = reconciliation?.dimension_filtered
    ? 'Filtered view'
    : reconciliation?.balanced
      ? 'Reconciled'
      : 'Needs review'

  return (
    <section
      className="space-y-4 rounded-[var(--radius-lg)] border border-line bg-surface p-5"
      aria-labelledby="admin-revenue-geo-heading"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id="admin-revenue-geo-heading" className="text-sm font-semibold text-fg">
            Revenue by country, currency &amp; payment method
          </h3>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Aggregate-only provider revenue split by billing country, currency and normalized
            payment method. Currencies are never summed or converted; legacy payments without a
            billing country appear explicitly as Unknown country. Rows with fewer than five
            distinct paying users are suppressed with residual totals kept per currency.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <span
            className={`inline-flex rounded-full border px-2.5 py-0.5 text-[10px] font-semibold uppercase tracking-wide ${badgeTone}`}
          >
            {reconciliation ? badgeLabel : 'Loading'}
          </span>
          <button
            type="button"
            onClick={() => void downloadCsv()}
            disabled={downloading || loading}
            className="rounded border border-line bg-surface-2 px-3 py-1.5 text-xs font-medium text-fg-2 hover:text-fg disabled:opacity-50"
          >
            {downloading ? 'Preparing CSV…' : 'Export CSV'}
          </button>
        </div>
      </div>

      <form
        className="flex flex-wrap items-end gap-2 rounded-[var(--radius-md)] border border-line bg-bg/40 p-3"
        onSubmit={event => {
          event.preventDefault()
          setApplied(draft)
        }}
      >
        <label className="flex flex-col gap-1 text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Currency
          <input
            type="text"
            value={draft.currency}
            maxLength={3}
            aria-label="Currency filter"
            placeholder="All"
            onChange={event =>
              setDraft({
                ...draft,
                currency: event.target.value.replace(/[^a-zA-Z]/g, '').toUpperCase(),
              })
            }
            className="min-h-[34px] w-20 rounded-md border border-line bg-surface px-2 py-1 font-mono text-xs text-fg"
          />
        </label>
        <label className="flex flex-col gap-1 text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Country
          <input
            type="text"
            value={draft.country}
            maxLength={16}
            aria-label="Country filter"
            placeholder="US, IN, or unknown"
            onChange={event => setDraft({ ...draft, country: event.target.value })}
            className="min-h-[34px] w-40 rounded-md border border-line bg-surface px-2 py-1 text-xs text-fg"
          />
        </label>
        <label className="flex flex-col gap-1 text-[10px] font-semibold uppercase tracking-wide text-fg-3">
          Payment method
          <select
            value={draft.paymentMethod}
            aria-label="Payment method filter"
            onChange={event => setDraft({ ...draft, paymentMethod: event.target.value })}
            className="min-h-[34px] rounded-md border border-line bg-surface px-2 py-1 text-xs text-fg"
          >
            {METHOD_OPTIONS.map(option => (
              <option key={option.value} value={option.value}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        <div className="flex gap-2">
          <button
            type="submit"
            className="min-h-[34px] rounded-md border border-line bg-surface-2 px-3 py-1.5 text-xs font-medium text-fg-2 hover:text-fg"
          >
            Apply filters
          </button>
          <button
            type="button"
            onClick={() => {
              const cleared = { currency: '', country: '', paymentMethod: '' }
              setDraft(cleared)
              setApplied(cleared)
            }}
            className="min-h-[34px] rounded-md border border-line px-3 py-1.5 text-xs font-medium text-fg-3 hover:text-fg"
          >
            Clear
          </button>
        </div>
        <AdminCohortToggle
          includeInternal={includeInternal}
          onChange={setIncludeInternal}
          className="ml-auto"
        />
      </form>

      {error && (
        <div
          role="alert"
          className="rounded-[var(--radius-md)] border border-err/20 bg-err/[0.06] px-4 py-3 text-xs text-err"
        >
          {error}
        </div>
      )}

      {data?.suppressed && (
        <div className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-4 py-3 text-xs leading-relaxed text-warn">
          {formatNumber(data.suppression.suppressed_rows)} row(s) suppressed because they have
          fewer than {data.minimum_cohort} distinct paying users. Filtered totals below the cohort
          floor and any residual/subtotal that would isolate a small cohort are withheld; unfiltered
          currency totals reconcile with the billing summary.
        </div>
      )}

      {loading && !data ? (
        <div className="space-y-2">
          {Array.from({ length: 3 }).map((_, index) => (
            <div key={index} className="h-16 animate-pulse rounded-md bg-surface-2" />
          ))}
        </div>
      ) : !data ? (
        <p className="py-8 text-center text-sm text-fg-3">No revenue breakdown loaded.</p>
      ) : (
        <>
          {(data.by_currency.length === 0 || data.reconciliation.dimension_filtered || !data.reconciliation.balanced) && (
            <div className="rounded-[var(--radius-md)] border border-line bg-bg/40 px-4 py-3 text-[11px] leading-relaxed text-fg-2">
              {data.by_currency.length === 0
                ? 'No settled payments or succeeded refunds match these filters in the selected period.'
                : data.reconciliation.basis}
            </div>
          )}

          <div className="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
            {data.by_currency.map(item => (
              <article
                key={item.currency}
                className="rounded-[var(--radius-md)] border border-line bg-bg/40 p-4"
              >
                <div className="flex items-center justify-between gap-2">
                  <h4 className="font-mono text-sm font-semibold text-fg">{item.currency}</h4>
                  <span className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">
                    Net {majorText(item.net_minor, item.currency)}
                  </span>
                </div>
                {item.totals_suppressed ? (
                  <p className="mt-3 rounded border border-dashed border-line px-3 py-3 text-[11px] leading-relaxed text-fg-3">
                    Filtered cohort has fewer than {data.minimum_cohort} distinct paying users;
                    currency totals and reconciliation values are withheld.
                  </p>
                ) : (
                  <>
                    <dl className="mt-3 grid grid-cols-3 gap-2 text-[11px]">
                      <div>
                        <dt className="text-fg-3">Gross</dt>
                        <dd className="mt-0.5 font-semibold text-fg">
                          {majorText(item.gross_minor, item.currency)}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-fg-3">Refunds</dt>
                        <dd className="mt-0.5 font-semibold text-fg-2">
                          {majorText(item.refunds_minor, item.currency)}
                        </dd>
                      </div>
                      <div>
                        <dt className="text-fg-3">Payments</dt>
                        <dd className="mt-0.5 font-semibold text-fg-2">
                          {countText(item.payments_count)}
                        </dd>
                      </div>
                    </dl>
                    <p className="mt-3 text-[10px] leading-relaxed text-fg-3">
                      Exact totals: {countText(item.gross_minor)} gross,{' '}
                      {countText(item.refunds_minor)} refunds, {countText(item.net_minor)} net
                      minor units.
                    </p>
                    {item.suppressed_rows > 0 && (
                      <p className="mt-2 text-[10px] leading-relaxed text-warn">
                        {formatNumber(item.suppressed_rows)} suppressed row(s):{' '}
                        {item.residual_suppressed || item.suppressed_net_minor == null
                          ? 'residual withheld to protect the small cohort.'
                          : `residual ${formatNumber(item.suppressed_net_minor)} net minor units is included above.`}
                      </p>
                    )}
                  </>
                )}
              </article>
            ))}
          </div>

          {reconciliation && reconciliation.currencies.length > 0 && (
            <div className="rounded-[var(--radius-md)] border border-line bg-bg/40 px-4 py-3 text-[11px] leading-relaxed text-fg-2">
              <p className="font-semibold text-fg">Summary reconciliation</p>
              <ul className="mt-1 space-y-1">
                {reconciliation.currencies.map(item => (
                  <li key={item.currency}>
                    {item.currency}:{' '}
                    {item.suppressed
                      ? 'totals withheld for filtered cohort below the cohort floor'
                      : item.summary_supported
                        ? item.matched
                          ? `Reconciled (difference ${formatNumber(item.net_difference_minor ?? 0)} minor units)`
                          : `Needs review (difference ${formatNumber(item.net_difference_minor ?? 0)} minor units)`
                        : 'summary comparison skipped for dimension-filtered view'}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="grid gap-4 xl:grid-cols-2">
            <BreakdownTable
              title="Revenue by country"
              description="Provider billing country only. Unknown country groups legacy and missing billing-country payments; it is always shown as its own row."
              rows={data.by_country}
              dimension="country"
            />
            <BreakdownTable
              title="Revenue by payment method"
              description="Payment methods are normalized to a fixed allowlist; raw provider labels are never returned."
              rows={data.by_payment_method}
              dimension="method"
            />
          </div>

          <div className="rounded-[var(--radius-md)] border border-line bg-bg/40 px-4 py-3">
            <h4 className="text-xs font-semibold text-fg">Caveats</h4>
            <ul className="mt-2 list-disc space-y-1 pl-4 text-[11px] leading-relaxed text-fg-3">
              {data.caveats.map(caveat => (
                <li key={caveat}>{caveat}</li>
              ))}
            </ul>
            <p className="mt-2 text-[10px] text-fg-3">
              Generated {data.generated_at} · period {data.period_start} to {data.period_end} ·{' '}
              {formatNumber(data.filters.days)} day(s)
            </p>
          </div>
        </>
      )}
    </section>
  )
}
