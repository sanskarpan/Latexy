import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import {
  AdminCohortToggle,
  adminCohortQuery,
  useAdminCohortFilter,
} from '@/components/admin/AdminCohortControl'
import type { AdminAnalyticsCohort } from '@/lib/api-client'

const cohort: AdminAnalyticsCohort = {
  include_test_accounts: false,
  excluded_test_accounts: 1234,
  filter: 'internal/test accounts excluded (users.is_test_account = false)',
}

function HookProbe({ initial = false }: { initial?: boolean }) {
  const { includeInternal, toggleIncludeInternal } = useAdminCohortFilter(initial)
  return createElement(
    'button',
    { type: 'button', 'data-included': String(includeInternal), onClick: toggleIncludeInternal },
    'probe',
  )
}

describe('shared admin cohort control', () => {
  it('defaults the hook to internal/test accounts excluded', () => {
    const html = renderToStaticMarkup(createElement(HookProbe))
    expect(html).toContain('data-included="false"')
    expect(html).toContain('probe')
  })

  it('builds the include_internal override only when the toggle is enabled', () => {
    expect(adminCohortQuery(false)).toEqual({})
    expect(adminCohortQuery(true)).toEqual({ include_internal: true })
  })

  it('renders an unchecked control and the excluded cohort metadata by default', () => {
    const html = renderToStaticMarkup(
      createElement(AdminCohortToggle, {
        includeInternal: false,
        onChange: () => {},
        cohort,
      }),
    )
    expect(html).toContain('Include test/internal accounts')
    expect(html).toContain('type="checkbox"')
    expect(html).not.toContain('checked=""')
    expect(html).toContain('internal/test accounts excluded')
    expect(html).toContain('1,234 flagged account(s)')
  })

  it('renders the included state with the same shared summary when enabled', () => {
    const html = renderToStaticMarkup(
      createElement(AdminCohortToggle, {
        includeInternal: true,
        onChange: () => {},
        cohort: { ...cohort, include_test_accounts: true },
      }),
    )
    expect(html).toContain('checked=""')
    expect(html).toContain('internal/test accounts included')
    expect(html).toContain('1,234 flagged account(s)')
  })

  it('omits the cohort summary while a tab has not loaded its first payload', () => {
    const html = renderToStaticMarkup(
      createElement(AdminCohortToggle, {
        includeInternal: false,
        onChange: () => {},
      }),
    )
    expect(html).toContain('Include test/internal accounts')
    expect(html).not.toContain('flagged account(s)')
  })
})
