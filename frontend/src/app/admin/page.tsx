'use client'

import { useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import Link from 'next/link'
import { toast } from 'sonner'
import {
  apiClient,
  type AdminEntitlementsState,
  type AdminUser,
  type UserRole,
  type EntitlementRole,
  type AdminSavedView,
  type AdminSavedViewScope,
} from '@/lib/api-client'
import { useAccountRole } from '@/hooks/useAccountRole'
import { JobQueue } from '@/components/JobQueue'
import AdminPlanCatalog from '@/components/admin/AdminPlanCatalog'
import AdminAnalytics from '@/components/admin/AdminAnalytics'
import AdminActivityFeed from '@/components/admin/AdminActivityFeed'
import AdminAiLatencyRetry from '@/components/admin/AdminAiLatencyRetry'
import AdminAiFallbacks from '@/components/admin/AdminAiFallbacks'
import AdminAiPromptVersions from '@/components/admin/AdminAiPromptVersions'
import AdminCompileLatency from '@/components/admin/AdminCompileLatency'
import AdminCompileErrors from '@/components/admin/AdminCompileErrors'
import AdminOperations from '@/components/admin/AdminOperations'
import AdminProviderStatus from '@/components/admin/AdminProviderStatus'
import AdminConsentAnalytics from '@/components/admin/AdminConsentAnalytics'
import AdminSurveys from '@/components/admin/AdminSurveys'
import AdminFeedbackInbox from '@/components/admin/AdminFeedbackInbox'
import AdminLocalization from '@/components/admin/AdminLocalization'
import AdminPathAnalysis from '@/components/admin/AdminPathAnalysis'
import AdminHogQLQuery from '@/components/admin/AdminHogQLQuery'
import AdminPostHogEmbeds from '@/components/admin/AdminPostHogEmbeds'
import AdminPostHogCdp from '@/components/admin/AdminPostHogCdp'
import AdminPostHogInsights from '@/components/admin/AdminPostHogInsights'
import AdminNotebookLinks from '@/components/admin/AdminNotebookLinks'
import AdminQualityTriage from '@/components/admin/AdminQualityTriage'
import AdminErrorFeed from '@/components/admin/AdminErrorFeed'
import AdminAccessReview from '@/components/admin/AdminAccessReview'
import AdminReplayBrowser from '@/components/admin/AdminReplayBrowser'
import AdminBilling from '@/components/admin/AdminBilling'
import AdminSubscriptions from '@/components/admin/AdminSubscriptions'
import AdminDunningRecovery from '@/components/admin/AdminDunningRecovery'
import AdminGrowth from '@/components/admin/AdminGrowth'
import AdminProduct from '@/components/admin/AdminProduct'
import AdminFeatureRequests from '@/components/admin/AdminFeatureRequests'
import AdminCollaboration from '@/components/admin/AdminCollaboration'
import AdminCareerAdoption from '@/components/admin/AdminCareerAdoption'
import AdminTenantBranding from '@/components/admin/AdminTenantBranding'
import AdminAcademicFunnel from '@/components/admin/AdminAcademicFunnel'
import AdminIntegrations from '@/components/admin/AdminIntegrations'
import AdminContentLibraryQuality from '@/components/admin/AdminContentLibraryQuality'
import AdminChangelogAdoption from '@/components/admin/AdminChangelogAdoption'
import AdminTemplateHealth from '@/components/admin/AdminTemplateHealth'
import AdminTemplatePerformance from '@/components/admin/AdminTemplatePerformance'
import AdminTenantBenchmark from '@/components/admin/AdminTenantBenchmark'
import AdminOptimizationAcceptance from '@/components/admin/AdminOptimizationAcceptance'
import AdminPdfAccessibility from '@/components/admin/AdminPdfAccessibility'
import AdminLinterRules from '@/components/admin/AdminLinterRules'
import AdminAtsScoreDistribution from '@/components/admin/AdminAtsScoreDistribution'
import AdminAtsCoverage from '@/components/admin/AdminAtsCoverage'
import AdminDocumentComplexity from '@/components/admin/AdminDocumentComplexity'
import AdminFlagExposure from '@/components/admin/AdminFlagExposure'
import AdminCohorts from '@/components/admin/AdminCohorts'
import AdminExperiments from '@/components/admin/AdminExperiments'
import AdminPostHogSurveysExperiments from '@/components/admin/AdminPostHogSurveysExperiments'
import AdminAudit from '@/components/admin/AdminAudit'
import AdminAbuseQueue from '@/components/admin/AdminAbuseQueue'
import AdminApprovals from '@/components/admin/AdminApprovals'
import AdminChangeHistory from '@/components/admin/AdminChangeHistory'
import AdminCredentialHealth from '@/components/admin/AdminCredentialHealth'
import AdminEmailHealth from '@/components/admin/AdminEmailHealth'
import AdminSyntheticChecks from '@/components/admin/AdminSyntheticChecks'
import AdminExports from '@/components/admin/AdminExports'
import AdminGdpr from '@/components/admin/AdminGdpr'
import AdminIncidentTimeline from '@/components/admin/AdminIncidentTimeline'
import AdminArtifactLifecycle from '@/components/admin/AdminArtifactLifecycle'
import AdminRateLimitDashboard from '@/components/admin/AdminRateLimitDashboard'
import AdminReceiptLookup from '@/components/admin/AdminReceiptLookup'
import AdminRetentionControls from '@/components/admin/AdminRetentionControls'
import AdminUserDetail from '@/components/admin/AdminUserDetail'
import AdminViewAs from '@/components/admin/AdminViewAs'
import AdminSavedViews, { AdminSavedViewsBar } from '@/components/admin/AdminSavedViews'
import AdminLazyMount from '@/components/admin/AdminLazyMount'
import { entitlementBlocker, matchesFeatureSearch, patchEntitlementCell, createEntitlementWriteLock, matchesFeatureKind, paginateFeatures, registryControlCounts, entitlementAncestryLabels, entitlementControlKind } from '@/lib/admin-entitlements'

interface FlagDetail {
  key: string
  enabled: boolean
  label: string
  description: string | null
  updated_at: string | null
}

type TabId = 'analytics' | 'operations' | 'product' | 'feedback' | 'replays' | 'quality' | 'billing' | 'subscriptions' | 'receipts' | 'email' | 'exports' | 'growth' | 'customers' | 'tenants' | 'audit' | 'access' | 'abuse' | 'approvals' | 'privacy' | 'flags' | 'experiments' | 'posthog-surveys' | 'matrix' | 'plans' | 'views' | 'surveys' | 'feature-requests' | 'synthetic'

const SAVED_VIEW_SCOPES = new Set<AdminSavedViewScope>([
  'analytics',
  'operations',
  'quality',
  'billing',
  'subscriptions',
  'email',
  'growth',
  'customers',
])

function asSavedViewScope(tab: TabId): AdminSavedViewScope | null {
  return SAVED_VIEW_SCOPES.has(tab as AdminSavedViewScope) ? (tab as AdminSavedViewScope) : null
}

// Admin Feature Flags tab shows runtime flags: the six operational controls
// plus the three admin-only application-outcome gates (default off). Public
// /config/feature-flags and experiment/exposure keys remain the six only.
const RUNTIME_FLAG_KEYS = new Set([
  'trial_limits',
  'deep_analysis_trial',
  'compile_timeouts',
  'task_priority',
  'billing',
  'upgrade_ctas',
  'tracker_candidate_outcomes',
  'tracker_candidate_signal',
  'tracker_employer_outcomes',
])

const ADMIN_TABS: Array<{ id: TabId; label: string }> = [
  { id: 'analytics', label: 'Analytics' },
  { id: 'operations', label: 'Operations' },
  { id: 'product', label: 'Product' },
  { id: 'feedback', label: 'Feedback' },
  { id: 'feature-requests', label: 'Feature Requests' },
  { id: 'replays', label: 'Replays' },
  { id: 'quality', label: 'Quality' },
  { id: 'billing', label: 'Revenue' },
  { id: 'subscriptions', label: 'Subscriptions' },
  { id: 'receipts', label: 'Receipts' },
  { id: 'email', label: 'Email Health' },
  { id: 'synthetic', label: 'Synthetic Checks' },
  { id: 'exports', label: 'Exports' },
  { id: 'growth', label: 'Growth & Cost' },
  { id: 'customers', label: 'Customers' },
  { id: 'tenants', label: 'Tenant Benchmark' },
  { id: 'audit', label: 'Audit' },
  { id: 'access', label: 'Access Review' },
  { id: 'abuse', label: 'Abuse' },
  { id: 'approvals', label: 'Approvals' },
  { id: 'privacy', label: 'Privacy' },
  { id: 'flags', label: 'Feature Flags' },
  { id: 'experiments', label: 'Experiments' },
  { id: 'posthog-surveys', label: 'PostHog Surveys & Experiments' },
  { id: 'matrix', label: 'Features × Plans & Roles' },
  { id: 'plans', label: 'Plan Catalog' },
  { id: 'surveys', label: 'Surveys' },
  { id: 'views', label: 'Saved Views' },
]

const SUPPORT_TABS: Array<{ id: TabId; label: string }> = [
  { id: 'customers', label: 'Customers' },
  { id: 'feedback', label: 'Feedback' },
]

// ── Shared toggle switch ──────────────────────────────────────────────────────

function Switch({
  enabled,
  onClick,
  disabled,
  busy,
  label,
  description,
}: {
  enabled: boolean
  onClick: () => void
  disabled?: boolean
  busy?: boolean
  label: string
  description?: string
}) {
  const descriptionId = useId()
  return (
    <>
    <button
      type="button"
      role="switch"
      aria-checked={enabled}
      aria-label={label}
      aria-describedby={description ? descriptionId : undefined}
      aria-busy={busy || undefined}
      onClick={onClick}
      disabled={disabled || busy}
      className={`relative inline-flex h-6 w-11 shrink-0 cursor-pointer items-center rounded-full border-2 transition-colors duration-200 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ring-offset-bg disabled:cursor-not-allowed disabled:opacity-50 ${
        enabled
          ? 'border-accent bg-accent-soft'
          : 'border-line bg-surface-2'
      }`}
    >
      <span
        className={`inline-block h-4 w-4 transform rounded-full transition duration-200 ${
          enabled ? 'translate-x-5 bg-accent' : 'translate-x-0.5 bg-fg-3'
        }`}
      />
    </button>
    {description && <span id={descriptionId} className="sr-only">{description}</span>}
    </>
  )
}

// ── Tab 1: operational feature flags (existing behaviour, preserved) ──────────

function FeatureFlagsTab() {
  const [flags, setFlags] = useState<FlagDetail[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [updating, setUpdating] = useState<string | null>(null)
  const [reason, setReason] = useState('')

  useEffect(() => {
    apiClient
      .getAdminFeatureFlags()
      .then((data) => setFlags(data.filter((flag) => RUNTIME_FLAG_KEYS.has(flag.key))))
      .catch((err: unknown) => {
        const msg = err instanceof Error ? err.message : String(err)
        setError(msg || 'Failed to load feature flags')
      })
      .finally(() => setLoading(false))
  }, [])

  const toggle = async (key: string, currentEnabled: boolean) => {
    const cleanedReason = reason.trim()
    if (cleanedReason.length < 3) {
      toast.error('Enter a reason for this change (at least 3 characters)')
      return
    }
    setUpdating(key)
    try {
      const updated = await apiClient.updateFeatureFlag(key, !currentEnabled, cleanedReason)
      setFlags((prev) =>
        prev?.map((f) => (f.key === key ? { ...f, enabled: updated.enabled } : f)) ?? null,
      )
      toast.success(`${updated.label} ${updated.enabled ? 'enabled' : 'disabled'}`)
    } catch {
      toast.error('Failed to update flag')
    } finally {
      setUpdating(null)
    }
  }

  if (loading) return <RowsSkeleton rows={6} />
  if (error) return <InlineError message={error} />

  return (
    <div className="space-y-3">
      <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
        <label className="block text-[11px] text-fg-2">
          Reason for feature flag changes
          <input
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            maxLength={1000}
            placeholder="Ticket or incident reference (required)"
            className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
          />
        </label>
        <p className="mt-1 text-[10px] text-fg-3">
          Required. Every toggle stores this reason with the before/after state in the immutable change history.
        </p>
      </div>
      {flags?.map((flag) => (
        <div
          key={flag.key}
          className="flex items-center justify-between rounded-[var(--radius-lg)] border border-line bg-surface px-5 py-4"
        >
          <div className="min-w-0 flex-1 pr-6">
            <p className="text-sm font-medium text-fg">{flag.label}</p>
            {flag.description && <p className="mt-0.5 text-xs text-fg-3">{flag.description}</p>}
            {flag.updated_at && (
              <p className="mt-1 text-[10px] text-fg-3">
                {new Date(flag.updated_at).toLocaleString()}
              </p>
            )}
          </div>
          <Switch
            enabled={flag.enabled}
            busy={updating === flag.key}
            onClick={() => toggle(flag.key, flag.enabled)}
            label={`Toggle ${flag.label}`}
          />
        </div>
      ))}
      <AdminFlagExposure />
      <AdminCohorts />
    </div>
  )
}

// ── Tab 2: features × plans matrix ────────────────────────────────────────────

const CATEGORY_ORDER = ['core', 'editor', 'career', 'advanced', 'integrations', 'analytics']

// The registry has ~165 capabilities x 6 plan columns. Rendering every row
// produced a 21k-pixel page with 930 switches; page the filtered feature list
// so the DOM stays bounded while the sticky header/filters remain available.
const MATRIX_PAGE_SIZE = 50

function categoryLabel(cat: string): string {
  return cat.charAt(0).toUpperCase() + cat.slice(1)
}

function MatrixTab() {
  const [query, setQuery] = useState('')
  const [categoryFilter, setCategoryFilter] = useState('all')
  const [kindFilter, setKindFilter] = useState('all')
  const [planView, setPlanView] = useState<'families' | 'skus' | 'roles'>('families')
  const pendingRef = useRef(createEntitlementWriteLock())
  const [state, setState] = useState<AdminEntitlementsState | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [reason, setReason] = useState('')
  const [page, setPage] = useState(0)
  // Cells with an in-flight request. key = `${scope}:${featureKey}` where scope
  // is 'global' or a plan family. A Set lets multiple cells be in flight at once
  // without one toggle clobbering another's busy state.
  const [busyCells, setBusyCells] = useState<ReadonlySet<string>>(() => new Set())
  const mounted = useRef(true)

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  useEffect(() => {
    // Do NOT guard these on mounted.current: the initial data load must always
    // resolve the loading state. (React 18 makes setState after unmount a safe
    // no-op.) The mounted ref is only used to skip stale per-cell toggle writes.
    apiClient
      .getAdminEntitlements()
      .then((data) => setState(data))
      .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
      .finally(() => setLoading(false))
  }, [])

  const markBusy = useCallback((cellId: string) => {
    setBusyCells((cur) => {
      const next = new Set(cur)
      next.add(cellId)
      return next
    })
  }, [])

  const clearBusy = useCallback((cellId: string) => {
    setBusyCells((cur) => {
      if (!cur.has(cellId)) return cur
      const next = new Set(cur)
      next.delete(cellId)
      return next
    })
  }, [])

  const grouped = useMemo(() => {
    if (!state) return []
    const byCat = new Map<string, AdminEntitlementsState['registry']>()
    for (const feat of state.registry) {
      if (!matchesFeatureSearch(feat, query)) continue
      if (categoryFilter !== 'all' && feat.category !== categoryFilter) continue
      if (!matchesFeatureKind(feat, kindFilter)) continue
      const list = byCat.get(feat.category) ?? []
      list.push(feat)
      byCat.set(feat.category, list)
    }
    const cats = [...byCat.keys()].sort((a, b) => {
      const ai = CATEGORY_ORDER.indexOf(a)
      const bi = CATEGORY_ORDER.indexOf(b)
      return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi)
    })
    return cats.map((cat) => ({ category: cat, features: byCat.get(cat)! }))
  }, [state, query, categoryFilter, kindFilter])

  const filteredFeatures = useMemo(
    () => grouped.flatMap((group) => group.features),
    [grouped],
  )
  const pagination = useMemo(
    () => paginateFeatures(filteredFeatures, page, MATRIX_PAGE_SIZE),
    [filteredFeatures, page],
  )
  const pagedGrouped = useMemo(() => {
    const byCategory = new Map<string, AdminEntitlementsState['registry']>()
    for (const feature of pagination.items) {
      const list = byCategory.get(feature.category) ?? []
      list.push(feature)
      byCategory.set(feature.category, list)
    }
    return [...byCategory.entries()].map(([category, features]) => ({ category, features }))
  }, [pagination.items])

  // A filter or scope change starts a new result set; keeping the old page
  // number could otherwise show an empty page after narrowing the search.
  useEffect(() => {
    setPage(0)
  }, [query, categoryFilter, kindFilter, planView])

  // Scope-prefixed keys distinguish role cells from similarly named plan cells.
  // Only merge the written cell: independent in-flight writes can finish in any order.
  const toggle = useCallback(async (scope: string, featureKey: string, next: boolean, featureLabel?: string) => {
    const cleanedReason = reason.trim()
    if (cleanedReason.length < 3) {
      toast.error('Enter a reason for this change (at least 3 characters)')
      return
    }
    if (scope === 'global' && typeof window !== 'undefined' && typeof window.confirm === 'function') {
      if (!window.confirm(
        `Turn "${featureLabel ?? featureKey}" ${next ? 'on' : 'off'} globally? This affects every plan and account role.`,
      )) return
    }
    const cellId = `${scope}:${featureKey}`
    if (!pendingRef.current.acquire(cellId)) return
    const readCell = (fresh: AdminEntitlementsState) => scope === 'global'
      ? fresh.global_disabled[featureKey] !== true
      : scope.startsWith('role:') ? fresh.role_matrix?.[scope.slice(5)]?.[featureKey]
        : fresh.matrix[scope]?.[featureKey]
    let previous: boolean | undefined
    let confirmed = false
    setState((cur) => {
      previous = cur ? readCell(cur) : undefined
      return patchEntitlementCell(cur, scope, featureKey, next)
    })
    markBusy(cellId)
    try {
      const fresh = scope === 'global'
        ? await apiClient.updateKillSwitch(featureKey, !next, cleanedReason, next)
        : scope.startsWith('role:')
          ? await apiClient.updateRoleCell(scope.slice(5) as EntitlementRole, featureKey, next, cleanedReason, !next)
          : await apiClient.updateMatrixCell(scope, featureKey, next, cleanedReason, !next)
      confirmed = true
      if (mounted.current) setState((cur) => patchEntitlementCell(cur, scope, featureKey, readCell(fresh) === true))
    } catch (err) {
      if (!mounted.current) return
      // A timeout can occur after a successful write. Re-read authoritative state
      // instead of assuming the old permission is still stored.
      try {
        const fresh = await apiClient.getAdminEntitlements()
        confirmed = true
        if (mounted.current) setState((cur) => patchEntitlementCell(cur, scope, featureKey, readCell(fresh) === true))
        toast.error(err instanceof Error && err.message.includes('409')
          ? 'This permission changed elsewhere. The switch was refreshed; review it before retrying.'
          : 'The update could not be confirmed. The switch was refreshed from the server.')
      } catch {
        if (mounted.current) {
          // Neither the write nor the re-read was confirmed. Revert only if the
          // optimistic value is still present, and do not invalidate global
          // entitlements from an unconfirmed change.
          setState((cur) => cur && readCell(cur) === next
            ? patchEntitlementCell(cur, scope, featureKey, previous === true)
            : cur)
          setError('Could not verify the saved permission. Reload this page before making more changes.')
        }
      }
    } finally {
      pendingRef.current.release(cellId)
      if (mounted.current) clearBusy(cellId)
      if (confirmed) window.dispatchEvent(new Event('latexy:entitlements-updated'))
    }
  }, [markBusy, clearBusy, reason])

  if (loading) return <RowsSkeleton rows={8} />
  if (error) {
    return (
      <div className="space-y-3">
        <InlineError message={error} />
        <button
          type="button"
          onClick={() => {
            setLoading(true)
            setError(null)
            apiClient.getAdminEntitlements()
              .then((fresh) => setState(fresh))
              .catch((err: unknown) => setError(err instanceof Error ? err.message : String(err)))
              .finally(() => setLoading(false))
          }}
          className="rounded-[var(--radius-md)] border border-line px-3 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
        >
          Reload permissions
        </button>
      </div>
    )
  }
  if (!state) return null

  const families = planView === 'roles' ? (state.roles ?? []) : planView === 'skus' ? (state.plan_keys ?? state.plan_families) : state.plan_families
  const categories = [...new Set(state.registry.map((feature) => feature.category))]
  const visibleCount = filteredFeatures.length
  const controlCounts = registryControlCounts(state.registry)

  return (
    <div className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
      <div className="space-y-4 border-b border-line p-4">
        <div className="rounded-[var(--radius-md)] border border-line bg-bg/40 p-3">
          <label className="block text-[11px] text-fg-2">
            Reason for permission changes
            <input
              value={reason}
              onChange={(event) => setReason(event.target.value)}
              maxLength={1000}
              placeholder="Ticket or incident reference (required)"
              className="mt-1 w-full rounded border border-line bg-bg px-3 py-2 text-xs text-fg"
            />
          </label>
          <p className="mt-1 text-[10px] text-fg-3">
            Required for every global, plan and account-role switch. Each change records this reason with its old and new
            values in the immutable change history.
          </p>
        </div>
        <div>
          <h2 className="font-semibold text-fg">Capability inventory</h2>
          <p className="mt-1 text-xs text-fg-3">Control product capabilities, child operations and parent feature groups. Switches show stored permissions; effective use also requires every ancestor. Global, plan and account-role restrictions all apply. Parent restrictions always apply to their children.</p>
        </div>
        <div className="flex flex-wrap gap-3">
          <input type="search" aria-label="Search capabilities" placeholder="Search features, IDs, or descriptions…" value={query} onChange={(event) => setQuery(event.target.value)} className="min-w-48 flex-1 rounded-md border border-line bg-bg px-3 py-2 text-sm text-fg" />
          <select aria-label="Capability category" value={categoryFilter} onChange={(event) => setCategoryFilter(event.target.value)} className="rounded-md border border-line bg-bg px-3 py-2 text-sm text-fg">
            <option value="all">All categories</option>
            {categories.map((category) => <option key={category} value={category}>{categoryLabel(category)}</option>)}
          </select>
          <select aria-label="Capability control type" value={kindFilter} onChange={(event) => setKindFilter(event.target.value)} className="rounded-md border border-line bg-bg px-3 py-2 text-sm text-fg">
            <option value="all">All capabilities</option><option value="controlled">Controllable</option><option value="always-on">Always on</option><option value="groups">Parent groups</option><option value="products">Audited products</option><option value="subfeatures">Child operations</option>
          </select>
        </div>
        <div className="flex flex-wrap items-center justify-between gap-3">
          <p role="status" className="text-xs text-fg-3">{visibleCount === 0 ? `0 of ${state.registry.length} capabilities` : `Showing ${pagination.start + 1}-${pagination.end} of ${visibleCount} matching capabilities (${state.registry.length} total)`}{' · '}{controlCounts.product} audited products{' · '}{controlCounts.subfeature} child operations{' · '}{controlCounts.parent} parent groups</p>
          <div className="flex gap-2" role="group" aria-label="Permission control scope">
            <button type="button" aria-pressed={planView === 'families'} onClick={() => setPlanView('families')} className={`rounded-md border px-3 py-1.5 text-xs ${planView === 'families' ? 'border-accent text-accent-strong' : 'border-line text-fg-3'}`}>Family defaults</button>
            <button type="button" aria-pressed={planView === 'skus'} onClick={() => setPlanView('skus')} className={`rounded-md border px-3 py-1.5 text-xs ${planView === 'skus' ? 'border-accent text-accent-strong' : 'border-line text-fg-3'}`}>Individual plans</button>
            {state.roles?.length ? <button type="button" aria-pressed={planView === 'roles'} onClick={() => setPlanView('roles')} className={`rounded-md border px-3 py-1.5 text-xs ${planView === 'roles' ? 'border-accent text-accent-strong' : 'border-line text-fg-3'}`}>Account roles</button> : null}
          </div>
        </div>
        <nav aria-label="Capability pages" className="flex flex-wrap items-center justify-between gap-3 border-t border-line pt-3">
          <p className="text-xs text-fg-3">
            {filteredFeatures.length === 0
              ? 'No matching capabilities'
              : `Page ${pagination.page + 1} of ${pagination.pageCount}`}
          </p>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => setPage(pagination.page - 1)}
              disabled={pagination.page === 0}
              className="rounded-md border border-line px-3 py-1.5 text-xs font-medium text-fg-2 transition hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Previous
            </button>
            <button
              type="button"
              onClick={() => setPage(pagination.page + 1)}
              disabled={pagination.page >= pagination.pageCount - 1}
              className="rounded-md border border-line px-3 py-1.5 text-xs font-medium text-fg-2 transition hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-40"
            >
              Next
            </button>
          </div>
        </nav>
        {planView === 'roles' && <p className="text-xs text-fg-3">Anonymous visitors, users, support and admins have separate restrictions. Admins do not bypass product permissions. Document and workspace owner/editor/viewer permissions remain separate. Plan restrictions also still apply.</p>}
        {planView === 'skus' && <p className="text-xs text-fg-3">Individual plan switches add restrictions to family defaults. Turning a plan on cannot override a disabled family, parent, or global switch.</p>}
      </div>
      <div className="max-h-[70vh] overflow-auto">
        <table className="w-full min-w-[800px] border-collapse text-sm">
          <thead>
            <tr className="sticky top-0 z-20 bg-bg/95 backdrop-blur">
              <th className="sticky left-0 z-30 w-[280px] min-w-[280px] bg-bg/95 px-4 py-3 text-left text-[11px] font-semibold uppercase tracking-wider text-fg-2">
                Feature
              </th>
              <th className="min-w-[68px] px-3 py-3 text-center text-[11px] font-semibold uppercase tracking-wider text-accent-strong">
                Global
              </th>
              {families.map((fam) => (
                <th
                  key={fam}
                  className="min-w-[68px] px-3 py-3 text-center text-[11px] font-semibold uppercase tracking-wider text-fg-2"
                >
                  {fam.replace(/_/g, ' ')}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visibleCount === 0 && <tr><td colSpan={families.length + 2} className="p-8 text-center text-fg-3">No capabilities match these filters.</td></tr>}
            {pagedGrouped.map(({ category, features }) => (
              <FragmentGroup
                key={category}
                category={category}
                colSpan={families.length + 2}
                features={features}
                state={state}
                families={families}
                busyCells={busyCells}
                roleView={planView === 'roles'}
                onToggleGlobal={(key, next, label) => toggle('global', key, next, label)}
                onToggleCell={(scope, key, next) => toggle(scope, key, next)}
              />
            ))}
          </tbody>
        </table>
      </div>
      <p className="border-t border-line px-4 py-3 text-[11px] text-fg-3">
        Switches show stored permissions; effective access also depends on parent, family and account-role permissions.
        A global switch off disables a capability for every plan and role. Security, recovery and baseline data access stay available.
      </p>
    </div>
  )
}

function FragmentGroup({
  category,
  colSpan,
  features,
  state,
  families,
  busyCells,
  roleView,
  onToggleGlobal,
  onToggleCell,
}: {
  category: string
  colSpan: number
  features: AdminEntitlementsState['registry']
  state: AdminEntitlementsState
  families: string[]
  busyCells: ReadonlySet<string>
  roleView: boolean
  onToggleGlobal: (featureKey: string, next: boolean, label?: string) => void
  onToggleCell: (family: string, featureKey: string, next: boolean) => void
}) {
  return (
    <>
      <tr>
        <th
          colSpan={colSpan}
          scope="colgroup"
          className="sticky left-0 bg-surface-2 px-4 py-2 text-left text-[10px] font-semibold uppercase tracking-[0.2em] text-fg-3"
        >
          {categoryLabel(category)}
        </th>
      </tr>
      {features.map((feat, idx) => {
        const globalOn = state.global_disabled[feat.key] !== true
        const globalBlocker = entitlementBlocker(state, feat)
        const rowDisabled = feat.gateable && Boolean(globalBlocker)
        return (
          <tr
            key={feat.key}
            className={`group border-t border-line transition-colors hover:bg-surface-2 ${
              idx % 2 === 1 ? 'bg-surface-2/40' : ''
            } ${rowDisabled ? 'opacity-50' : ''}`}
          >
            <td className="sticky left-0 z-10 w-[280px] min-w-[280px] bg-surface px-4 py-3 group-hover:bg-surface-2">
              <div className="flex items-center gap-2">
                <span className="text-sm text-fg">{feat.label}</span>
                {entitlementControlKind(feat) === 'subfeature' && <span className="rounded bg-accent-soft px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-accent-strong">child operation</span>}
                {!feat.gateable && (
                  <span className="rounded bg-ok/10 px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-ok">
                    always on
                  </span>
                )}
              </div>
              <p className="mt-1 text-[10px] text-fg-3">{feat.inventory_id ? `${feat.inventory_id} · ` : feat.product_inventory_id ? `${feat.product_inventory_id} child · ` : ''}{feat.key}</p>
              {feat.description && <p className="mt-1 max-w-md text-[11px] font-normal leading-relaxed text-fg-3">{feat.description}</p>}
              {feat.parent_key && <p className="mt-1 text-[10px] text-fg-3">Requires: {entitlementAncestryLabels(state, feat)}</p>}
              {feat.always_on_reason && <p className="mt-1 text-[11px] text-ok">{feat.always_on_reason}</p>}
              {globalBlocker && <p className="mt-1 text-[10px] text-warn">{globalBlocker}</p>}
            </td>

            {/* Global kill-switch */}
            <td className="px-3 py-3 text-center">
              {feat.gateable ? (
                <div className="inline-flex min-h-[40px] items-center justify-center px-1">
                  <Switch
                    enabled={globalOn}
                    busy={busyCells.has(`global:${feat.key}`)}
                    onClick={() => onToggleGlobal(feat.key, !globalOn, feat.label)}
                    label={`${feat.label} global kill-switch`}
                    description={globalBlocker ?? 'Stored global permission; plan and role restrictions still apply'}
                  />
                </div>
              ) : (
                <AlwaysOnDot reason={feat.always_on_reason} />
              )}
            </td>

            {/* Per-plan cells */}
            {families.map((fam) => {
              const scope = roleView ? `role:${fam}` : fam
              const cellOn = (roleView ? state.role_matrix?.[fam]?.[feat.key] : state.matrix[fam]?.[feat.key]) === true
              const blocker = entitlementBlocker(state, feat, roleView ? undefined : fam, roleView ? fam : undefined)
              if (!feat.gateable) {
                return (
                  <td key={fam} className="px-3 py-3 text-center">
                    <AlwaysOnDot reason={feat.always_on_reason} />
                  </td>
                )
              }
              return (
                <td key={fam} className="px-3 py-3 text-center">
                  <div title={blocker ?? 'Allowed by this scope; other plan and role restrictions still apply'} className="inline-flex min-h-[40px] flex-col items-center justify-center gap-1 px-1">
                    <Switch
                      enabled={cellOn}
                      busy={busyCells.has(`${scope}:${feat.key}`)}
                      onClick={() => onToggleCell(scope, feat.key, !cellOn)}
                      label={`${feat.label} for ${roleView ? 'role ' : ''}${fam}`}
                      description={blocker ?? 'Allowed by this scope; other plan and role restrictions still apply'}
                    />
                    {blocker && cellOn && <span className="text-[9px] text-warn">Inherited off</span>}
                  </div>
                </td>
              )
            })}
          </tr>
        )
      })}
    </>
  )
}

function AlwaysOnDot({ reason }: { reason?: string | null }) {
  return (
    <span
      role="img"
      title={reason ?? 'Always on'}
      className="inline-block h-2.5 w-2.5 rounded-full bg-ok/70 align-middle"
      aria-label="Always on"
    />
  )
}

// ── Tab 3: users & roles ──────────────────────────────────────────────────────

const ROLES: UserRole[] = ['user', 'support', 'admin', 'legal']
const PAGE_SIZE = 20

// A pasted user UUID or Dodo provider ID (pay_/sub_/chk_/sess_/ref_) is resolved
// as an exact identifier lookup; everything else stays a free-text email/name
// search. Restricting the provider prefixes keeps names containing an
// underscore (e.g. "John_Doe") on the name-search path. The backend's `id`
// parameter is deliberately more permissive so new provider prefixes can be
// looked up without a frontend deploy.
const UUID_LIKE_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const PROVIDER_ID_LIKE_RE = /^(?:pay|sub|chk|sess|ref)_[A-Za-z0-9_-]{1,200}$/i

function isIdentifier(value: string): boolean {
  return UUID_LIKE_RE.test(value) || PROVIDER_ID_LIKE_RE.test(value)
}

function UsersTab({ canAdmin }: { canAdmin: boolean }) {
  const [query, setQuery] = useState('')
  const [debounced, setDebounced] = useState('')
  const [users, setUsers] = useState<AdminUser[] | null>(null)
  const [total, setTotal] = useState(0)
  const [offset, setOffset] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [savingId, setSavingId] = useState<string | null>(null)
  const [selectedUserId, setSelectedUserId] = useState<string | null>(null)

  // Receipt lookups deep-link into the customer's payment timeline. Read the
  // target after mount so server and client render the same initial state.
  useEffect(() => {
    const requested = new URLSearchParams(window.location.search).get('user')
    if (requested) setSelectedUserId(requested)
  }, [])

  // debounce the search box → resets pagination
  useEffect(() => {
    const t = setTimeout(() => {
      setDebounced(query.trim())
      setOffset(0)
    }, 300)
    return () => clearTimeout(t)
  }, [query])

  useEffect(() => {
    if (!selectedUserId) return
    const frame = window.requestAnimationFrame(() => {
      const panel = document.getElementById('admin-user-360')
      panel?.scrollIntoView({ behavior: 'smooth', block: 'start' })
      panel?.focus({ preventScroll: true })
    })
    return () => window.cancelAnimationFrame(frame)
  }, [selectedUserId])

  useEffect(() => {
    // `stale` guards against out-of-order responses: if the query/offset changes
    // (or the component unmounts) before this request resolves, its result is
    // discarded so the latest request always wins.
    let stale = false
    setLoading(true)
    setError(null)
    const trimmed = debounced.trim()
    const asId = trimmed && isIdentifier(trimmed) ? trimmed : undefined
    apiClient
      .getAdminUsers({
        q: asId ? undefined : trimmed || undefined,
        id: asId,
        limit: PAGE_SIZE,
        offset,
      })
      .then((data) => {
        if (stale) return
        setUsers(data.users)
        setTotal(data.total)
      })
      .catch((err: unknown) => {
        if (stale) return
        setError(err instanceof Error ? err.message : String(err))
      })
      .finally(() => {
        if (!stale) setLoading(false)
      })
    return () => {
      stale = true
    }
  }, [debounced, offset])

  const changeRole = async (user: AdminUser, role: UserRole) => {
    if (role === user.role) return
    // Legal grants and admin<->legal moves require a second admin approval,
    // matching the backend maker-checker rule for every admin/legal target.
    const promotingToAdmin = role === 'admin' && user.role !== 'admin'
    const requiresApproval = role === 'admin' || role === 'legal'
    let approvalId: string | undefined
    if (requiresApproval) {
      const input = window.prompt(
        role === 'admin'
          ? 'Promoting a user to admin requires a second admin approval. Paste the approval ID from the Approvals tab:'
          : 'Granting the legal role (or moving between admin and legal) requires a second admin approval. Paste the approval ID from the Approvals tab:',
      )
      if (!input?.trim()) return
      approvalId = input.trim()
    }
    if (!window.confirm(`Change ${user.email} from ${user.role} to ${role}?`)) return
    setSavingId(user.id)
    try {
      const updated = await apiClient.updateUserRole(user.id, role, {
        approvalId,
        reason: requiresApproval ? 'Promotion approved by a second admin' : undefined,
      })
      setUsers((prev) => prev?.map((u) => (u.id === user.id ? updated : u)) ?? null)
      toast.success(`${updated.email} is now ${updated.role}`)
      window.dispatchEvent(new Event('latexy:account-role-updated'))
      window.dispatchEvent(new Event('latexy:entitlements-updated'))
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err)
      if (msg.includes('last_admin') || msg.toLowerCase().includes('last remaining admin')) {
        toast.error('Cannot demote the last remaining admin.')
      } else if (msg.includes('last_legal') || msg.toLowerCase().includes('last legal')) {
        toast.error('Cannot demote the last legal account while active legal holds exist.')
      } else if (msg.toLowerCase().includes('approval')) {
        toast.error(msg)
      } else {
        toast.error('Failed to update role')
      }
    } finally {
      setSavingId(null)
    }
  }

  const closeUser360 = () => {
    const closingId = selectedUserId
    setSelectedUserId(null)
    if (!closingId) return
    window.requestAnimationFrame(() => {
      document.querySelector<HTMLButtonElement>(`[data-user-360="${closingId}"]`)?.focus()
    })
  }

  const page = Math.floor(offset / PAGE_SIZE) + 1
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE))

  return (
    <div>
      <div className="mb-4">
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search by email, name, or user/payment/subscription/refund ID…"
          aria-label="Search users"
          className="w-full rounded-[var(--radius-md)] border border-line bg-surface px-4 py-2.5 text-sm text-fg placeholder:text-fg-3 focus:border-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ring-offset-bg sm:max-w-sm"
        />
        <p className="mt-1.5 text-xs text-fg-3">
          Paste a user UUID or a Dodo payment, subscription, checkout, or refund ID for an exact
          lookup. Email and name searches stay substring-based.
        </p>
      </div>

      {loading ? (
        <RowsSkeleton rows={6} />
      ) : error ? (
        <InlineError message={error} />
      ) : !users || users.length === 0 ? (
        <div className="rounded-[var(--radius-lg)] border border-line bg-surface px-6 py-16 text-center">
          <p className="text-sm font-medium text-fg-2">No users found</p>
          <p className="mt-1 text-xs text-fg-3">
            {debounced ? `No matches for “${debounced}”.` : 'No users to display.'}
          </p>
        </div>
      ) : (
        <div className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
          <div className="overflow-x-auto">
            <table className="w-full min-w-[560px] border-collapse text-sm">
              <thead>
                <tr className="border-b border-line text-[11px] uppercase tracking-wider text-fg-3">
                  <th className="sticky left-0 z-10 min-w-[220px] bg-bg px-4 py-3 text-left font-semibold">User</th>
                  <th className="min-w-[90px] px-4 py-3 text-left font-semibold">Plan</th>
                  <th className="min-w-[130px] px-4 py-3 text-left font-semibold">Role</th>
                  <th className="min-w-[90px] px-4 py-3 text-left font-semibold">Support</th>
                </tr>
              </thead>
              <tbody>
                {users.map((u, idx) => (
                  <tr
                    key={u.id}
                    className={`group border-t border-line ${idx % 2 === 1 ? 'bg-surface-2/40' : ''}`}
                  >
                    <td className="sticky left-0 z-10 min-w-[220px] bg-bg px-4 py-3">
                      <div className="flex items-center gap-2">
                        <span className="truncate text-sm font-medium text-fg">{u.email}</span>
                        {u.email_verified && (
                          <span
                            title="Email verified"
                            className="rounded bg-ok/10 px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-ok"
                          >
                            verified
                          </span>
                        )}
                        {u.pii_masked && (
                          <span
                            title="Email and name are masked. Use User 360 to reveal one field with an audited reason."
                            className="rounded bg-surface-2 px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-fg-3"
                          >
                            PII masked
                          </span>
                        )}
                      </div>
                      {u.name && <p className="mt-0.5 text-xs text-fg-3">{u.name}</p>}
                    </td>
                    <td className="px-4 py-3">
                      <span className="rounded-[var(--radius-md)] border border-line bg-surface-2 px-2 py-0.5 text-xs text-fg-2">
                        {u.subscription_plan ?? 'free'}
                      </span>
                    </td>
                    <td className="px-4 py-3">
                      {canAdmin ? (
                        <select
                          value={u.role}
                          disabled={savingId === u.id}
                          onChange={(e) => changeRole(u, e.target.value as UserRole)}
                          aria-label={`Role for ${u.email}`}
                          className="min-h-[40px] rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-sm text-fg focus:border-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ring-offset-bg disabled:opacity-50"
                        >
                          {ROLES.map((r) => (
                            <option key={r} value={r}>
                              {r}
                            </option>
                          ))}
                        </select>
                      ) : (
                        <span className="text-xs text-fg-3">{u.role}</span>
                      )}
                    </td>
                    <td className="px-4 py-3">
                      <button
                        type="button"
                        data-user-360={u.id}
                        aria-expanded={selectedUserId === u.id}
                        aria-controls="admin-user-360"
                        onClick={() => setSelectedUserId(u.id)}
                        className="rounded-[var(--radius-md)] border border-line px-2.5 py-1.5 text-xs font-medium text-fg-2 hover:bg-surface-2"
                      >
                        View 360
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="flex items-center justify-between border-t border-line px-4 py-3">
            <p className="text-xs text-fg-3">
              {total} user{total === 1 ? '' : 's'} · page {page} of {pageCount}
            </p>
            <div className="flex gap-2">
              <button
                onClick={() => setOffset((o) => Math.max(0, o - PAGE_SIZE))}
                disabled={offset === 0}
                className="rounded-[var(--radius-md)] border border-line px-3 py-1 text-xs font-medium text-fg-2 transition hover:border-line-2 hover:text-fg disabled:cursor-not-allowed disabled:opacity-40"
              >
                Previous
              </button>
              <button
                onClick={() => setOffset((o) => o + PAGE_SIZE)}
                disabled={offset + PAGE_SIZE >= total}
                className="rounded-[var(--radius-md)] border border-line px-3 py-1 text-xs font-medium text-fg-2 transition hover:border-line-2 hover:text-fg disabled:cursor-not-allowed disabled:opacity-40"
              >
                Next
              </button>
            </div>
          </div>
        </div>
      )}
      {selectedUserId && (
        <div id="admin-user-360" tabIndex={-1} className="mt-5 scroll-mt-6 focus:outline-none">
          <AdminUserDetail
            key={selectedUserId}
            userId={selectedUserId}
            canAdmin={canAdmin}
            onClose={closeUser360}
          />
        </div>
      )}
    </div>
  )
}

// ── Shared UI bits ────────────────────────────────────────────────────────────

function RowsSkeleton({ rows }: { rows: number }) {
  return (
    <div role="status" aria-busy="true" aria-label="Loading admin data" className="space-y-3">
      {Array.from({ length: rows }).map((_, i) => (
        <div
          key={i}
          className="h-16 animate-pulse rounded-[var(--radius-lg)] border border-line bg-surface"
        />
      ))}
    </div>
  )
}

function InlineError({ message }: { message: string }) {
  return (
    <div role="alert" className="rounded-[var(--radius-lg)] border border-err/20 bg-err/[0.06] px-5 py-4">
      <p className="text-sm font-medium text-err">Failed to load</p>
      <p className="mt-1 text-xs text-err/70">{message}</p>
    </div>
  )
}

// ── Page shell ────────────────────────────────────────────────────────────────

export default function AdminPage() {
  const { role, loading, error, refresh, scopeKey } = useAccountRole()
  if (loading) return <div role="status" className="flex min-h-[60vh] items-center justify-center">Checking admin access…</div>
  if (error) return <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 px-4 text-center">
    <p role="alert" className="text-sm text-err">{error}</p>
    <button type="button" onClick={refresh} className="rounded-md border border-line px-4 py-2 text-sm">Retry</button>
  </div>
  if (role !== 'admin' && role !== 'support') return <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3">
    <p className="text-lg font-semibold text-fg-2">Not authorized</p>
    <p className="text-sm text-fg-3">
      Support or admin access required. Legal accounts use the counsel console at /legal; ask an
      administrator to grant the right role.
    </p>
  </div>
  // Changing identity remounts every private tab before it can display old data.
  return <AuthorizedAdminPage key={`${scopeKey}:${role}`} role={role} />
}

function AuthorizedAdminPage({ role }: { role: 'support' | 'admin' }) {
  const canAdmin = role === 'admin'
  const tabs = canAdmin ? ADMIN_TABS : SUPPORT_TABS
  const [tab, setTab] = useState<TabId>(canAdmin ? 'matrix' : 'customers')
  const [queueLoaded, setQueueLoaded] = useState(false)
  const [analyticsDays, setAnalyticsDays] = useState<number>(30)
  const [appliedView, setAppliedView] = useState<{
    id: string
    name: string
    filters: Record<string, unknown>
  } | null>(null)
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([])

  useEffect(() => {
    const requested = new URLSearchParams(window.location.search).get('tab')
    const params = new URLSearchParams(window.location.search)
    if (requested && (canAdmin ? ADMIN_TABS : SUPPORT_TABS).some((item) => item.id === requested)) {
      setTab(requested as TabId)
    }
    const requestedDays = Number(params.get('days'))
    if (Number.isInteger(requestedDays) && requestedDays >= 1 && requestedDays <= 365) {
      setAnalyticsDays(requestedDays)
    }
    // The saved view id is enough to rehydrate from the API. This fallback
    // keeps range/filter URL state meaningful if the view was deleted later.
    const filterEntries = Array.from(params.entries()).filter(([key]) => key.startsWith('filter_'))
    if (filterEntries.length > 0) {
      const filters = Object.fromEntries(
        filterEntries.map(([key, value]) => [
          key.slice('filter_'.length),
          value.includes(',') ? value.split(',').filter(Boolean) : value,
        ]),
      )
      setAppliedView({
        id: params.get('view') ?? 'url-view',
        name: params.get('view_name') ?? 'URL view',
        filters,
      })
    }
  }, [canAdmin])

  const applySavedView = useCallback((view: AdminSavedView) => {
    setAppliedView({ id: view.id, name: view.name, filters: view.filters ?? {} })
    setTab(view.scope)
    if (view.range_days) setAnalyticsDays(view.range_days)
    const params = new URLSearchParams(window.location.search)
    params.set('tab', view.scope)
    params.set('view', view.id)
    params.set('view_name', view.name)
    if (view.range_days) params.set('days', String(view.range_days))
    else params.delete('days')
    for (const key of Array.from(params.keys())) {
      if (key.startsWith('filter_')) params.delete(key)
    }
    for (const [key, value] of Object.entries(view.filters ?? {})) {
      params.set(`filter_${key}`, Array.isArray(value) ? value.join(',') : String(value))
    }
    window.history.replaceState(null, '', `${window.location.pathname}?${params.toString()}${window.location.hash}`)
  }, [])

  const handleAnalyticsDays = useCallback((days: number) => {
    setAnalyticsDays(days)
    const params = new URLSearchParams(window.location.search)
    params.set('days', String(days))
    window.history.replaceState(null, '', `${window.location.pathname}?${params.toString()}${window.location.hash}`)
  }, [])

  const savedViewScope = canAdmin ? asSavedViewScope(tab) : null

  useEffect(() => {
    const hash = window.location.hash
    if (!hash) return
    const frame = window.requestAnimationFrame(() => {
      document.getElementById(hash.slice(1))?.scrollIntoView({ block: 'start' })
    })
    return () => window.cancelAnimationFrame(frame)
  }, [tab])

  const onTabKeyDown = (e: React.KeyboardEvent, index: number) => {
    if (e.key !== 'ArrowRight' && e.key !== 'ArrowLeft') return
    e.preventDefault()
    const dir = e.key === 'ArrowRight' ? 1 : -1
    const next = (index + dir + tabs.length) % tabs.length
    setTab(tabs[next].id)
    tabRefs.current[next]?.focus()
  }


  return (
    <div className="mx-auto max-w-7xl px-4 py-12">
      <div className="mb-6 flex flex-wrap items-end justify-between gap-3">
        <div>
          <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Admin</p>
          <h1 className="mt-1 text-xl font-semibold text-fg">Control Plane</h1>
        </div>
        {canAdmin && (
          <Link
            href="/admin/tenant"
            className="rounded-[var(--radius-md)] border border-line-2 px-4 py-2 text-xs text-fg hover:bg-surface-2"
          >
            Tenant administration
          </Link>
        )}
      </div>

      {/* Tab list */}
      <div
        role="tablist"
        aria-label="Admin sections"
        className="mb-8 inline-flex max-w-full flex-wrap gap-1 rounded-[var(--radius-lg)] border border-line bg-surface p-1"
      >
        {tabs.map((t, i) => {
          const active = tab === t.id
          return (
            <button
              key={t.id}
              ref={(el) => {
                tabRefs.current[i] = el
              }}
              role="tab"
              id={`admin-tab-${t.id}`}
              aria-selected={active}
              aria-controls={`admin-panel-${t.id}`}
              tabIndex={active ? 0 : -1}
              onClick={() => setTab(t.id)}
              onKeyDown={(e) => onTabKeyDown(e, i)}
              className={`rounded-[var(--radius-md)] px-4 py-2 text-sm font-medium transition focus:outline-none focus-visible:ring-2 focus-visible:ring-accent ring-offset-bg ${
                active
                  ? 'bg-accent-soft text-accent-strong'
                  : 'text-fg-2 hover:bg-surface-2 hover:text-fg'
              }`}
            >
              {t.label}
            </button>
          )
        })}
      </div>

      {savedViewScope && (
        <AdminLazyMount label="Loading saved views when near view…">
          <AdminSavedViewsBar
            key={savedViewScope}
            scope={savedViewScope}
            onApply={applySavedView}
            onManage={() => setTab('views')}
          />
        </AdminLazyMount>
      )}

      <AdminViewAs canAdmin={canAdmin} />

      <div
        role="tabpanel"
        id={`admin-panel-${tab}`}
        aria-labelledby={`admin-tab-${tab}`}
        tabIndex={0}
        className="focus:outline-none"
      >
        {tab === 'analytics' && (
          <div className="space-y-6">
            <AdminAnalytics
              key={appliedView?.id ?? 'default-analytics'}
              initialDays={analyticsDays}
              savedViewName={appliedView?.name ?? null}
              savedViewFilters={appliedView?.filters ?? {}}
              onDaysChange={handleAnalyticsDays}
            />
            <AdminLazyMount label="Loading ATS score distribution when near view…">
              <AdminAtsScoreDistribution />
            </AdminLazyMount>
            <AdminLazyMount label="Loading ATS coverage when near view…">
              <AdminAtsCoverage />
            </AdminLazyMount>
            <AdminLazyMount label="Loading document complexity when near view…">
              <AdminDocumentComplexity />
            </AdminLazyMount>
            <AdminLazyMount
              sectionIds={[
                'admin-alerts-heading',
                'admin-attention-heading',
                'admin-stuck-jobs',
                'admin-stuck-jobs-heading',
                'admin-queues-heading',
                'admin-dlq-heading',
                'admin-provider-status-heading',
                'admin-worker-health-heading',
              ]}
              label="Loading operations monitors when near view…"
            >
              <AdminOperations />
            </AdminLazyMount>
            <AdminLazyMount label="Loading consent analytics when near view…">
              <AdminConsentAnalytics days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount label="Loading changelog adoption when near view…">
              <AdminChangelogAdoption />
            </AdminLazyMount>
            <AdminLazyMount label="Loading localization analytics when near view…">
              <AdminLocalization days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount label="Loading path analysis when near view…">
              <AdminPathAnalysis days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['posthog-insights-heading']} label="Loading PostHog insights when near view…">
              <AdminPostHogInsights days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['posthog-notebooks-heading']} label="Loading notebook links when near view…">
              <AdminNotebookLinks />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['posthog-hogql-heading']} label="Loading HogQL query panel when near view…">
              <AdminHogQLQuery days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['posthog-embeds-heading']} label="Loading PostHog embeds when near view…">
              <AdminPostHogEmbeds />
            </AdminLazyMount>
            <AdminLazyMount label="Loading compile latency when near view…">
              <AdminCompileLatency days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount label="Loading AI latency and retries when near view…">
              <AdminAiLatencyRetry days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount label="Loading AI fallbacks when near view…">
              <AdminAiFallbacks days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount label="Loading AI prompt versions when near view…">
              <AdminAiPromptVersions days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount label="Loading compile errors when near view…">
              <AdminCompileErrors days={analyticsDays} />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['admin-activity-feed']} label="Loading live activity when near view…">
              <AdminActivityFeed />
            </AdminLazyMount>
          </div>
        )}
        {tab === 'operations' && (
          <AdminLazyMount sectionIds={['admin-incident-timeline']} label="Loading incident timeline when near view…">
            <AdminIncidentTimeline />
          </AdminLazyMount>
        )}
        {tab === 'operations' && (
          <div className="mt-6 space-y-6">
            {canAdmin && (
              <AdminLazyMount sectionIds={['posthog-cdp-heading']} label="Loading PostHog CDP status when near view…">
                <AdminPostHogCdp />
              </AdminLazyMount>
            )}
            <AdminLazyMount sectionIds={['admin-provider-status-heading']} label="Loading provider status when near view…">
              <AdminProviderStatus />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['admin-credential-health-heading']} label="Loading credential health when near view…">
              <AdminCredentialHealth />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['admin-rate-limit-dashboard', 'admin-rate-limit-heading']} label="Loading rate-limit dashboard when near view…">
              <AdminRateLimitDashboard />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['artifact-lifecycle-heading']} label="Loading artifact lifecycle when near view…">
              <AdminArtifactLifecycle />
            </AdminLazyMount>
            <AdminLazyMount sectionIds={['retention-controls-heading']} label="Loading retention controls when near view…">
              <AdminRetentionControls />
            </AdminLazyMount>
            {canAdmin && (
              <section>
                <div className="mb-4">
                  <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">System</p>
                  <h2 className="mt-1 text-xl font-semibold text-fg">Job Queue</h2>
                </div>
                <div id="admin-job-queue" className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
                  {queueLoaded ? (
                    <JobQueue maxJobs={50} showFilters showSearch />
                  ) : (
                    <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
                      <p className="text-sm text-fg-2">
                        Loading the job queue queries <code>/jobs/health</code> and the queue endpoints. Load it on demand to keep this tab fast.
                      </p>
                      <button
                        type="button"
                        onClick={() => setQueueLoaded(true)}
                        className="shrink-0 rounded-md border border-line px-4 py-2 text-sm font-medium text-fg hover:bg-surface-2"
                      >
                        Load job queue
                      </button>
                    </div>
                  )}
                </div>
              </section>
            )}
          </div>
        )}
        {tab === 'product' && (
          <div className="space-y-6">
            <AdminCollaboration />
            <AdminCareerAdoption />
            <AdminTenantBranding />
            <AdminAcademicFunnel />
            <AdminIntegrations />
            <AdminProduct />
          </div>
        )}
        {tab === 'feedback' && <AdminFeedbackInbox canAdmin={canAdmin} />}
        {tab === 'feature-requests' && <AdminFeatureRequests />}
        {tab === 'replays' && <AdminReplayBrowser />}
        {tab === 'quality' && (
          <div className="space-y-6">
            <AdminQualityTriage />
            <AdminErrorFeed />
            <AdminTemplateHealth />
            <AdminTemplatePerformance />
            <AdminPdfAccessibility />
          </div>
        )}
        {tab === 'quality' && (
          <div className="mt-6">
            <AdminContentLibraryQuality />
          </div>
        )}
        {tab === 'quality' && (
          <div className="mt-6">
            <AdminOptimizationAcceptance />
          </div>
        )}
        {tab === 'quality' && (
          <div className="mt-6">
            <AdminLinterRules />
          </div>
        )}
        {tab === 'billing' && <AdminBilling />}
        {tab === 'subscriptions' && <AdminSubscriptions />}
        {tab === 'subscriptions' && (
          <div className="mt-8">
            <AdminDunningRecovery />
          </div>
        )}
        {tab === 'receipts' && <AdminReceiptLookup />}
        {tab === 'email' && <AdminEmailHealth />}
        {tab === 'synthetic' && <AdminSyntheticChecks />}
        {tab === 'exports' && <AdminExports />}
        {tab === 'growth' && <AdminGrowth />}
        {tab === 'customers' && <UsersTab canAdmin={canAdmin} />}
        {tab === 'tenants' && <AdminTenantBenchmark />}
        {tab === 'access' && <AdminAccessReview />}
        {tab === 'audit' && (
          <div className="space-y-10">
            <AdminAudit />
            <AdminChangeHistory />
          </div>
        )}
        {tab === 'abuse' && <AdminAbuseQueue />}
        {tab === 'approvals' && <AdminApprovals />}
        {tab === 'privacy' && <AdminGdpr />}
        {tab === 'flags' && <FeatureFlagsTab />}
        {tab === 'experiments' && <AdminExperiments />}
        {tab === 'posthog-surveys' && <AdminPostHogSurveysExperiments />}
        {tab === 'matrix' && <MatrixTab />}
        {tab === 'plans' && <AdminPlanCatalog />}
        {tab === 'surveys' && <AdminSurveys />}
        {tab === 'views' && (
          <AdminLazyMount id="admin-saved-views" label="Loading saved views when near view…">
            <AdminSavedViews onApply={applySavedView} />
          </AdminLazyMount>
        )}
      </div>

    </div>
  )
}
