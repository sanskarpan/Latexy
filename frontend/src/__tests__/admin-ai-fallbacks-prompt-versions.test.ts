import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'
import { AdminAiFallbacksView } from '../components/admin/AdminAiFallbacks'
import { AdminAiPromptVersionsView } from '../components/admin/AdminAiPromptVersions'
import type {
  AdminAiFallbacksResponse,
  AdminAiPromptVersionsResponse,
} from '../lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const fallbackSummary = {
  attempts: 10,
  runs: 8,
  successes: 9,
  errors: 0,
  timeouts: 1,
  cancelled: 0,
  attributed_attempts: 8,
  legacy_unattributed_attempts: 2,
  fallback_attempts: 3,
  attributed_fallback_attempts: 3,
  fallback_rate: 37.5,
  fallback_rate_pct: 37.5,
  success_rate: 90,
  success_rate_pct: 90,
  error_rate: 0,
  error_rate_pct: 0,
  timeout_rate: 10,
  timeout_rate_pct: 10,
  failure_rate: 10,
  failure_rate_pct: 10,
  sparse: false,
  sample_status: 'ok' as const,
}

const fallbackData: AdminAiFallbacksResponse = {
  days: 30,
  window: { start: '2026-12-01T00:00:00+00:00', end: '2026-12-31T00:00:00+00:00' },
  filters: { plan: null, feature: null, provider: null, model: null },
  duration_unit: 'milliseconds',
  sparse_threshold: 5,
  max_groups: 50,
  overall: fallbackSummary,
  by_provider: [
    {
      ...fallbackSummary,
      dimension: 'provider',
      value: 'gemini',
      label: 'gemini',
      sparse: true,
      sample_status: 'insufficient_samples',
    },
  ],
  by_model: [],
  by_feature: [],
  by_requested_model: [],
  by_route: [],
  fallback_reasons: [
    { reason: 'rate_limit', label: 'Rate limit', attempts: 1, runs: 1, share_pct: 33.33 },
  ],
  missing_dimensions: {
    provider: 0,
    model: 0,
    feature: 0,
    plan: 0,
    requested_provider: 2,
    requested_model: 2,
    legacy_unattributed: 2,
  },
  cardinality: {
    provider: {
      groups: 1,
      returned_groups: 1,
      returned_attempts: 10,
      truncated_groups: 0,
      truncated_attempts: 0,
      truncated: false,
      max_groups: 50,
    },
    model: {
      groups: 0,
      returned_groups: 0,
      returned_attempts: 0,
      truncated_groups: 0,
      truncated_attempts: 0,
      truncated: false,
      max_groups: 50,
    },
    feature: {
      groups: 0,
      returned_groups: 0,
      returned_attempts: 0,
      truncated_groups: 0,
      truncated_attempts: 0,
      truncated: false,
      max_groups: 50,
    },
    requested_model: {
      groups: 0,
      returned_groups: 0,
      returned_attempts: 0,
      truncated_groups: 0,
      truncated_attempts: 0,
      truncated: false,
      max_groups: 50,
    },
    route: {
      groups: 0,
      returned_groups: 0,
      returned_attempts: 0,
      truncated_groups: 0,
      truncated_attempts: 0,
      truncated: false,
      max_groups: 50,
    },
  },
  totals: {
    attempts: 10,
    runs: 8,
    attributed_attempts: 8,
    legacy_unattributed_attempts: 2,
    fallback_attempts: 3,
    attributed_fallback_attempts: 3,
    successes: 9,
    errors: 0,
    timeouts: 1,
    cancelled: 0,
  },
  reconciliation: {
    total_attempts: 10,
    attributed_attempts: 8,
    legacy_unattributed_attempts: 2,
    attributed_reconcile: true,
    fallback_attempts: 3,
    attributed_fallback_attempts: 3,
    fallback_reason_attempts: 3,
    fallback_reasons_reconcile: true,
    dimension_attempts: { provider: 10 },
    dimension_reconciled: { provider: true },
    all_dimensions_reconcile: true,
    note: 'aggregate',
  },
  suppression: {
    minimum_group_size: 5,
    user_dimension_included: false,
    user_suppression_applicable: false,
    suppressed_groups: 0,
    rule: 'aggregate-only sparse',
  },
  privacy: {
    aggregate_only: true,
    per_user_rows: false,
    per_row_records: false,
    content_fields_read: [],
    fields_excluded: ['prompts', 'raw provider errors', 'user identifiers'],
  },
  alert: {
    kind: 'ai.fallback_rate',
    signal: 'ai.fallback_rate',
    owner: 'Platform',
    dedupe_key: 'ai.fallback_rate',
    threshold_pct: 25,
    min_attempts: 20,
    window_hours: 24,
    schedule_minutes: 5,
    uses_existing_alert_schedule: true,
    auto_disable: false,
    auto_disable_providers: false,
  },
  alert_metadata: {
    kind: 'ai.fallback_rate',
    signal: 'ai.fallback_rate',
    owner: 'Platform',
    dedupe_key: 'ai.fallback_rate',
    threshold_pct: 25,
    min_attempts: 20,
    window_hours: 24,
    schedule_minutes: 5,
    uses_existing_alert_schedule: true,
    auto_disable: false,
    auto_disable_providers: false,
  },
  generated_at: '2026-12-30T12:00:00+00:00',
}

