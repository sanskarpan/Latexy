'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import {
  apiClient,
  type AdminLocalizationAnalyticsResponse,
  type AdminLocalizationLocaleRow,
} from '@/lib/api-client'
import { AdminCohortToggle, useAdminCohortFilter } from './AdminCohortControl'
import { formatDateTime, formatNumber } from './admin-format'

function Hidden({ label = 'hidden (<5)' }: { label?: string }) {
  return <span className="text-fg-3">— {label}</span>
}

function Count({
  value,
  suppressed,
  hiddenLabel,
}: {
  value: number | null | undefined
  suppressed?: boolean
  hiddenLabel?: string
}) {
  if (value == null) {
    return <Hidden label={suppressed ? 'hidden (<5)' : hiddenLabel ?? 'not available'} />
  }
  return <>{formatNumber(value)}</>
}

function formatSwitchesPer100(value: number | null | undefined): string {
  return value == null || !Number.isFinite(value) ? '—' : value.toFixed(1)
}

function Metric({
  label,
  value,
  detail,
}: {
  label: string
  value: string
  detail?: string
}) {
  return (
    <div className="rounded-[var(--radius-md)] border border-line bg-surface-2/40 px-3 py-2.5">
      <p className="text-[10px] font-semibold uppercase tracking-[0.16em] text-fg-3">{label}</p>
      <p className="mt-1 text-xl font-semibold text-fg">{value}</p>
      {detail && <p className="mt-0.5 text-[10px] leading-relaxed text-fg-3">{detail}</p>}
    </div>
  )
}

function SummaryValue({ value, suppressed }: { value: number | null; suppressed?: boolean }) {
  return value == null ? `Hidden (<5)` : formatNumber(value)
}

function LocaleTable({ rows }: { rows: AdminLocalizationLocaleRow[] }) {
  return (
    <div className="mt-3 overflow-x-auto rounded-md border border-line">
      <table className="w-full min-w-[920px] border-collapse text-xs">
        <caption className="sr-only">
          Active users, events, switch rate and translation errors by UI locale
        </caption>
        <thead>
          <tr className="border-b border-line bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
            <th scope="col" className="px-3 py-2 text-left font-semibold">Locale</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Active users</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Page views</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Feature events</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Switches</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Switches / 100 users</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">Missing keys</th>
            <th scope="col" className="px-3 py-2 text-right font-semibold">English fallbacks</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={row.locale} className="border-t border-line">
              <td className="px-3 py-1.5">
                <span className="font-medium text-fg">{row.label}</span>
                <span className="ml-1.5 font-mono text-[10px] text-fg-3">{row.locale}</span>
                {row.suppressed && (
                  <span className="ml-1.5 rounded-full border border-line px-1.5 py-0.5 text-[9px] font-semibold text-fg-3">
                    thin / suppressed
                  </span>
                )}
              </td>
              <td className="px-3 py-1.5 text-right text-fg">
                <Count
                  value={row.active_users}
                  suppressed={row.suppressed_cells.includes('active_users')}
                />
              </td>
              <td className="px-3 py-1.5 text-right text-fg-2">
                <Count
                  value={row.page_views}
                  suppressed={row.suppressed_cells.includes('page_views')}
                />
              </td>
              <td className="px-3 py-1.5 text-right text-fg-2">
                <Count
                  value={row.feature_events}
                  suppressed={row.suppressed_cells.includes('feature_events')}
                />
              </td>
              <td className="px-3 py-1.5 text-right text-fg-2">
                <Count
                  value={row.locale_switches}
                  suppressed={row.suppressed_cells.includes('locale_switches')}
                />
              </td>
              <td className="px-3 py-1.5 text-right font-semibold text-fg">
                {row.switches_per_100_active_users == null ? (
                  <Hidden
                    label={
                      row.suppressed_cells.includes('switches_per_100_active_users')
                        ? 'hidden (<5)'
                        : 'no activity'
                    }
                  />
                ) : (
                  formatSwitchesPer100(row.switches_per_100_active_users)
                )}
              </td>
              <td className="px-3 py-1.5 text-right text-fg-2">
                <Count
                  value={row.missing_keys}
                  suppressed={row.suppressed_cells.includes('missing_keys')}
                />
              </td>
              <td className="px-3 py-1.5 text-right text-fg-2">
                <Count
                  value={row.fallback_en}
                  suppressed={row.suppressed_cells.includes('fallback_en')}
                />
              </td>
            </tr>
          ))}
          {rows.length === 0 && (
            <tr>
              <td colSpan={8} className="px-3 py-5 text-center text-fg-3">
                No supported UI locale activity in this period.
              </td>
            </tr>
          )}
        </tbody>
      </table>
    </div>
  )
}

