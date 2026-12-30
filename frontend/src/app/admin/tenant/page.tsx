'use client'

/**
 * Tenant Admin Dashboard — Feature 85E.
 *
 * Lets agency/career-center owners manage their white-label tenant:
 *  - Branding (name, logo URL, primary color)
 *  - Member management (invite by email, list, remove)
 *  - Custom domain + DNS TXT verification
 *  - Aggregate stats (members, resumes, compilations)
 */

import { useEffect, useState, useCallback, useRef, type MutableRefObject } from 'react'
import Link from 'next/link'
import { toast } from 'sonner'
import {
  apiClient,
  type AccountPreferenceRequestContext,
  type CohortSubmission,
  type DomainVerifyResponse,
  type MemberResponse,
  type TenantBenchmarkOptInResponse,
  type TenantCohort,
  type TenantCohortEngagement,
  type TenantDomainHealthHistoryEntry,
  type TenantDomainHealthResponse,
  type TenantDomainHealthStatus,
  type TenantResponse,
  type TenantStats,
  type TenantTrendPeriod,
} from '@/lib/api-client'
import { applyTenantTheme } from '@/lib/tenant-theme'
import TenantOverviewAnalytics from '@/components/admin/TenantOverviewAnalytics'
import TenantCohortEngagementDetail, { TenantCohortProgressSummary } from '@/components/admin/TenantCohortProgress'
import { useRequireAuth } from '@/hooks/useRequireAuth'
import SessionLoadError from '@/components/SessionLoadError'
import TenantBillingPanel from '@/components/admin/TenantBillingPanel'
import { BrandingCompletionChecklist } from '@/components/admin/BrandingCompletionChecklist'
import TenantBenchmarkOptInSection from '@/components/admin/TenantBenchmarkOptInSection'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import { useAccountContentScope, type AccountContentScope } from '@/contexts/AccountContentScope'
import { isConfirmedSessionUnauthorized } from '@/lib/session-authority'

// ── Minimal icon components ───────────────────────────────────────────────────

function Spinner() {
  return (
    <div className="h-5 w-5 animate-spin rounded-full border-2 border-line-2 border-t-accent" />
  )
}

function Badge({ label, color = 'zinc' }: { label: string; color?: string }) {
  return (
    <span
      className={`inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider
        ${color === 'orange' ? 'bg-accent-soft text-accent-strong' : 'bg-surface-2 text-fg-2'}`}
    >
      {label}
    </span>
  )
}

function safeHttpUrl(value: string): string | null {
  try {
    const url = new URL(value)
    return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null
  } catch {
    return null
  }
}

const DOMAIN_HEALTH_LABELS: Record<TenantDomainHealthStatus, string> = {
  not_configured: 'No domain',
  unverified: 'Unverified',
  healthy: 'Healthy',
  stale: 'Stale verification',
  unhealthy: 'Needs attention',
}

const DOMAIN_HEALTH_TONES: Record<TenantDomainHealthStatus, string> = {
  not_configured: 'bg-surface-2 text-fg-2',
  unverified: 'bg-accent-soft text-accent-strong',
  healthy: 'bg-emerald-500/10 text-emerald-500',
  stale: 'bg-amber-500/10 text-amber-600',
  unhealthy: 'bg-err/10 text-err',
}

function formatHealthTimestamp(value: string | null | undefined): string {
  if (!value) return 'Never'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Unknown' : date.toLocaleString()
}

function domainEventLabel(event: TenantDomainHealthHistoryEntry['event_type']): string {
  if (event === 'verified') return 'Verified'
  if (event === 'failed') return 'Check failed'
  if (event === 'error') return 'Check unavailable'
  return 'Domain removed'
}

// ── Main page ─────────────────────────────────────────────────────────────────

type TenantOwnerScope = { ownerId: string | null; generation: number; ready: boolean; recoveryIdentity: object | null; admissionIdentity: object }

export default function TenantAdminPage() {
  const { session, isPending: sessionLoading, isRefetching: sessionRefetching = false, error: sessionError } = useRequireAuth()
  const accountScope = useAccountContentScope()
  const sessionToken = session?.session?.token ?? ''
  const unauthorized = isConfirmedSessionUnauthorized(sessionError)
  const recoveryIdentity = accountScope?.recoveryIdentity ?? null
  const ownerScopeRef = useRef<TenantOwnerScope>({ ownerId: session?.user?.id ?? null, generation: 0, ready: false, recoveryIdentity, admissionIdentity: {} })
  const ownerId = unauthorized ? null : session?.user?.id ?? ((sessionLoading || sessionRefetching || sessionError) ? ownerScopeRef.current.ownerId : null)
  if (ownerId !== ownerScopeRef.current.ownerId || recoveryIdentity !== ownerScopeRef.current.recoveryIdentity) {
    ownerScopeRef.current = { ownerId, generation: ownerScopeRef.current.generation + 1, ready: false, recoveryIdentity, admissionIdentity: {} }
  }
  // Retire old callbacks on every auth snapshot while preserving the private
  // subtree and admitted outcomes for the same recovery identity.
  const admission = useRef({ session, sessionLoading, sessionRefetching, sessionError, accountScope, identity: {} })
  if (admission.current.session !== session || admission.current.sessionLoading !== sessionLoading
    || admission.current.sessionRefetching !== sessionRefetching || admission.current.sessionError !== sessionError
    || admission.current.accountScope !== accountScope) {
    admission.current = { session, sessionLoading, sessionRefetching, sessionError, accountScope, identity: {} }
  }
  ownerScopeRef.current.admissionIdentity = admission.current.identity
  ownerScopeRef.current.ready = Boolean(session?.user && sessionToken && !unauthorized && !sessionLoading && !sessionRefetching && !sessionError
    && Boolean(accountScope?.canAdmit()))
  if (!ownerId) {
    if (sessionError && !unauthorized) return <SessionLoadError area="Tenant management" />
    if (sessionLoading) return <div className="flex min-h-[60vh] items-center justify-center"><Spinner /></div>
    return null
  }
  // Reset private state on confirmed identity changes, including A → B → A.
  // The shared ref also fences retained callbacks before effect cleanup.
  return <TenantAdminContent key={`${ownerId}:${ownerScopeRef.current.generation}`} ownerId={ownerId}
    ownerGeneration={ownerScopeRef.current.generation} ownerScopeRef={ownerScopeRef} admissionIdentity={admission.current.identity}
    accountScope={accountScope} sessionToken={sessionToken} sessionLoading={sessionLoading} sessionReady={ownerScopeRef.current.ready} />
}

