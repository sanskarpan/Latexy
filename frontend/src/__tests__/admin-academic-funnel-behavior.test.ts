// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const { getAdminAcademicFunnel } = vi.hoisted(() => ({ getAdminAcademicFunnel: vi.fn() }))

vi.mock('@/lib/api-client', () => ({
  apiClient: { getAdminAcademicFunnel },
}))

vi.mock('@/components/admin/AdminCohortControl', () => ({
  useAdminCohortFilter: () => ({ includeInternal: false, setIncludeInternal: vi.fn() }),
  AdminCohortToggle: () => null,
}))

import AdminAcademicFunnel from '@/components/admin/AdminAcademicFunnel'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let container: HTMLDivElement
let root: Root

beforeEach(() => {
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => root.unmount())
  container.remove()
  vi.clearAllMocks()
})

function response(overrides: Record<string, unknown> = {}) {
  return {
    days: 30,
    start_date: '2026-12-01',
    end_date: '2026-12-30',
    timezone: 'UTC',
    date_range: { start: '2026-12-01T00:00:00+00:00', end: '2026-12-31T00:00:00+00:00', days: 30, timezone: 'UTC' },
    filters: { days: 30, start_date: '2026-12-01', end_date: '2026-12-30', plan: null, cohort: null, timezone: 'UTC' },
    audience_users: 20,
    minimum_segment_size: 5,
    suppressed: false,
    suppressed_segments: { template_category: 2, template: 2 },
    suppressed_cells: 3,
    suppression: {
      minimum_segment_size: 5,
      audience_suppressed: false,
      suppressed_segments: { template_category: 2, template: 2 },
      suppressed_cells: 3,
      complementary_applied: true,
      rule: 'rule',
    },
    funnel: [
      { key: 'academic_cv_creates', label: 'Academic CV creates', count: 12, users: 12, penetration: 60, suppressed: false },
      { key: 'detection_hits', label: 'Detection hits', count: 6, users: 6, penetration: 30, suppressed: false },
      {
        key: 'conversions',
        label: 'Conversions to industry',
        count: 6,
        users: 6,
        penetration: 30,
        suppressed: false,
        forced_count: null,
        forced_users: null,
        forced_suppressed: true,
      },
      { key: 'orcid_imports', label: 'ORCID imports', count: null, users: null, penetration: null, suppressed: true },
      { key: 'publication_inserts', label: 'Publication inserts', count: 5, users: 5, penetration: 25, suppressed: false },
    ],
    orcid: {
      imports: null,
      import_users: null,
      failed_fetches: null,
      failed_fetch_users: null,
      failure_rate: null,
      suppressed: true,
      suppressed_fields: ['imports', 'import_users', 'failed_fetches', 'failed_fetch_users', 'failure_rate'],
    },
    post_conversion: {
      converted_variants: 6,
      converted_users: 6,
      variants_optimized: null,
      variants_optimized_users: null,
      variants_compiled: null,
      variants_compiled_users: null,
      variants_with_failed_compile: null,
      optimization_rate: null,
      compile_success_rate: null,
      suppressed: true,
      suppressed_fields: ['variants_optimized', 'variants_compiled'],
    },
    breakdowns: {
      template_category: [
        {
          dimension: 'template_category',
          key: 'academic',
          label: 'Academic / Research',
          category: 'academic',
          users: 6,
          academic_cv_creates: 6,
          detection_hits: 6,
          conversions: null,
          forced_conversions: null,
          suppressed_fields: ['conversions', 'forced_conversions'],
        },
      ],
      template: [],
    },
    reconciliation: {
      source: 'source',
      suppressed: false,
      audience_users: 20,
      conversion_events: null,
      forced_events: null,
      suppressed_fields: ['conversion_events', 'forced_events'],
    },
    definitions: {},
    privacy: {},
    generated_at: '2026-12-30T00:00:00+00:00',
    ...overrides,
  }
}

async function renderWith(data: unknown) {
  getAdminAcademicFunnel.mockResolvedValue(data)
  await act(async () => {
    root.render(createElement(AdminAcademicFunnel))
    await Promise.resolve()
    await Promise.resolve()
  })
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0))
  })
}

describe('AdminAcademicFunnel suppressed rendering', () => {
  it('renders withdrawn cells and stage notices instead of zero or leaked values', async () => {
    await renderWith(response())
    const text = container.textContent || ''
    expect(text).toContain('Academic CV and publication adoption funnel')
    expect(text).toContain('This stage has fewer than five users or events')
    expect(text).toContain('Forced conversions: withheld (fewer than five users or events)')
    expect(text).toContain('3 cells below 5')
    expect(text).toContain('Withheld')
    expect(text).not.toContain('Forced conversions: 0 events')
    expect(text).not.toContain('Failed ORCID fetches0')
    const table = container.querySelector('table')
    expect(table?.textContent).toContain('Academic / Research')
    expect(table?.textContent).toContain('Withheld')
  })

  it('renders the audit-wide suppression message when the audience is below the floor', async () => {
    await renderWith(
      response({
        audience_users: 4,
        suppressed: true,
        suppressed_segments: { template_category: 0, template: 0 },
        suppressed_cells: 0,
        suppression: {
          minimum_segment_size: 5,
          audience_suppressed: true,
          suppressed_segments: { template_category: 0, template: 0 },
          suppressed_cells: 0,
          complementary_applied: false,
          rule: 'rule',
        },
        funnel: [],
        orcid: {
          imports: null,
          import_users: null,
          failed_fetches: null,
          failed_fetch_users: null,
          failure_rate: null,
          suppressed: true,
        },
        post_conversion: {},
        breakdowns: { template_category: [], template: [] },
        reconciliation: { source: 'source', suppressed: true },
      })
    )
    expect(container.textContent).toContain('fewer than 5 users')
    expect(container.textContent).not.toContain('Academic / Research')
  })
})