export default function AdminLocalization({ days }: { days: number }) {
  const [data, setData] = useState<AdminLocalizationAnalyticsResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const { includeInternal, setIncludeInternal } = useAdminCohortFilter()
  const generation = useRef(0)

  const load = useCallback(async () => {
    const current = ++generation.current
    setLoading(true)
    setError(null)
    try {
      const next = await apiClient.getAdminAnalyticsLocalization({
        days,
        include_internal: includeInternal,
      })
      if (generation.current === current) setData(next)
    } catch (err) {
      if (generation.current === current) {
        setError(err instanceof Error ? err.message : 'Failed to load localization analytics')
      }
    } finally {
      if (generation.current === current) setLoading(false)
    }
  }, [days, includeInternal])

  useEffect(() => {
    void load()
    return () => {
      generation.current += 1
    }
  }, [load])

  const summary = data?.summary

  return (
    <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="border-b border-line px-5 py-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h3 className="text-sm font-semibold text-fg">UI localization usage and error coverage</h3>
            <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
              Active users by explicit UI locale, locale switch rate, missing-key
              and English-fallback errors, and translation coverage gaps. Only the
              UI locale enum and allowlisted message-key IDs are stored; no
              translated text, interpolation values, document content, or
              free-form metadata is available here. Counts of 1-4 are suppressed
              and locale cohorts below {data?.minimum_cohort_size ?? 5} active
              users are hidden.
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <AdminCohortToggle
              includeInternal={includeInternal}
              onChange={setIncludeInternal}
              cohort={data?.cohort}
            />
            <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-[10px] font-semibold text-fg-3">
              {loading ? 'Loading…' : data ? `${data.days} days · UTC` : '—'}
            </span>
            <button
              type="button"
              onClick={() => void load()}
              disabled={loading}
              className="rounded border border-line px-2.5 py-1 text-[10px] font-medium text-fg-2 hover:bg-surface-2 disabled:opacity-40"
            >
              Refresh
            </button>
          </div>
        </div>
      </div>

      {error && (
        <p
          role="alert"
          className="mx-5 mt-4 rounded border border-err/20 bg-err/[0.06] px-3 py-2 text-xs text-err"
        >
          {error}
        </p>
      )}

      {data && summary ? (
        <div className="space-y-5 px-5 py-4">
          <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
            <Metric
              label="Active users"
              value={summary.active_users == null ? 'Hidden (<5)' : formatNumber(summary.active_users)}
              detail="distinct users with a locale-tagged pageview or feature event"
            />
            <Metric
              label="Page / feature events"
              value={
                summary.page_views == null && summary.feature_events == null
                  ? 'Hidden (<5)'
                  : `${summary.page_views == null ? '—' : formatNumber(summary.page_views)} / ${summary.feature_events == null ? '—' : formatNumber(summary.feature_events)}`
              }
              detail="first-party page-view / feature-usage rows carrying ui_locale"
            />
            <Metric
              label="Locale switches"
              value={SummaryValue({ value: summary.locale_switches })}
              detail="consent-gated switch events targeting a locale"
            />
            <Metric
              label="Missing / fallback errors"
              value={
                summary.missing_keys == null && summary.fallback_en == null
                  ? 'Hidden (<5)'
                  : `${summary.missing_keys == null ? '—' : formatNumber(summary.missing_keys)} / ${summary.fallback_en == null ? '—' : formatNumber(summary.fallback_en)}`
              }
              detail="missing keys / English fallbacks"
            />
          </div>

          <div>
            <h4 className="text-xs font-semibold text-fg">Activity and errors by UI locale</h4>
            <p className="mt-1 text-[10px] leading-relaxed text-fg-3">
              Locale is the visitor&apos;s explicit UI language choice; no language
              is inferred from content, name, email, location, or document
              language. A thin or suppressed locale hides counts below the
              {` ${data.minimum_cohort_size}-user `}minimum cohort size.
            </p>
            <LocaleTable rows={data.by_locale} />
          </div>

          <div>
            <h4 className="text-xs font-semibold text-fg">Switches per 100 active users by target locale</h4>
            <p className="mt-1 text-[10px] leading-relaxed text-fg-3">
              Switch events targeting a locale per 100 active users in that
              locale, not a percentage of users: values above 100 mean visitors
              switched more than once on average. Withheld when the denominator or
              switch event count is below {data.minimum_cohort_size}.
            </p>
            <div className="mt-3 overflow-x-auto rounded-md border border-line">
              <table className="w-full min-w-[520px] border-collapse text-xs">
                <thead>
                  <tr className="border-b border-line bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                    <th scope="col" className="px-3 py-2 text-left font-semibold">Target locale</th>
                    <th scope="col" className="px-3 py-2 text-right font-semibold">Active users</th>
                    <th scope="col" className="px-3 py-2 text-right font-semibold">Switches</th>
                    <th scope="col" className="px-3 py-2 text-right font-semibold">Switches / 100 users</th>
                  </tr>
                </thead>
                <tbody>
                  {data.locale_switch_rate.map((row) => (
                    <tr key={row.locale} className="border-t border-line">
                      <td className="px-3 py-1.5">
                        <span className="font-medium text-fg">{row.label}</span>
                        <span className="ml-1.5 font-mono text-[10px] text-fg-3">{row.locale}</span>
                      </td>
                      <td className="px-3 py-1.5 text-right text-fg-2">
                        <Count
                          value={row.active_users}
                          suppressed={row.suppressed_cells.includes('active_users')}
                        />
                      </td>
                      <td className="px-3 py-1.5 text-right text-fg-2">
                        <Count
                          value={row.locale_switches}
                          suppressed={row.suppressed_cells.includes('locale_switches')}
                        />
                      </td>
                      <td className="px-3 py-1.5 text-right font-semibold text-fg">
                        {row.switches_per_100_active_users == null ? (
                          <Hidden
                            label={
                              row.suppressed_cells.includes('switches_per_100_active_users')
                                ? 'suppressed (<5)'
                                : 'no activity'
                            }
                          />
                        ) : (
                          formatSwitchesPer100(row.switches_per_100_active_users)
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div>
            <h4 className="text-xs font-semibold text-fg">Translation coverage gaps</h4>
            <p className="mt-1 text-[10px] leading-relaxed text-fg-3">
              Missing-key references and English fallbacks grouped by locale and
              allowlisted message-key ID. Message keys are identifiers only; no
              translated text or interpolation content is stored or shown.
            </p>
            <div className="mt-3 overflow-x-auto rounded-md border border-line">
              <table className="w-full min-w-[620px] border-collapse text-xs">
                <caption className="sr-only">
                  Localization coverage gaps by locale and message key
                </caption>
                <thead>
                  <tr className="border-b border-line bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                    <th scope="col" className="px-3 py-2 text-left font-semibold">Locale</th>
                    <th scope="col" className="px-3 py-2 text-left font-semibold">Message key</th>
                    <th scope="col" className="px-3 py-2 text-right font-semibold">Missing key</th>
                    <th scope="col" className="px-3 py-2 text-right font-semibold">English fallback</th>
                    <th scope="col" className="px-3 py-2 text-right font-semibold">Total</th>
                  </tr>
                </thead>
                <tbody>
                  {data.coverage_gaps.map((row) => (
                    <tr key={`${row.locale}:${row.message_key}`} className="border-t border-line">
                      <td className="px-3 py-1.5 font-medium text-fg">{row.label}</td>
                      <td className="px-3 py-1.5 font-mono text-[10px] text-fg-2">
                        {row.message_key}
                      </td>
                      <td className="px-3 py-1.5 text-right text-fg-2">
                        <Count
                          value={row.missing_key}
                          suppressed={row.suppressed_cells.includes('missing_key')}
                        />
                      </td>
                      <td className="px-3 py-1.5 text-right text-fg-2">
                        <Count
                          value={row.fallback_en}
                          suppressed={row.suppressed_cells.includes('fallback_en')}
                        />
                      </td>
                      <td className="px-3 py-1.5 text-right font-semibold text-fg">
                        <Count
                          value={row.total}
                          suppressed={row.suppressed_cells.includes('total')}
                        />
                      </td>
                    </tr>
                  ))}
                  {data.coverage_gaps.length === 0 && (
                    <tr>
                      <td colSpan={5} className="px-3 py-5 text-center text-fg-3">
                        No missing-key or English-fallback events in this period.
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
          </div>

          {data.message_errors.length > 0 && (
            <div>
              <h4 className="text-xs font-semibold text-fg">Error detail by locale, key and reason</h4>
              <div className="mt-3 overflow-x-auto rounded-md border border-line">
                <table className="w-full min-w-[720px] border-collapse text-xs">
                  <thead>
                    <tr className="border-b border-line bg-surface-2/60 text-[10px] uppercase tracking-wider text-fg-3">
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Locale</th>
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Message key</th>
                      <th scope="col" className="px-3 py-2 text-left font-semibold">Reason</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">Missing key</th>
                      <th scope="col" className="px-3 py-2 text-right font-semibold">English fallback</th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.message_errors.map((row) => (
                      <tr
                        key={`${row.locale}:${row.message_key}:${row.reason}`}
                        className="border-t border-line"
                      >
                        <td className="px-3 py-1.5 font-medium text-fg">{row.label}</td>
                        <td className="px-3 py-1.5 font-mono text-[10px] text-fg-2">
                          {row.message_key}
                        </td>
                        <td className="px-3 py-1.5 text-fg-3">{row.reason}</td>
                        <td className="px-3 py-1.5 text-right text-fg-2">
                          <Count
                            value={row.missing_key}
                            suppressed={row.suppressed_cells.includes('missing_key')}
                          />
                        </td>
                        <td className="px-3 py-1.5 text-right text-fg-2">
                          <Count
                            value={row.fallback_en}
                            suppressed={row.suppressed_cells.includes('fallback_en')}
                          />
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-line pt-3 text-[10px] text-fg-3">
            <span>
              {data.suppressed_rows > 0
                ? `${formatNumber(data.suppressed_rows)} row${data.suppressed_rows === 1 ? '' : 's'} hidden (<${data.minimum_cohort_size}).`
                : `No rows needed suppression at the ${data.minimum_cohort_size}-user minimum.`}
              {data.truncated_events ? ' Event scan limit reached; older rows may be omitted.' : ''}
            </span>
            <span>Generated {formatDateTime(data.generated_at)}</span>
          </div>

          <ul className="list-disc space-y-0.5 pl-4 text-[10px] leading-relaxed text-fg-3">
            {data.notes.map((note) => (
              <li key={note}>{note}</li>
            ))}
          </ul>
        </div>
      ) : (
        !error && (
          <div role="status" className="px-5 py-8 text-center text-sm text-fg-3">
            Loading localization analytics…
          </div>
        )
      )}
    </section>
  )
}
