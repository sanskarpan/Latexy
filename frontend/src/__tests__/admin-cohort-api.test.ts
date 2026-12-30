import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/lib/api-client'

type Method = {
  name: string
  path: string
  run: (includeInternal: boolean) => Promise<unknown>
}

const methods: Method[] = [
  {
    name: 'referral analytics',
    path: '/admin/referrals/summary',
    run: (include_internal) =>
      apiClient.getAdminReferralSummary({ days: 30, include_internal }),
  },
  {
    name: 'coupon/student performance',
    path: '/admin/revenue/coupon-student-performance',
    run: (include_internal) =>
      apiClient.getAdminCouponStudentPerformance({ days: 30, include_internal }),
  },
  {
    name: 'career adoption',
    path: '/admin/analytics/career-adoption',
    run: (include_internal) =>
      apiClient.getAdminCareerAdoption({ days: 30, include_internal }),
  },
  {
    name: 'academic funnel',
    path: '/admin/analytics/academic-funnel',
    run: (include_internal) =>
      apiClient.getAdminAcademicFunnel({ days: 30, include_internal }),
  },
  {
    name: 'ATS score distribution',
    path: '/admin/analytics/ats-score-distribution',
    run: (include_internal) =>
      apiClient.getAdminAtsScoreDistribution({ days: 30, include_internal }),
  },
  {
    name: 'ATS keyword coverage',
    path: '/admin/analytics/ats-coverage',
    run: (include_internal) =>
      apiClient.getAdminAtsCoverage({ days: 30, include_internal }),
  },
  {
    name: 'AI credential mix',
    path: '/admin/analytics/credential-mix',
    run: (include_internal) =>
      apiClient.getAdminCredentialMix({ days: 30, include_internal }),
  },
  {
    name: 'feature adoption',
    path: '/admin/analytics/feature-adoption',
    run: (include_internal) =>
      apiClient.getAdminFeatureAdoption({ days: 30, include_internal }),
  },
  {
    name: 'editor modes',
    path: '/admin/analytics/editor-modes',
    run: (include_internal) =>
      apiClient.getAdminEditorModeUsage({ days: 30, include_internal }),
  },
  {
    name: 'integrations',
    path: '/admin/analytics/integrations',
    run: (include_internal) =>
      apiClient.getAdminIntegrations({ days: 30, include_internal }),
  },
  {
    name: 'document complexity',
    path: '/admin/analytics/document-complexity',
    run: (include_internal) =>
      apiClient.getAdminDocumentComplexity({ days: 30, include_internal }),
  },
  {
    name: 'optimization acceptance',
    path: '/admin/analytics/optimization-acceptance',
    run: (include_internal) =>
      apiClient.getAdminOptimizationAcceptance({ days: 30, include_internal }),
  },
  {
    name: 'team seats',
    path: '/admin/analytics/team-seats',
    run: (include_internal) =>
      apiClient.getAdminTeamSeatUtilization({ days: 30, include_internal }),
  },
  {
    name: 'traffic sources',
    path: '/admin/analytics/traffic-sources',
    run: (include_internal) =>
      apiClient.getAdminTrafficSources({ days: 30, include_internal }),
  },
  {
    name: 'privacy breakdowns',
    path: '/admin/analytics/privacy-breakdowns',
    run: (include_internal) =>
      apiClient.getAdminPrivacyBreakdowns({ days: 30, include_internal }),
  },
  {
    name: 'onboarding analytics',
    path: '/admin/analytics/onboarding',
    run: (include_internal) =>
      apiClient.getAdminOnboardingAnalytics({ days: 30, include_internal }),
  },
  {
    name: 'localization analytics',
    path: '/admin/analytics/localization',
    run: (include_internal) =>
      apiClient.getAdminAnalyticsLocalization({ days: 30, include_internal }),
  },
  {
    name: 'dunning recovery',
    path: '/admin/billing/dunning-recovery',
    run: (include_internal) =>
      apiClient.getAdminDunningRecovery({ days: 30, include_internal }),
  },
  {
    name: 'path analysis',
    path: '/admin/analytics/paths',
    run: (include_internal) =>
      apiClient.getAdminPathAnalysis({ days: 30, include_internal }),
  },
  {
    name: 'share/portfolio performance',
    path: '/admin/analytics/share-portfolio',
    run: (include_internal) =>
      apiClient.getAdminSharePortfolio({ days: 30, include_internal }),
  },
]

const fetchMock = vi.fn<typeof fetch>(async () => {
  return new Response('{}', {
    status: 200,
    headers: { 'content-type': 'application/json' },
  })
})

beforeEach(() => {
  fetchMock.mockClear()
  vi.stubGlobal('fetch', fetchMock)
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('admin cohort API query contract', () => {
  it.each(methods)('$name omits include_internal by default and sends true when enabled', async (method) => {
    await method.run(false)

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const defaultUrl = new URL(String(fetchMock.mock.calls[0]?.[0]))
    expect(defaultUrl.pathname).toBe(method.path)
    expect(defaultUrl.searchParams.has('include_internal')).toBe(false)

    fetchMock.mockClear()
    await method.run(true)

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const includedUrl = new URL(String(fetchMock.mock.calls[0]?.[0]))
    expect(includedUrl.pathname).toBe(method.path)
    expect(includedUrl.searchParams.get('include_internal')).toBe('true')
  })
})
