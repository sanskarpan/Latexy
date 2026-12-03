'use client'

import { useCallback, useState } from 'react'
import type { AdminAnalyticsCohort } from '@/lib/api-client'
import { formatNumber } from './admin-format'

export interface AdminCohortFilter {
  includeInternal: boolean
  setIncludeInternal: (value: boolean) => void
  toggleIncludeInternal: () => void
}

/**
 * Shared state for the admin analytics internal/test-account cohort toggle.
 *
 * Internal/test accounts stay excluded by default. Tabs pass the returned
 * flag to their API call as `include_internal` and re-render the same
 * `AdminCohortToggle` so every analytics surface uses one behaviour.
 */
export function useAdminCohortFilter(initial = false): AdminCohortFilter {
  const [includeInternal, setIncludeInternal] = useState(initial)
  const toggleIncludeInternal = useCallback(
    () => setIncludeInternal((current) => !current),
    [],
  )
  return { includeInternal, setIncludeInternal, toggleIncludeInternal }
}

/** API query shape shared by every cohort-aware admin endpoint. */
export function adminCohortQuery(includeInternal: boolean): {
  include_internal?: true
} {
  return includeInternal ? { include_internal: true } : {}
}

export function AdminCohortToggle({
  includeInternal,
  onChange,
  cohort,
  disabled = false,
  className = '',
}: {
  includeInternal: boolean
  onChange: (value: boolean) => void
  cohort?: AdminAnalyticsCohort | null
  disabled?: boolean
  className?: string
}) {
  return (
    <div className={`flex flex-wrap items-center gap-2 ${className}`.trim()}>
      <label className="inline-flex min-h-[34px] items-center gap-1.5 rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2">
        <input
          type="checkbox"
          checked={includeInternal}
          disabled={disabled}
          onChange={(event) => onChange(event.target.checked)}
          className="h-3.5 w-3.5 accent-[var(--color-accent)]"
        />
        Include test/internal accounts
      </label>
      {cohort && (
        <span className="text-[10px] text-fg-3" data-testid="admin-cohort-summary">
          {cohort.include_test_accounts
            ? 'internal/test accounts included'
            : 'internal/test accounts excluded'}
          {' · '}
          {formatNumber(cohort.excluded_test_accounts)} flagged account(s)
        </span>
      )}
    </div>
  )
}