const versionSummary = (overrides: Record<string, unknown> = {}) => ({
  attempts: 5,
  volume: 5,
  runs: 5,
  successes: 3,
  errors: 1,
  timeouts: 1,
  cancelled: 0,
  success_rate: 60,
  success_rate_pct: 60,
  error_rate: 20,
  error_rate_pct: 20,
  timeout_rate: 20,
  timeout_rate_pct: 20,
  failure_rate: 40,
  failure_rate_pct: 40,
  latency_samples: 5,
  p50_ms: 300,
  p95_ms: 480,
  mean_ms: 300,
  input_tokens: 50,
  output_tokens: 15,
  tokens: 65,
  cost_usd: 0.003003,
  recorded_cost_usd: 0.003,
  estimated_cost_usd: 0.000003,
  recorded_cost_attempts: 3,
  estimated_cost_attempts: 2,
  unknown_pricing_attempts: 0,
  estimated: true,
  unknown_pricing: false,
  pricing_status: 'mixed_recorded_and_estimated',
  sparse: false,
  sample_status: 'ok' as const,
  ...overrides,
})

const promptData: AdminAiPromptVersionsResponse = {
  days: 30,
  window: { start: '2026-12-01T00:00:00+00:00', end: '2026-12-31T00:00:00+00:00' },
  filters: {
    prompt_id: null,
    version: null,
    feature: null,
    provider: null,
    model: null,
    plan: null,
    version_a: 'v1',
    version_b: 'v2',
  },
  duration_unit: 'milliseconds',
  sparse_threshold: 5,
  overall: versionSummary({ attempts: 7, volume: 7 }),
  by_version: [
    {
      ...versionSummary(),
      prompt_id: 'resume.optimization',
      prompt_version: 'v1',
    },
    {
      ...versionSummary({
        attempts: 2,
        volume: 2,
        successes: 2,
        errors: 0,
        timeouts: 0,
        success_rate_pct: 100,
        error_rate_pct: 0,
        timeout_rate_pct: 0,
        failure_rate_pct: 0,
        p50_ms: 100,
        p95_ms: 145,
        mean_ms: 100,
        cost_usd: 0.00009,
        unknown_pricing: true,
        unknown_pricing_attempts: 2,
        pricing_status: 'unknown_pricing',
        sparse: true,
        sample_status: 'insufficient_samples',
      }),
      prompt_id: 'resume.optimization',
      prompt_version: 'v2',
    },
  ],
  versions: [],
  prompt_ids: ['resume.optimization'],
  ab_comparison: {
    version_a: 'v1',
    version_b: 'v2',
    a: versionSummary({ prompt_id: 'resume.optimization', prompt_version: 'v1', found: true }),
    b: versionSummary({
      prompt_id: 'resume.optimization',
      prompt_version: 'v2',
      attempts: 2,
      success_rate_pct: 100,
      found: true,
    }),
    deltas: {
      success_rate_pct: 40,
      attempts: -3,
      p95_ms: -335,
      mean_ms: -200,
      tokens: -50,
      cost_usd: -0.002913,
    },
    comparable: true,
  },
  comparison: null,
  missing_versions: {
    prompt_id: 1,
    prompt_version: 1,
    total: 1,
    unknown_bucket_attempts: 1,
    has_unknown_bucket: true,
    unknown_bucket: { prompt_id: 'unknown', prompt_version: 'unknown' },
  },
  totals: {
    attempts: 7,
    versions: 2,
    missing_version_attempts: 1,
    tokens: 65,
    cost_usd: 0.003093,
    unknown_pricing_attempts: 2,
  },
  reconciliation: {
    total_attempts: 7,
    version_attempts: 7,
    versions_reconcile: true,
    latency_samples: 7,
    overall_latency_samples: 7,
    latency_samples_reconcile: true,
    missing_versions: 1,
    unknown_bucket_attempts: 1,
    sparse_groups: 1,
    note: 'aggregate',
  },
  privacy: {
    aggregate_only: true,
    per_user_rows: false,
    per_row_records: false,
    prompt_text_stored: false,
    content_fields_read: [],
    fields_excluded: ['prompts and messages', 'raw provider errors', 'user identifiers'],
  },
  generated_at: '2026-12-30T12:00:00+00:00',
}