function TenantAdminContent({ ownerId, ownerGeneration, ownerScopeRef, admissionIdentity, accountScope, sessionToken, sessionLoading, sessionReady }: {
  ownerId: string; ownerGeneration: number; ownerScopeRef: MutableRefObject<TenantOwnerScope>; admissionIdentity: object; accountScope: AccountContentScope | null; sessionToken: string; sessionLoading: boolean; sessionReady: boolean
}) {
  const mountedRef = useRef(true)
  const isCurrentOwner = useCallback(() => mountedRef.current && ownerScopeRef.current.ownerId === ownerId
    && ownerScopeRef.current.generation === ownerGeneration && Boolean(accountScope?.isCurrent()), [ownerId, ownerGeneration, ownerScopeRef, accountScope])
  const canActForOwner = useCallback(() => isCurrentOwner() && ownerScopeRef.current.ready
    && ownerScopeRef.current.admissionIdentity === admissionIdentity && Boolean(accountScope?.canAdmit()),
  [isCurrentOwner, ownerScopeRef, admissionIdentity, accountScope])
  const requestContext = useCallback((isCurrent: () => boolean = canActForOwner): AccountPreferenceRequestContext => ({
    authToken: sessionToken, isCurrent,
  }), [sessionToken, canActForOwner])
  const { can } = useEntitlements()
  const canRef = useRef(can)
  canRef.current = can
  const canSetup = sessionReady && can('f10')
  const canSetupDomain = sessionReady && can('f11')
  const [tenants, setTenants] = useState<TenantResponse[] | null>(null)
  const [selected, setSelected] = useState<TenantResponse | null>(null)
  const [members, setMembers] = useState<MemberResponse[]>([])
  const [stats, setStats] = useState<TenantStats | null>(null)
  const [cohorts, setCohorts] = useState<TenantCohort[]>([])
  const [cohortSubmissions, setCohortSubmissions] = useState<Record<string, CohortSubmission[]>>({})
  const [cohortEngagement, setCohortEngagement] = useState<Record<string, TenantCohortEngagement>>({})
  const [cohortEngagementLoading, setCohortEngagementLoading] = useState<Record<string, boolean>>({})
  const [cohortEngagementErrors, setCohortEngagementErrors] = useState<Record<string, string>>({})
  const [newCohortName, setNewCohortName] = useState('')
  const [creatingCohort, setCreatingCohort] = useState(false)
  const [inviteCohortId, setInviteCohortId] = useState('')
  const [dnsInfo, setDnsInfo] = useState<DomainVerifyResponse | null>(null)
  const [domainHealth, setDomainHealth] = useState<TenantDomainHealthResponse | null>(null)
  const [domainHealthError, setDomainHealthError] = useState<string | null>(null)
  const [benchmarkOptIn, setBenchmarkOptIn] = useState<TenantBenchmarkOptInResponse | null>(null)
  const [benchmarkOptInLoading, setBenchmarkOptInLoading] = useState(false)
  const [benchmarkOptInError, setBenchmarkOptInError] = useState<string | null>(null)
  const [savingBenchmarkOptIn, setSavingBenchmarkOptIn] = useState(false)
  const [loading, setLoading] = useState(true)
  const [tenantListError, setTenantListError] = useState<string | null>(null)
  const [membersLoading, setMembersLoading] = useState(false)
  const [membersError, setMembersError] = useState<string | null>(null)
  const [statsLoading, setStatsLoading] = useState(false)
  const [statsError, setStatsError] = useState<string | null>(null)
  const [trendPeriod, setTrendPeriod] = useState<TenantTrendPeriod>(30)
  const [saving, setSaving] = useState(false)
  const [savingDomain, setSavingDomain] = useState(false)
  const [verifyingDomain, setVerifyingDomain] = useState(false)
  const tenantPatchPendingRef = useRef(false)
  const [inviteEmail, setInviteEmail] = useState('')
  const [inviteRole, setInviteRole] = useState<'admin' | 'member'>('member')
  const [inviting, setInviting] = useState(false)
  const [canProvisionTenant, setCanProvisionTenant] = useState<boolean | null>(null)

  // Branding form state
  const [name, setName] = useState('')
  const [logoUrl, setLogoUrl] = useState('')
  const [primaryColor, setPrimaryColor] = useState('#19375d')
  const [customDomain, setCustomDomain] = useState('')

  // Create-tenant form
  const [showCreate, setShowCreate] = useState(false)
  const [newName, setNewName] = useState('')
  const [newSlug, setNewSlug] = useState('')
  const [creating, setCreating] = useState(false)
  const safeLogoUrl = safeHttpUrl(logoUrl)
  const detailRequestRef = useRef(0)
  const selectedTenantIdRef = useRef<string | null>(null)

  const selectTenant = useCallback(async (tenant: TenantResponse) => {
    if (!canActForOwner()) return
    const requestId = ++detailRequestRef.current
    selectedTenantIdRef.current = tenant.id
    setSelected(tenant)
    setName(tenant.name)
    setLogoUrl(tenant.logo_url ?? '')
    setPrimaryColor(tenant.primary_color ?? '#19375d')
    setCustomDomain(tenant.custom_domain ?? '')
    setDnsInfo(null)
    setDomainHealth(null)
    setDomainHealthError(null)
    setBenchmarkOptIn(null)
    setBenchmarkOptInError(null)
    setBenchmarkOptInLoading(true)
    setSavingBenchmarkOptIn(false)
    setMembers([])
    setStats(null)
    setCohorts([])
    setCohortSubmissions({})
    setCohortEngagement({})
    setCohortEngagementLoading({})
    setCohortEngagementErrors({})
    setMembersLoading(true)
    setStatsLoading(true)
    setMembersError(null)
    setStatsError(null)
    setTrendPeriod(30)

    const context = requestContext(() => canActForOwner() && requestId === detailRequestRef.current
      && selectedTenantIdRef.current === tenant.id)
    const [membersResult, statsResult, cohortsResult, healthResult, benchmarkOptInResult] = await Promise.allSettled([
      apiClient.listTenantMembers(tenant.id, context),
      apiClient.getTenantStats(tenant.id, context),
      apiClient.listTenantCohorts(tenant.id, context),
      apiClient.getTenantDomainHealth(tenant.id, context),
      apiClient.getTenantBenchmarkOptIn(tenant.id, context),
    ])
    if (!isCurrentOwner() || requestId !== detailRequestRef.current) return

    if (membersResult.status === 'fulfilled') {
      setMembers(membersResult.value)
    } else {
      setMembersError(membersResult.reason instanceof Error ? membersResult.reason.message : 'Failed to load tenant members')
    }
    if (statsResult.status === 'fulfilled') {
      setStats(statsResult.value)
    } else {
      setStatsError(statsResult.reason instanceof Error ? statsResult.reason.message : 'Failed to load tenant stats')
    }
    if (cohortsResult.status === 'fulfilled') setCohorts(cohortsResult.value)
    if (healthResult.status === 'fulfilled') {
      setDomainHealth(healthResult.value)
    } else {
      setDomainHealthError(healthResult.reason instanceof Error ? healthResult.reason.message : 'Failed to load domain health')
    }
    if (benchmarkOptInResult.status === 'fulfilled') {
      setBenchmarkOptIn(benchmarkOptInResult.value)
    } else {
      setBenchmarkOptInError(benchmarkOptInResult.reason instanceof Error ? benchmarkOptInResult.reason.message : 'Failed to load benchmark participation')
    }
    setBenchmarkOptInLoading(false)
    setMembersLoading(false)
    setStatsLoading(false)
  }, [canActForOwner, isCurrentOwner, requestContext])

  const refreshDomainHealth = useCallback(async (tenantId: string, requestId: number) => {
    try {
      const health = await apiClient.getTenantDomainHealth(
        tenantId,
        requestContext(() => canActForOwner() && requestId === detailRequestRef.current
          && selectedTenantIdRef.current === tenantId),
      )
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setDomainHealth(health)
      setDomainHealthError(null)
    } catch (error) {
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setDomainHealthError(error instanceof Error ? error.message : 'Failed to load domain health')
    }
  }, [canActForOwner, isCurrentOwner, requestContext])

  const refreshBenchmarkOptIn = useCallback(async (tenantId: string, requestId: number) => {
    if (!canActForOwner() || requestId !== detailRequestRef.current || selectedTenantIdRef.current !== tenantId) return
    setBenchmarkOptInLoading(true)
    setBenchmarkOptInError(null)
    try {
      const optIn = await apiClient.getTenantBenchmarkOptIn(
        tenantId,
        requestContext(() => canActForOwner() && requestId === detailRequestRef.current
          && selectedTenantIdRef.current === tenantId),
      )
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setBenchmarkOptIn(optIn)
    } catch (error) {
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setBenchmarkOptInError(error instanceof Error ? error.message : 'Failed to load benchmark participation')
    } finally {
      if (isCurrentOwner() && requestId === detailRequestRef.current) setBenchmarkOptInLoading(false)
    }
  }, [canActForOwner, isCurrentOwner, requestContext])

  const loadTenants = useCallback(async () => {
    if (!canActForOwner()) return
    setLoading(true)
    setTenantListError(null)
    try {
      const data = await apiClient.listMyTenants(requestContext())
      if (!isCurrentOwner()) return
      setTenants(data)
      if (data.length > 0 && !selectedTenantIdRef.current) {
        void selectTenant(data[0])
      }
    } catch (error) {
      if (!isCurrentOwner()) return
      setTenantListError(error instanceof Error ? error.message : 'Failed to load tenants')
    } finally {
      if (isCurrentOwner()) setLoading(false)
    }
  }, [canActForOwner, isCurrentOwner, selectTenant, requestContext])

  useEffect(() => {
    if (sessionLoading || !canActForOwner()) return
    loadTenants()
    apiClient.getMe(requestContext()).then(
      (account) => { if (isCurrentOwner()) setCanProvisionTenant(account.role === 'admin' || account.plan === 'team') },
      () => { if (isCurrentOwner()) setCanProvisionTenant(false) },
    )
  }, [loadTenants, sessionLoading, sessionReady, canActForOwner, isCurrentOwner, requestContext])

  useEffect(() => {
    mountedRef.current = true
    return () => { mountedRef.current = false; detailRequestRef.current += 1 }
  }, [])

  const selectionGeneration = detailRequestRef.current
  const isCurrentSelection = () => isCurrentOwner() && detailRequestRef.current === selectionGeneration
    && selectedTenantIdRef.current === selected?.id

  const saveBranding = async () => {
    if (!canActForOwner() || !isCurrentSelection() || !canRef.current('f10') || !selected || tenantPatchPendingRef.current) return
    const tenantId = selected.id
    const requestId = detailRequestRef.current
    if (selectedTenantIdRef.current !== tenantId) return
    const isCurrent = () => isCurrentOwner() && requestId === detailRequestRef.current && selectedTenantIdRef.current === tenantId
    tenantPatchPendingRef.current = true
    setSaving(true)
    try {
      const updated = await apiClient.updateTenant(tenantId, {
        name: name || undefined,
        logo_url: logoUrl || null,
        primary_color: primaryColor || null,
      }, requestContext(() => canActForOwner() && isCurrentSelection() && canRef.current('f10')))
      if (!isCurrentOwner()) return
      setTenants((prev) => prev?.map((t) => (t.id === updated.id ? updated : t)) ?? null)
      if (!isCurrent()) return
      setSelected(updated)
      applyTenantTheme({
        ...updated,
        logo_url: updated.logo_url ?? null,
        primary_color: updated.primary_color ?? null,
        custom_domain: updated.custom_domain ?? null,
      })
      toast.success('Branding saved')
    } catch (err: unknown) {
      if (!isCurrent()) return
      const msg = err instanceof Error ? err.message : String(err)
      toast.error(msg || 'Failed to save branding')
    } finally {
      tenantPatchPendingRef.current = false
      if (isCurrentOwner()) setSaving(false)
    }
  }

  // Domain setup is independent of branding. A domain-only request must not
  // retransmit unchanged F10 fields; removing an existing domain is recovery.
  const saveDomain = async () => {
    if (!canActForOwner() || !isCurrentSelection() || !selected || (customDomain.trim() && !canRef.current('f11')) || tenantPatchPendingRef.current) return
    const tenantId = selected.id
    const requestId = detailRequestRef.current
    if (selectedTenantIdRef.current !== tenantId) return
    const isCurrent = () => isCurrentOwner() && requestId === detailRequestRef.current && selectedTenantIdRef.current === tenantId
    tenantPatchPendingRef.current = true
    setSavingDomain(true)
    try {
      const updated = await apiClient.updateTenant(tenantId, { custom_domain: customDomain.trim() || null },
        requestContext(() => canActForOwner() && isCurrentSelection() && (!customDomain.trim() || canRef.current('f11'))))
      if (!isCurrentOwner()) return
      setTenants((prev) => prev?.map((t) => (t.id === updated.id ? updated : t)) ?? null)
      if (!isCurrent()) return
      setSelected(updated)
      setCustomDomain(updated.custom_domain ?? '')
      setDnsInfo(null)
      applyTenantTheme({ ...updated, logo_url: updated.logo_url ?? null, primary_color: updated.primary_color ?? null, custom_domain: updated.custom_domain ?? null })
      void refreshDomainHealth(tenantId, requestId)
      toast.success(updated.custom_domain ? 'Domain saved' : 'Domain removed')
    } catch (error) {
      if (!isCurrent()) return
      toast.error(error instanceof Error ? error.message : 'Failed to save domain')
    } finally {
      tenantPatchPendingRef.current = false
      if (isCurrentOwner()) setSavingDomain(false)
    }
  }

  const removeDomain = async () => {
    if (!canActForOwner() || !isCurrentSelection() || !selected?.custom_domain || tenantPatchPendingRef.current) return
    const tenantId = selected.id
    const requestId = detailRequestRef.current
    if (selectedTenantIdRef.current !== tenantId) return
    const isCurrent = () => isCurrentOwner() && requestId === detailRequestRef.current && selectedTenantIdRef.current === tenantId
    tenantPatchPendingRef.current = true
    setSavingDomain(true)
    try {
      const updated = await apiClient.updateTenant(tenantId, { custom_domain: null }, requestContext(() => canActForOwner() && isCurrentSelection()))
      if (!isCurrentOwner()) return
      setTenants((prev) => prev?.map((t) => (t.id === updated.id ? updated : t)) ?? null)
      if (!isCurrent()) return
      setSelected(updated)
      setCustomDomain('')
      setDnsInfo(null)
      applyTenantTheme({ ...updated, logo_url: updated.logo_url ?? null, primary_color: updated.primary_color ?? null, custom_domain: null })
      void refreshDomainHealth(tenantId, requestId)
      toast.success('Domain removed')
    } catch (error) {
      if (!isCurrent()) return
      toast.error(error instanceof Error ? error.message : 'Failed to remove domain')
    } finally {
      tenantPatchPendingRef.current = false
      if (isCurrentOwner()) setSavingDomain(false)
    }
  }

  const toggleBenchmarkOptIn = async (next: boolean) => {
    if (!canActForOwner() || !isCurrentSelection() || !selected || savingBenchmarkOptIn) return
    if (next && !canRef.current('f10')) {
      setBenchmarkOptInError('Opting in requires tenant administration access.')
      return
    }
    const tenantId = selected.id
    const requestId = detailRequestRef.current
    if (selectedTenantIdRef.current !== tenantId) return
    const isCurrent = () => isCurrentOwner() && requestId === detailRequestRef.current && selectedTenantIdRef.current === tenantId
    setSavingBenchmarkOptIn(true)
    setBenchmarkOptInError(null)
    try {
      const updated = await apiClient.updateTenantBenchmarkOptIn(
        tenantId,
        next,
        requestContext(() => canActForOwner() && requestId === detailRequestRef.current && selectedTenantIdRef.current === tenantId),
      )
      if (!isCurrent()) return
      setBenchmarkOptIn(updated)
      toast.success(updated.opted_in ? 'Benchmark participation enabled' : 'Benchmark participation disabled')
    } catch (error) {
      if (!isCurrent()) return
      const message = error instanceof Error ? error.message : 'Failed to save benchmark participation'
      setBenchmarkOptInError(message)
      toast.error(message)
    } finally {
      if (isCurrent()) setSavingBenchmarkOptIn(false)
    }
  }

  const invite = async () => {
    if (!canActForOwner() || !isCurrentSelection() || !canRef.current('f10') || !selected || !inviteEmail.trim()) return
    setInviting(true)
    try {
      const member = await apiClient.inviteTenantMember(
        selected.id,
        inviteEmail.trim(),
        inviteRole,
        inviteCohortId || undefined,
        requestContext(() => canActForOwner() && isCurrentSelection() && canRef.current('f10')),
      )
      if (!isCurrentSelection()) return
      setInviteEmail('')
      toast.success(`Invitation sent to ${member.email}`)
    } catch (err: unknown) {
      if (!isCurrentSelection()) return
      const msg = err instanceof Error ? err.message : String(err)
      toast.error(msg || 'Failed to invite member')
    } finally {
      if (isCurrentOwner()) setInviting(false)
    }
  }

  const createCohort = async () => {
    if (!canActForOwner() || !isCurrentSelection() || !canRef.current('f10') || !selected || !newCohortName.trim()) return
    setCreatingCohort(true)
    try {
      const cohort = await apiClient.createTenantCohort(selected.id, newCohortName.trim(),
        requestContext(() => canActForOwner() && isCurrentSelection() && canRef.current('f10')))
      if (!isCurrentSelection()) return
      setCohorts((current) => [...current, cohort])
      setNewCohortName('')
      toast.success(`Cohort “${cohort.name}” created`)
    } catch (error) {
      if (!isCurrentSelection()) return
      toast.error(error instanceof Error ? error.message : 'Cohort creation failed')
    } finally {
      if (isCurrentOwner()) setCreatingCohort(false)
    }
  }

  const loadCohortSubmissions = async (cohortId: string) => {
    if (!canActForOwner() || !isCurrentSelection() || !selected) return
    const requestId = detailRequestRef.current
    try {
      const submissions = await apiClient.listCohortSubmissions(selected.id, cohortId, requestContext(() => canActForOwner() && isCurrentSelection()))
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setCohortSubmissions((current) => ({ ...current, [cohortId]: submissions }))
    } catch (error) {
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      toast.error(error instanceof Error ? error.message : 'Cohort submissions failed to load')
    }
  }

  const loadCohortEngagement = async (cohortId: string) => {
    if (!canActForOwner() || !isCurrentSelection() || !selected) return
    const requestId = detailRequestRef.current
    setCohortEngagementLoading((current) => ({ ...current, [cohortId]: true }))
    setCohortEngagementErrors((current) => {
      const next = { ...current }
      delete next[cohortId]
      return next
    })
    try {
      const engagement = await apiClient.getTenantCohortEngagement(
        selected.id,
        cohortId,
        requestContext(() => canActForOwner() && isCurrentSelection()),
      )
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setCohortEngagement((current) => ({ ...current, [cohortId]: engagement }))
    } catch (error) {
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      const message = error instanceof Error ? error.message : 'Cohort engagement failed to load'
      setCohortEngagementErrors((current) => ({ ...current, [cohortId]: message }))
      toast.error(message)
    } finally {
      if (isCurrentOwner() && requestId === detailRequestRef.current) {
        setCohortEngagementLoading((current) => ({ ...current, [cohortId]: false }))
      }
    }
  }

  const removeMember = async (userId: string) => {
    if (!canActForOwner() || !isCurrentSelection() || !selected) return
    const requestId = detailRequestRef.current
    try {
      await apiClient.removeTenantMember(selected.id, userId, requestContext(() => canActForOwner() && isCurrentSelection()))
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      setMembers((prev) => prev.filter((m) => m.user_id !== userId))
      toast.success('Member removed')
    } catch {
      if (!isCurrentOwner() || requestId !== detailRequestRef.current) return
      toast.error('Failed to remove member')
    }
  }

  const verifyDomain = async () => {
    if (!canActForOwner() || !isCurrentSelection() || !canRef.current('f11') || !selected?.custom_domain || tenantPatchPendingRef.current) return
    const tenantId = selected.id
    const requestId = detailRequestRef.current
    if (selectedTenantIdRef.current !== tenantId) return
    const isCurrent = () => isCurrentOwner() && requestId === detailRequestRef.current && selectedTenantIdRef.current === tenantId
    tenantPatchPendingRef.current = true
    setVerifyingDomain(true)
    try {
      const info = await apiClient.verifyTenantDomain(tenantId, requestContext(() => canActForOwner() && isCurrentSelection() && canRef.current('f11')))
      if (!isCurrentOwner()) return
      if (info.verified || info.branding) {
        setTenants((current) => current?.map((tenant) => (
          tenant.id === tenantId
            ? {
                ...tenant,
                ...(info.verified ? { domain_verified: true } : {}),
                ...(info.branding ? { branding: info.branding } : {}),
              }
            : tenant
        )) ?? null)
      }
      if (!isCurrent()) return
      setDnsInfo(info)
      void refreshDomainHealth(tenantId, requestId)
      if (info.verified) {
        setSelected((current) => current ? {
          ...current,
          domain_verified: true,
          ...(info.branding ? { branding: info.branding } : {}),
        } : current)
        toast.success('Domain ownership verified')
      } else {
        if (info.branding) {
          setSelected((current) => current ? { ...current, branding: info.branding } : current)
        }
        toast.info('DNS record is not visible yet. Add the record and retry.')
      }
    } catch (err: unknown) {
      if (!isCurrent()) return
      const msg = err instanceof Error ? err.message : String(err)
      toast.error(msg || 'Failed to fetch DNS instructions')
    } finally {
      tenantPatchPendingRef.current = false
      if (isCurrentOwner()) setVerifyingDomain(false)
    }
  }

  const createTenant = async () => {
    if (!canActForOwner() || !canRef.current('f10') || !canProvisionTenant || !newName.trim() || !newSlug.trim()) return
    setCreating(true)
    try {
      const tenant = await apiClient.createTenant({ name: newName, slug: newSlug }, requestContext(() => canActForOwner() && canRef.current('f10')))
      if (!isCurrentOwner()) return
      setTenants((prev) => [...(prev ?? []), tenant])
      setShowCreate(false)
      setNewName('')
      setNewSlug('')
      await selectTenant(tenant)
      if (!isCurrentOwner()) return
      toast.success(`Tenant "${tenant.name}" created`)
    } catch (err: unknown) {
      if (!isCurrentOwner()) return
      const msg = err instanceof Error ? err.message : String(err)
      toast.error(msg || 'Failed to create tenant')
    } finally {
      if (isCurrentOwner()) setCreating(false)
    }
  }

  if (sessionLoading || loading || canProvisionTenant === null) {
    return (
      <div className="flex min-h-[60vh] items-center justify-center">
        <Spinner />
      </div>
    )
  }

  // Tenant administration is owner/tier-scoped: only platform admins or team
  // plan owners may see it. The earlier shell rendered "Tenant Management" to
  // every signed-in account even though every API call returned 403.
  if (canProvisionTenant === false) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 px-6 text-center">
        <p className="text-lg font-semibold text-fg-2">Not authorized</p>
        <p className="max-w-md text-sm text-fg-3">
          Tenant administration requires a team plan or platform administrator access.
        </p>
        <Link href="/workspace" className="mt-2 rounded-[var(--radius-md)] bg-accent px-4 py-2 text-sm font-semibold text-accent-fg transition hover:brightness-110">
          Back to workspace
        </Link>
      </div>
    )
  }

  return (
    <div className="mx-auto max-w-5xl px-4 py-12 space-y-10">
      {/* Page header */}
      <div className="flex items-center justify-between">
        <div>
          <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Admin</p>
          <h1 className="mt-1 text-xl font-semibold text-fg">Tenant Management</h1>
        </div>
        {canProvisionTenant && canSetup && (
          <button
            onClick={() => setShowCreate(true)}
            className="rounded-[var(--radius-md)] bg-accent-soft px-4 py-2 text-sm font-medium text-accent-strong transition hover:brightness-110"
          >
            + New Tenant
          </button>
        )}
      </div>

      {/* Create tenant modal */}
      {showCreate && canProvisionTenant && canSetup && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--overlay)]">
          <div className="w-full max-w-sm rounded-[var(--radius-lg)] border border-line bg-bg p-6 shadow-[var(--shadow-2)]">
            <h2 className="mb-5 text-base font-semibold text-fg">Create New Tenant</h2>
            <div className="space-y-3">
              <input
                type="text"
                placeholder="Tenant name (e.g. Acme Recruiting)"
                value={newName}
                onChange={(e) => setNewName(e.target.value)}
                className="w-full rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
              />
              <input
                type="text"
                placeholder="Slug (e.g. acme-recruiting)"
                value={newSlug}
                onChange={(e) => setNewSlug(e.target.value.toLowerCase().replace(/[^a-z0-9-]/g, '-'))}
                className="w-full rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
              />
              <p className="text-[11px] text-fg-3">
                Access URL: <span className="text-fg-2">{newSlug || 'your-slug'}.latexy.io</span>
              </p>
            </div>
            <div className="mt-5 flex gap-3">
              <button
                onClick={() => setShowCreate(false)}
                className="flex-1 rounded-[var(--radius-md)] border border-line py-2 text-sm text-fg-2 transition hover:text-fg"
              >
                Cancel
              </button>
              <button
                onClick={createTenant}
                disabled={creating || !newName.trim() || !newSlug.trim()}
                className="flex-1 rounded-[var(--radius-md)] bg-accent-soft py-2 text-sm font-medium text-accent-strong transition hover:brightness-110 disabled:opacity-40"
              >
                {creating ? 'Creating…' : 'Create'}
              </button>
            </div>
          </div>
        </div>
      )}

      {/* Tenant selector */}
      {tenants && tenants.length > 0 && (
        <div className="flex flex-wrap gap-2">
          {tenants.map((t) => (
            <button
              key={t.id}
              onClick={() => selectTenant(t)}
              className={`rounded-full border px-4 py-1.5 text-sm transition ${
                selected?.id === t.id
                  ? 'border-accent bg-accent-soft text-accent-strong'
                  : 'border-line bg-surface text-fg-2 hover:text-fg'
              }`}
            >
              {t.name}
            </button>
          ))}
        </div>
      )}

      {tenantListError && (
        <div role="alert" className="rounded-[var(--radius-lg)] border border-err/30 bg-err/5 px-6 py-5 text-center">
          <p className="text-sm font-semibold text-err">Tenant list could not be loaded</p>
          <p className="mt-1 text-xs text-fg-2">{tenantListError}</p>
          <button type="button" onClick={() => void loadTenants()} className="mt-3 rounded border border-line px-3 py-1.5 text-xs text-fg-2 hover:bg-surface-2">Retry</button>
        </div>
      )}

      {!selected && !tenantListError && (
        <div className="rounded-[var(--radius-lg)] border border-line bg-surface px-6 py-12 text-center text-fg-3">
          No tenants yet. Create one to get started.
        </div>
      )}

      {selected && (
        <div className="space-y-6">
          <TenantOverviewAnalytics
            stats={stats}
            loading={statsLoading}
            error={statsError}
            onRetry={() => void selectTenant(selected)}
            period={trendPeriod}
            onPeriodChange={setTrendPeriod}
          />
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-3">
            {/* Left column — tenant info */}
            <div className="space-y-4 lg:col-span-1">
              <TenantBillingPanel
                tenantId={selected.id}
                requestContext={requestContext}
                canAct={canActForOwner}
                isCurrent={isCurrentOwner}
              />

              {/* Tenant meta */}
              <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 space-y-2">
                <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Info</p>
                <div className="text-sm text-fg-2">
                  <span className="text-fg-3">Slug: </span>{selected.slug}
                </div>
                <div className="text-sm text-fg-2">
                  <span className="text-fg-3">Plan: </span>
                  <Badge label={selected.plan_id} color="orange" />
                </div>
                <div className="text-sm text-fg-2">
                  <span className="text-fg-3">Max members: </span>{selected.max_members}
                </div>
              </div>
            </div>

          {/* Right column — branding + members + domain */}
          <div className="space-y-6 lg:col-span-2">
            <BrandingCompletionChecklist branding={selected.branding} />

            {/* Branding */}
            {canSetup && <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
              <p className="mb-4 text-[10px] uppercase tracking-[0.25em] text-fg-3">Branding</p>
              <div className="space-y-3">
                <div>
                  <label className="mb-1 block text-xs text-fg-3">Tenant name</label>
                  <input
                    type="text"
                    value={name}
                    onChange={(e) => setName(e.target.value)}
                    className="w-full rounded-[var(--radius-md)] border border-line bg-surface-2 px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
                  />
                </div>
                <div>
                  <label className="mb-1 block text-xs text-fg-3">Logo URL</label>
                  <input
                    type="url"
                    value={logoUrl}
                    onChange={(e) => setLogoUrl(e.target.value)}
                    placeholder="https://example.com/logo.png"
                    className="w-full rounded-[var(--radius-md)] border border-line bg-surface-2 px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
                  />
                  {safeLogoUrl && (
                    // eslint-disable-next-line @next/next/no-img-element
                    <img src={safeLogoUrl} alt="Logo preview" className="mt-2 h-10 rounded object-contain" />
                  )}
                </div>
                <div>
                  <label className="mb-1 block text-xs text-fg-3">Primary color</label>
                  <div className="flex items-center gap-3">
                    <input
                      type="color"
                      value={primaryColor}
                      onChange={(e) => setPrimaryColor(e.target.value)}
                      className="h-9 w-14 cursor-pointer rounded border border-line bg-transparent"
                    />
                    <span className="font-mono text-sm text-fg-2">{primaryColor}</span>
                    <span
                      className="h-6 w-6 rounded-full border border-line"
                      style={{ background: primaryColor }}
                    />
                  </div>
                </div>
                <button
                  onClick={saveBranding}
                  disabled={saving || savingDomain || verifyingDomain}
                  className="w-full rounded-[var(--radius-md)] bg-accent-soft py-2 text-sm font-medium text-accent-strong transition hover:brightness-110 disabled:opacity-40"
                >
                  {saving ? 'Saving…' : 'Save Branding'}
                </button>
              </div>
            </section>}

            <TenantBenchmarkOptInSection
              optIn={benchmarkOptIn}
              loading={benchmarkOptInLoading}
              error={benchmarkOptInError}
              saving={savingBenchmarkOptIn}
              canOptIn={canSetup}
              onToggle={toggleBenchmarkOptIn}
              onRetry={selected ? () => void refreshBenchmarkOptIn(selected.id, detailRequestRef.current) : undefined}
            />

            {/* Custom domain */}
            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
              <p className="mb-4 text-[10px] uppercase tracking-[0.25em] text-fg-3">Custom Domain</p>
              <div className="flex gap-2">
                <input
                  type="text"
                  value={customDomain}
                  onChange={(e) => setCustomDomain(e.target.value)}
                  readOnly={!canSetupDomain}
                  placeholder="resumes.acme.com"
                  className="flex-1 rounded-[var(--radius-md)] border border-line bg-surface-2 px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
                />
                {canSetupDomain && <button
                  onClick={verifyDomain}
                  disabled={saving || savingDomain || verifyingDomain || !selected.custom_domain || customDomain !== selected.custom_domain}
                  className="rounded-[var(--radius-md)] border border-line px-4 py-2 text-sm text-fg-2 transition hover:text-fg disabled:opacity-30"
                >
                  {verifyingDomain ? 'Checking DNS…' : selected.domain_verified ? 'Recheck DNS' : 'Verify DNS'}
                </button>}
              </div>

              {canSetupDomain && <button type="button" onClick={() => void saveDomain()} disabled={saving || savingDomain || verifyingDomain || customDomain === (selected.custom_domain ?? '')} className="mt-3 rounded-[var(--radius-md)] border border-line px-4 py-2 text-sm text-fg-2 disabled:opacity-30">{savingDomain ? 'Saving…' : 'Save Domain'}</button>}
              {selected.custom_domain && <button type="button" onClick={() => { void removeDomain() }} disabled={!sessionReady || saving || savingDomain || verifyingDomain} className="mt-3 ml-3 rounded-[var(--radius-md)] border border-line px-4 py-2 text-sm text-fg-2 disabled:opacity-30">Remove Domain</button>}

              {dnsInfo && (
                <div className="mt-4 rounded-[var(--radius-md)] border border-line bg-bg p-4 space-y-2 text-xs text-fg-2">
                  <p className="font-medium text-fg">
                    {dnsInfo.verified ? 'Domain verified' : 'Add this DNS TXT record:'}
                  </p>
                  <div>
                    <span className="text-fg-3">Name: </span>
                    <code className="text-accent-strong">{dnsInfo.txt_record_name}</code>
                  </div>
                  <div>
                    <span className="text-fg-3">Value: </span>
                    <code className="text-accent-strong">{dnsInfo.txt_record_value}</code>
                  </div>
                  <p className="text-fg-3 leading-relaxed">{dnsInfo.instructions}</p>
                  <p className="text-fg-3 leading-relaxed">
                    DNS verification proves ownership only. Your deployment operator must also attach this
                    hostname to the frontend deployment and add it to the explicit authentication origins.
                  </p>
                </div>
              )}

              <div className="mt-4 rounded-[var(--radius-md)] border border-line bg-bg p-4 space-y-2 text-xs text-fg-2">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="font-medium text-fg">Verification health</p>
                  {domainHealth && (
                    <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-[10px] font-semibold uppercase tracking-wider ${DOMAIN_HEALTH_TONES[domainHealth.status]}`}>
                      {DOMAIN_HEALTH_LABELS[domainHealth.status]}
                    </span>
                  )}
                </div>
                {domainHealthError && (
                  <p role="alert" className="text-err">{domainHealthError}</p>
                )}
                {!domainHealth && !domainHealthError && (
                  <p className="text-fg-3">Loading domain health…</p>
                )}
                {domainHealth && (
                  <>
                    <p>
                      <span className="text-fg-3">Last check: </span>
                      {formatHealthTimestamp(domainHealth.last_checked_at)}
                    </p>
                    <p>
                      <span className="text-fg-3">Verification age: </span>
                      {domainHealth.verification_age_days === null
                        ? 'Not verified yet'
                        : `${domainHealth.verification_age_days} day${domainHealth.verification_age_days === 1 ? '' : 's'}`}
                    </p>
                    {domainHealth.warnings.length > 0 && (
                      <ul className="space-y-1">
                        {domainHealth.warnings.map((warning) => (
                          <li
                            key={warning.code}
                            className={`rounded border px-2 py-1 ${warning.severity === 'critical' ? 'border-err/30 bg-err/5 text-err' : 'border-amber-500/30 bg-amber-500/5 text-amber-600'}`}
                          >
                            {warning.message}
                          </li>
                        ))}
                      </ul>
                    )}
                    <div>
                      <p className="mb-1 text-fg-3">Recent checks</p>
                      {domainHealth.history.length === 0 ? (
                        <p className="text-fg-3">No checks recorded yet.</p>
                      ) : (
                        <ul className="space-y-1">
                          {domainHealth.history.map((entry) => (
                            <li key={entry.id} className="flex flex-wrap items-baseline justify-between gap-2">
                              <span>
                                {domainEventLabel(entry.event_type)}
                                <span className="text-fg-3"> · {entry.domain}</span>
                                {entry.error_class && (
                                  <span className="text-fg-3"> ({entry.error_class})</span>
                                )}
                              </span>
                              <span className="text-fg-3">{formatHealthTimestamp(entry.checked_at)}</span>
                            </li>
                          ))}
                        </ul>
                      )}
                    </div>
                    {domainHealth.expiry.domain_expires_at || domainHealth.expiry.certificate_expires_at ? (
                      <div className="space-y-1">
                        {domainHealth.expiry.domain_expires_at && (
                          <p>
                            <span className="text-fg-3">Domain expires: </span>
                            {formatHealthTimestamp(domainHealth.expiry.domain_expires_at)}
                            <span className="text-fg-3"> · {domainHealth.expiry.domain_state}</span>
                          </p>
                        )}
                        {domainHealth.expiry.certificate_expires_at && (
                          <p>
                            <span className="text-fg-3">Certificate expires: </span>
                            {formatHealthTimestamp(domainHealth.expiry.certificate_expires_at)}
                            <span className="text-fg-3"> · {domainHealth.expiry.certificate_state}</span>
                          </p>
                        )}
                      </div>
                    ) : (
                      <p className="text-fg-3">DNS/certificate expiry metadata is not available.</p>
                    )}
                  </>
                )}
              </div>
              {customDomain !== (selected.custom_domain ?? '') && (
                <p className="mt-2 text-xs text-fg-3">Save the domain before verifying a changed domain.</p>
              )}
            </section>

            {/* Career-centre cohorts */}
            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
              <p className="mb-4 text-[10px] uppercase tracking-[0.25em] text-fg-3">Student Cohorts</p>
              {canSetup && <div className="mb-4 flex gap-2">
                <input
                  value={newCohortName}
                  onChange={(event) => setNewCohortName(event.target.value)}
                  onKeyDown={(event) => event.key === 'Enter' && void createCohort()}
                  placeholder="e.g. Class of 2027"
                  className="flex-1 rounded-[var(--radius-md)] border border-line bg-surface-2 px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
                />
                <button
                  type="button"
                  onClick={() => void createCohort()}
                  disabled={creatingCohort || !newCohortName.trim()}
                  className="rounded-[var(--radius-md)] bg-accent-soft px-4 py-2 text-sm font-medium text-accent-strong disabled:opacity-40"
                >
                  {creatingCohort ? 'Creating…' : 'Create cohort'}
                </button>
              </div>}
              {cohorts.length === 0 ? (
                <p className="text-sm text-fg-3">No cohorts yet.</p>
              ) : (
                <div className="space-y-3">
                  {cohorts.map((cohort) => (
                    <div key={cohort.id} className="rounded-[var(--radius-md)] border border-line bg-surface-2 p-4">
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div>
                          <p className="text-sm font-medium text-fg">{cohort.name}</p>
                          <p className="text-xs text-fg-3">{cohort.member_count} students/admins · {cohort.resume_count} submissions</p>
                          <TenantCohortProgressSummary progress={cohort.progress} />
                        </div>
                        <div className="flex gap-3 text-xs">
                          <button type="button" onClick={() => void loadCohortEngagement(cohort.id)} className="text-accent-strong underline">Reviewer engagement</button>
                          <button type="button" onClick={() => void loadCohortSubmissions(cohort.id)} className="text-accent-strong underline">Refresh milestones</button>
                          <Link href={`/workspaces/${cohort.id}/recruiter`} className="text-accent-strong underline">Review & comment</Link>
                        </div>
                      </div>
                      {(cohortEngagement[cohort.id] || cohortEngagementLoading[cohort.id] || cohortEngagementErrors[cohort.id]) && (
                        <TenantCohortEngagementDetail
                          engagement={cohortEngagement[cohort.id]}
                          loading={cohortEngagementLoading[cohort.id]}
                          error={cohortEngagementErrors[cohort.id]}
                        />
                      )}
                      {cohortSubmissions[cohort.id] && (
                        <div className="mt-3 overflow-x-auto">
                          <table className="w-full text-left text-xs">
                            <thead className="text-fg-3"><tr><th className="py-1">Student</th><th>Started</th><th>Candidate opened</th><th>Candidate downloaded</th></tr></thead>
                            <tbody className="text-fg-2">
                              {cohortSubmissions[cohort.id].map((submission) => (
                                <tr key={submission.resume_id} className="border-t border-line">
                                  <td className="py-2 pr-3"><span className="block text-fg">{submission.student_name || submission.student_email}</span><span className="text-fg-3">{submission.title}</span></td>
                                  <td>{new Date(submission.started_at).toLocaleDateString()}</td>
                                  <td>{submission.opened_at && submission.opened_actor === 'candidate' && submission.opened_source === 'candidate_self' ? new Date(submission.opened_at).toLocaleDateString() : '—'}</td>
                                  <td>{submission.downloaded_at && submission.downloaded_actor === 'candidate' && submission.downloaded_source === 'candidate_self' ? new Date(submission.downloaded_at).toLocaleDateString() : '—'}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </section>

            {/* Member management */}
            <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
              <p className="mb-4 text-[10px] uppercase tracking-[0.25em] text-fg-3">
                Members ({members.length} / {selected.max_members})
              </p>

              {/* Invite */}
              {canSetup && <div className="mb-4 flex gap-2">
                <input
                  type="email"
                  value={inviteEmail}
                  onChange={(e) => setInviteEmail(e.target.value)}
                  placeholder="colleague@example.com"
                  onKeyDown={(e) => e.key === 'Enter' && invite()}
                  className="flex-1 rounded-[var(--radius-md)] border border-line bg-surface-2 px-3 py-2 text-sm text-fg placeholder-fg-3 focus:outline-none focus:ring-1 focus:ring-accent"
                />
                <select
                  value={inviteRole}
                  onChange={(e) => setInviteRole(e.target.value as 'admin' | 'member')}
                  className="rounded-[var(--radius-md)] border border-line bg-surface-2 px-2 py-2 text-sm text-fg-2 focus:outline-none"
                >
                  <option value="member">Member</option>
                  {ownerId === selected.owner_id && <option value="admin">Admin</option>}
                </select>
                {cohorts.length > 0 && (
                  <select
                    value={inviteCohortId}
                    onChange={(event) => setInviteCohortId(event.target.value)}
                    aria-label="Cohort for invited member"
                    className="rounded-[var(--radius-md)] border border-line bg-surface-2 px-2 py-2 text-sm text-fg-2 focus:outline-none"
                  >
                    <option value="">No cohort</option>
                    {cohorts.map((cohort) => <option key={cohort.id} value={cohort.id}>{cohort.name}</option>)}
                  </select>
                )}
                <button
                  onClick={invite}
                  disabled={inviting || !inviteEmail.trim()}
                  className="rounded-[var(--radius-md)] bg-accent-soft px-4 py-2 text-sm font-medium text-accent-strong transition hover:brightness-110 disabled:opacity-40"
                >
                  {inviting ? 'Inviting…' : 'Invite'}
                </button>
              </div>}

              {/* Member list */}
              <div className="space-y-2">
                {membersLoading && <div className="flex justify-center py-4"><Spinner /></div>}
                {!membersLoading && membersError && (
                  <div role="alert" className="space-y-2 py-3 text-center">
                    <p className="text-xs text-err">{membersError}</p>
                    <button type="button" onClick={() => void selectTenant(selected)} className="text-xs text-err underline">Retry tenant data</button>
                  </div>
                )}
                {!membersLoading && !membersError && members.length === 0 && (
                  <p className="text-sm text-fg-3">No members yet.</p>
                )}
                {!membersLoading && members.map((m) => (
                  <div
                    key={m.user_id}
                    className="flex items-center justify-between rounded-[var(--radius-md)] border border-line bg-surface-2 px-4 py-3"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-sm text-fg">{m.name || m.email}</p>
                      {m.name && (
                        <p className="truncate text-xs text-fg-3">{m.email}</p>
                      )}
                    </div>
                    <div className="flex items-center gap-3">
                      <Badge label={m.role} color={m.role === 'admin' ? 'orange' : 'zinc'} />
                      <button
                        onClick={() => removeMember(m.user_id)}
                        disabled={!sessionReady}
                        className="text-xs text-fg-3 transition hover:text-err"
                      >
                        Remove
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            </section>
          </div>
          </div>
        </div>
      )}
    </div>
  )
}