describe('admin AI fallback and prompt-version surfaces', () => {
  const adminPage = read('../app/admin/page.tsx')
  const apiClient = read('../lib/api-client.ts')
  const fallbacks = read('../components/admin/AdminAiFallbacks.tsx')
  const promptVersions = read('../components/admin/AdminAiPromptVersions.tsx')

  it('wires both aggregate cards next to AI latency/retry', () => {
    expect(adminPage).toContain("import AdminAiFallbacks from '@/components/admin/AdminAiFallbacks'")
    expect(adminPage).toContain("import AdminAiPromptVersions from '@/components/admin/AdminAiPromptVersions'")
    expect(adminPage).toContain('<AdminAiLatencyRetry days={analyticsDays} />')
    expect(adminPage).toContain('<AdminAiFallbacks days={analyticsDays} />')
    expect(adminPage).toContain('<AdminAiPromptVersions days={analyticsDays} />')
    expect(apiClient).toContain('/admin/analytics/ai-fallbacks')
    expect(apiClient).toContain('/admin/analytics/prompt-versions')
    expect(apiClient).toContain('AdminAiFallbacksResponse')
    expect(apiClient).toContain('AdminAiPromptVersionsResponse')
    expect(apiClient).toContain('version_a')
    expect(apiClient).toContain('version_b')
    expect(apiClient).toContain('getAdminAiFallbacks')
    expect(apiClient).toContain('getAdminAiPromptVersions')
  })

  it('renders fallback rates, reasons, sparse markers, missing dimensions and privacy', () => {
    const html = renderToStaticMarkup(
      createElement(AdminAiFallbacksView, {
        data: fallbackData,
        loading: false,
        error: null,
      }),
    )
    expect(html).toContain('AI routing and fallback rate')
    expect(html).toContain('Fallback rate')
    expect(html).toContain('37.5%')
    expect(html).toContain('Legacy unattributed')
    expect(html).toContain('Rate limit')
    expect(html).toContain('Sparse')
    expect(html).toContain('providers are never auto-disabled')
    expect(html).toContain('Missing attribution')
    expect(html).toContain('Privacy: aggregate-only')
    expect(html).toContain('prompts')
  })

  it('shows an explicit error when fallback analytics endpoint is missing', () => {
    const html = renderToStaticMarkup(
      createElement(AdminAiFallbacksView, {
        data: null,
        loading: false,
        error: 'Request failed with status 404',
      }),
    )
    expect(html).toContain('role="alert"')
    expect(html).toContain('AI fallback analytics could not be loaded')
    expect(html).toContain('404')
  })

  it('renders prompt rollups, A/B comparison, missing versions and unknown pricing', () => {
    const html = renderToStaticMarkup(
      createElement(AdminAiPromptVersionsView, {
        data: promptData,
        loading: false,
        error: null,
      }),
    )
    expect(html).toContain('AI prompt version performance')
    expect(html).toContain('Prompt version rollups')
    expect(html).toContain('resume.optimization')
    expect(html).toContain('v1')
    expect(html).toContain('v2')
    expect(html).toContain('A/B version comparison')
    expect(html).toContain('Success rate delta')
    expect(html).toContain('+40.00pp')
    expect(html).toContain('unknown (2)')
    expect(html).toContain('Missing versions (unknown bucket)')
    expect(html).toContain('prompt text is not stored')
    expect(html).toContain('Privacy: aggregate-only')
  })

  it('shows an explicit error when prompt-version endpoint is missing', () => {
    const html = renderToStaticMarkup(
      createElement(AdminAiPromptVersionsView, {
        data: null,
        loading: false,
        error: 'Not Found',
      }),
    )
    expect(html).toContain('role="alert"')
    expect(html).toContain('AI prompt version analytics could not be loaded')
    expect(html).toContain('Not Found')
  })

  it('requires and suggests a prompt_id for A/B comparison', () => {
    const withoutPrompt = renderToStaticMarkup(
      createElement(AdminAiPromptVersionsView, {
        data: promptData,
        loading: false,
        error: null,
        versionAInput: 'v1',
        versionBInput: 'v2',
      }),
    )
    expect(withoutPrompt).toContain('Select or enter a Prompt ID before comparing prompt versions.')
    expect(withoutPrompt).toContain('admin-ai-prompt-version-prompt-ids')
    expect(withoutPrompt).toContain('disabled=""')

    const withPrompt = renderToStaticMarkup(
      createElement(AdminAiPromptVersionsView, {
        data: promptData,
        loading: false,
        error: null,
        promptIdInput: 'resume.optimization',
        versionAInput: 'v1',
        versionBInput: 'v2',
      }),
    )
    expect(withPrompt).not.toContain('Select or enter a Prompt ID before comparing prompt versions.')
    expect(withPrompt).not.toContain('disabled=""')
    expect(promptVersions).toContain('Select a Prompt ID before comparing prompt versions.')
    expect(promptVersions).toContain('compareReady')
  })

  it('never renders raw prompt text, error text or per-run fields', () => {
    for (const source of [fallbacks, promptVersions]) {
      expect(source).not.toContain('latex_content')
      expect(source).not.toContain('job_description')
      expect(source).not.toContain('error_message')
      expect(source).not.toContain('raw_response')
      expect(source).not.toContain('run_ref')
      expect(source).not.toContain('per_user_rows: true')
    }
  })
})
