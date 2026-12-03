'use client'

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useRouter } from 'next/navigation'
import Link from 'next/link'
import { Search, ShieldCheck, X } from 'lucide-react'
import { toast } from 'sonner'
import { useSession } from '@/lib/auth-client'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import { useAccountContentScope } from '@/contexts/AccountContentScope'
import { isConfirmedSessionUnauthorized } from '@/lib/session-authority'

import { apiClient } from '@/lib/api-client'
import type { TemplateResponse, TemplateCategoryCount } from '@/lib/api-client'
import TemplateCard from '@/components/TemplateCard'
import TemplatePreviewModal from '@/components/TemplatePreviewModal'
import { TEMPLATE_CATEGORY_ORDER } from '@/lib/template-categories'
import {
  ACTION_TIMEOUTS,
  startActionTimeout,
  startElapsedTicker,
} from '@/lib/action-timeout'

const EUROPECV_LOCALES = [
  ['bg', 'Bulgarian'], ['ca', 'Catalan'], ['cs', 'Czech'], ['da', 'Danish'],
  ['de', 'German'], ['el', 'Greek'], ['en', 'English'], ['es', 'Spanish'],
  ['et', 'Estonian'], ['fi', 'Finnish'], ['fr', 'French'], ['hu', 'Hungarian'],
  ['it', 'Italian'], ['lt', 'Lithuanian'], ['pl', 'Polish'], ['pt', 'Portuguese'],
  ['sk', 'Slovak'], ['sv', 'Swedish'],
] as const

// Match the server's category-dependent B05 admission exactly.
const SPECIALTY_CATEGORIES = new Set(['academic', 'regional', 'presentation'])

type TemplatePreviewIdentity = { templateId: string | null; generation: number }
type TemplateUseRequest = {
  token: number
  ownerId: string | null
  ownerGeneration: number
  isOwnerCurrent: () => boolean
  preview?: { templateId: string; generation: number }
}
type TemplateUseFailure = {
  kind: 'timeout' | 'request'
  title: string
  message: string
  templateId: string
}

// ------------------------------------------------------------------ //
//  Category tab order                                                 //
// ------------------------------------------------------------------ //

export default function TemplatesPage() {
  const router = useRouter()
  const { can } = useEntitlements()
  const canRef = useRef(can)
  canRef.current = can
  const canUseSpecialtyTemplates = can('b05')
  const { data: session, isPending: sessionPending, isRefetching: sessionRefetching = false, error: sessionError } = useSession()
  const accountScope = useAccountContentScope()
  const unauthorized = isConfirmedSessionUnauthorized(sessionError)
  const lastKnownSessionRef = useRef<typeof session>(null)
  if (unauthorized) {
    lastKnownSessionRef.current = null
  } else if (session) {
    lastKnownSessionRef.current = session
  } else if (!sessionPending && !sessionRefetching && !sessionError) {
    lastKnownSessionRef.current = null
  }
  const effectiveSession = unauthorized ? null : session ?? ((sessionPending || sessionRefetching || sessionError) ? lastKnownSessionRef.current : null)

  const sessionToken = effectiveSession?.session?.token ?? ''

  const [templates, setTemplates] = useState<TemplateResponse[]>([])
  const templatesRef = useRef(templates)
  templatesRef.current = templates
  const canAccessTemplate = useCallback((id: string) => {
    const template = templatesRef.current.find(candidate => candidate.id === id)
    if (!template || !canRef.current('b04')) return false
    return !SPECIALTY_CATEGORIES.has(template.category) || canRef.current('b05')
  }, [])
  const [categories, setCategories] = useState<TemplateCategoryCount[]>([])
  const [activeCategory, setActiveCategory] = useState<string>('all')
  const [search, setSearch] = useState('')
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [loadAttempt, setLoadAttempt] = useState(0)
  const [previewTemplateId, setPreviewTemplateId] = useState<string | null>(null)
  const [usingTemplateId, setUsingTemplateId] = useState<string | null>(null)
  const [templateUseStartedAt, setTemplateUseStartedAt] = useState<number | null>(null)
  const [templateUseElapsed, setTemplateUseElapsed] = useState(0)
  const [templateUseFailure, setTemplateUseFailure] = useState<TemplateUseFailure | null>(null)
  const searchInputRef = useRef<HTMLInputElement>(null)
  const templateOwnerId = effectiveSession?.user?.id ?? null
  const recoveryIdentity = accountScope?.recoveryIdentity ?? null
  const templateIdentityRef = useRef<{ ownerId: string | null; generation: number; recoveryIdentity: object | null }>({ ownerId: null, generation: 0, recoveryIdentity })
  if (templateIdentityRef.current.ownerId !== templateOwnerId || templateIdentityRef.current.recoveryIdentity !== recoveryIdentity) {
    templateIdentityRef.current = {
      ownerId: templateOwnerId, recoveryIdentity,
      generation: templateIdentityRef.current.generation + 1,
    }
  }
  const templateIdentity = templateIdentityRef.current
  // Recovery survives same-owner refreshes; each admission lease is one-use in time
  // and never revives after uncertainty, even when this child misses a render.
  const admission = useRef({ session, sessionPending, sessionRefetching, sessionError, accountScope, identity: {} })
  if (admission.current.session !== session || admission.current.sessionPending !== sessionPending
    || admission.current.sessionRefetching !== sessionRefetching || admission.current.sessionError !== sessionError
    || admission.current.accountScope !== accountScope) {
    admission.current = { session, sessionPending, sessionRefetching, sessionError, accountScope, identity: {} }
  }
  const admissionIdentity = admission.current.identity
  const canAdmitTemplateUse = useCallback(() => templateIdentityRef.current === templateIdentity
    && admission.current.identity === admissionIdentity && !sessionPending && !sessionRefetching && !sessionError
    && (!templateOwnerId || (Boolean(sessionToken) && Boolean(accountScope?.canAdmit()))) && (!accountScope || accountScope.isAdmissionCurrent()),
  [templateIdentity, admissionIdentity, sessionPending, sessionRefetching, sessionError, accountScope, templateOwnerId, sessionToken])
  const canCreateNewDocument = can('b01') && can('c01') && canAdmitTemplateUse()
  const currentTemplateIdentityGeneration = templateIdentityRef.current.generation
  const previewIdentityRef = useRef<TemplatePreviewIdentity>({ templateId: null, generation: 0 })
  const templateUseTokenRef = useRef(0)
  const activeTemplateUseRef = useRef<TemplateUseRequest | null>(null)

  const isCurrentTemplateUseOwner = useCallback((request: TemplateUseRequest) => {
    const active = activeTemplateUseRef.current
    return active?.token === request.token && request.isOwnerCurrent() &&
      templateIdentityRef.current.ownerId === request.ownerId &&
      templateIdentityRef.current.generation === request.ownerGeneration
  }, [])

  useEffect(() => {
    const active = activeTemplateUseRef.current
    if (!active || isCurrentTemplateUseOwner(active)) return
    activeTemplateUseRef.current = null
    setUsingTemplateId(null)
  }, [currentTemplateIdentityGeneration, isCurrentTemplateUseOwner])

  useEffect(() => () => {
    activeTemplateUseRef.current = null
    templateUseTokenRef.current += 1
  }, [])

  useEffect(() => {
    if (!usingTemplateId || templateUseStartedAt === null) {
      setTemplateUseElapsed(0)
      return
    }
    return startElapsedTicker(setTemplateUseElapsed, templateUseStartedAt)
  }, [usingTemplateId, templateUseStartedAt])

  // '/' focuses search, unless the user is already typing in a form field.
  useEffect(() => {
    const handler = (e: KeyboardEvent) => {
      if (e.key !== '/') return
      const target = e.target as HTMLElement
      const tag = target?.tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || target?.isContentEditable) return
      e.preventDefault()
      searchInputRef.current?.focus()
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [])

  // Server catalogs are capability-filtered. A catalog read while B05 was off
  // cannot satisfy a later wider grant; a complete cached catalog can still be
  // locally masked and restored without discarding search/preview preferences.
  const canBrowseTemplates = can('b04')
  const catalogPermissionRef = useRef({ identity: templateIdentity, browse: canBrowseTemplates, specialty: canUseSpecialtyTemplates })
  if (catalogPermissionRef.current.identity !== templateIdentity || catalogPermissionRef.current.browse !== canBrowseTemplates
    || catalogPermissionRef.current.specialty !== canUseSpecialtyTemplates) {
    catalogPermissionRef.current = { identity: templateIdentity, browse: canBrowseTemplates, specialty: canUseSpecialtyTemplates }
  }
  const catalogPermission = catalogPermissionRef.current
  const catalogCoverageRef = useRef<{ identity: typeof templateIdentity; specialty: boolean; attempt: number } | null>(null)
  useEffect(() => {
    if (!catalogPermission.browse) { setLoading(false); return }
    const coverage = catalogCoverageRef.current
    if (coverage?.identity === catalogPermission.identity && coverage.attempt === loadAttempt
      && (coverage.specialty || !catalogPermission.specialty)) {
      setLoading(false)
      return
    }
    let cancelled = false
    setLoading(templatesRef.current.length === 0)
    setLoadError(null)
    const isCurrent = () => !cancelled && catalogPermissionRef.current === catalogPermission
    Promise.all([apiClient.getTemplates(), apiClient.getTemplateCategories()])
      .then(([tmpl, cats]) => {
        if (!isCurrent()) return
        setTemplates(tmpl)
        setCategories(cats)
        catalogCoverageRef.current = { identity: catalogPermission.identity, specialty: catalogPermission.specialty, attempt: loadAttempt }
      })
      .catch((error) => {
        if (isCurrent()) setLoadError(error instanceof Error ? error.message : 'Failed to load templates')
      })
      .finally(() => { if (isCurrent()) setLoading(false) })
    return () => { cancelled = true }
  }, [loadAttempt, catalogPermission])

  // Keep stored filters/selection intact while revocation masks specialty data.
  const availableTemplates = useMemo(() => templates.filter(template =>
    canUseSpecialtyTemplates || !SPECIALTY_CATEGORIES.has(template.category)),
  [templates, canUseSpecialtyTemplates])
  const effectiveActiveCategory = !canUseSpecialtyTemplates && SPECIALTY_CATEGORIES.has(activeCategory)
    ? 'all' : activeCategory
  const visiblePreviewTemplateId = previewTemplateId && canAccessTemplate(previewTemplateId) ? previewTemplateId : null

  // Filtered templates (client-side)
  const filteredTemplates = useMemo(() => {
    let list = availableTemplates
    if (effectiveActiveCategory !== 'all') {
      list = list.filter(t => t.category === effectiveActiveCategory)
    }
    if (search.trim()) {
      const q = search.trim().toLowerCase()
      list = list.filter(t =>
        t.name.toLowerCase().includes(q) ||
        (t.description ?? '').toLowerCase().includes(q) ||
        t.category_label.toLowerCase().includes(q) ||
        t.tags.some(tag => tag.toLowerCase().includes(q))
      )
    }
    return list
  }, [availableTemplates, effectiveActiveCategory, search])

  // Sorted category tabs
  const sortedCategories = useMemo(() =>
    categories.filter(category => canUseSpecialtyTemplates || !SPECIALTY_CATEGORIES.has(category.category)).sort((a, b) => {
      const ia = TEMPLATE_CATEGORY_ORDER.indexOf(a.category)
      const ib = TEMPLATE_CATEGORY_ORDER.indexOf(b.category)
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib)
    }),
  [categories, canUseSpecialtyTemplates])

  const handlePreview = useCallback((id: string) => {
    if (!canAccessTemplate(id)) return
    previewIdentityRef.current = {
      templateId: id,
      generation: previewIdentityRef.current.generation + 1,
    }
    setPreviewTemplateId(id)
    void apiClient.trackTemplateEvent(id, 'view')
  }, [canAccessTemplate])

  const handleClosePreview = useCallback(() => {
    previewIdentityRef.current = {
      templateId: null,
      generation: previewIdentityRef.current.generation + 1,
    }
    setPreviewTemplateId(null)
  }, [])

  const handleUseTemplate = useCallback(async (id: string, preview?: { templateId: string; generation: number }) => {
    if (!canAdmitTemplateUse() || !canAccessTemplate(id) || !canRef.current('b01') || !canRef.current('c01')) return false
    if (activeTemplateUseRef.current) {
      if (usingTemplateId !== id) toast('Another template is already being created')
      return false
    }
    if (!effectiveSession) {
      toast('Sign in to use templates')
      const dest = `/templates?use=${id}`
      router.push(`/login?redirect=${encodeURIComponent(dest)}`)
      return false
    }
    const request: TemplateUseRequest = {
      token: ++templateUseTokenRef.current,
      ownerId: templateIdentity.ownerId,
      ownerGeneration: templateIdentity.generation,
      isOwnerCurrent: () => Boolean(accountScope?.isCurrent()),
      preview,
    }
    activeTemplateUseRef.current = request
    setTemplateUseFailure(null)
    const startedAt = Date.now()
    setTemplateUseStartedAt(startedAt)
    let timedOut = false
    const cancelTimeout = startActionTimeout(() => {
      if (!isCurrentTemplateUseOwner(request)) return
      timedOut = true
      setTemplateUseFailure({
        kind: 'timeout',
        title: 'Template creation timed out',
        message: `The document was not confirmed within ${ACTION_TIMEOUTS.templateUseMs / 1_000} seconds. `
          + 'The request stays open; if it completes it opens the editor. Check the workspace before retrying so you do not create a duplicate document.',
        templateId: id,
      })
      toast.error(`Template creation timed out after ${ACTION_TIMEOUTS.templateUseMs / 1_000} seconds. Check the workspace before retrying.`)
    }, ACTION_TIMEOUTS.templateUseMs)
    setUsingTemplateId(id)
    void apiClient.trackTemplateEvent(id, 'select')
    try {
      const selected = templatesRef.current.find(template => template.id === id)
      let locale: string | undefined
      if (selected?.name === 'Europecv') {
        const choices = EUROPECV_LOCALES.map(([code, label]) => `${code} (${label})`).join(', ')
        const requested = window.prompt(`Europecv language code (${choices})`, 'en')?.trim().toLowerCase()
        if (!requested) return false
        if (!EUROPECV_LOCALES.some(([code]) => code === requested)) {
          toast.error('Choose one of the listed Europecv language codes')
          return false
        }
        locale = requested
      }
      const result = await apiClient.useTemplate(id, undefined, locale, {
        authToken: sessionToken,
        isCurrent: () => canAdmitTemplateUse() && canAccessTemplate(id) && canRef.current('b01') && canRef.current('c01')
          && (!request.preview || (previewIdentityRef.current.templateId === request.preview.templateId
            && previewIdentityRef.current.generation === request.preview.generation)),
      })
      if (!isCurrentTemplateUseOwner(request) ||
        (request.preview && (previewIdentityRef.current.templateId !== request.preview.templateId ||
          previewIdentityRef.current.generation !== request.preview.generation))) {
        return false
      }
      setTemplateUseFailure(null)
      toast.success('Document created from template')
      router.push(`/workspace/${result.resume_id}/edit`)
      return true
    } catch (error) {
      if (isCurrentTemplateUseOwner(request) &&
        (!request.preview || (previewIdentityRef.current.templateId === request.preview.templateId &&
          previewIdentityRef.current.generation === request.preview.generation))) {
        const message = timedOut
          ? `Template creation timed out after ${ACTION_TIMEOUTS.templateUseMs / 1_000} seconds.`
          : error instanceof Error ? error.message : 'Failed to create resume from template'
        if (!timedOut) {
          setTemplateUseFailure({
            kind: 'request',
            title: 'Could not create a document from this template',
            message,
            templateId: id,
          })
          toast.error(message)
        }
      }
      return false
    } finally {
      cancelTimeout()
      if (isCurrentTemplateUseOwner(request)) {
        activeTemplateUseRef.current = null
        setUsingTemplateId(null)
        setTemplateUseStartedAt(null)
        setTemplateUseElapsed(0)
      }
    }
  }, [effectiveSession, router, usingTemplateId, isCurrentTemplateUseOwner, canAccessTemplate, canAdmitTemplateUse, templateIdentity, accountScope, sessionToken])

  const retryTemplateUse = useCallback((id: string) => {
    if (activeTemplateUseRef.current) return
    setTemplateUseFailure(null)
    void handleUseTemplate(id)
  }, [handleUseTemplate])

  // The modal awaits this and shows its own "Creating…" state, then closes
  // itself via onClose (success navigates away, unmounting it).
  const handleUseFromPreview = useCallback((id: string) => {
    const preview = previewIdentityRef.current
    if (preview.templateId !== id) return false
    return handleUseTemplate(id, { templateId: id, generation: preview.generation })
  }, [handleUseTemplate])

  // Resume the "Use Template" flow after returning from login (?use=<id>).
  const [autoUseHandled, setAutoUseHandled] = useState(false)
  useEffect(() => {
    if (autoUseHandled || loading || !canCreateNewDocument || !canAdmitTemplateUse()) return
    const useId = new URLSearchParams(window.location.search).get('use')
    if (!useId || !canAccessTemplate(useId)) return
    setAutoUseHandled(true)
    router.replace('/templates')
    if (effectiveSession) handleUseTemplate(useId)
  }, [autoUseHandled, loading, effectiveSession, router, handleUseTemplate, canCreateNewDocument, canAdmitTemplateUse, canAccessTemplate])

  // Deep link from admin compile-error analytics (?preview=<id>) opens the
  // catalog preview only. It must never create a document for the operator.
  const [autoPreviewHandled, setAutoPreviewHandled] = useState(false)
  useEffect(() => {
    if (autoPreviewHandled || loading) return
    const previewId = new URLSearchParams(window.location.search).get('preview')
    if (!previewId || !canAccessTemplate(previewId)) return
    setAutoPreviewHandled(true)
    router.replace('/templates')
    handlePreview(previewId)
  }, [autoPreviewHandled, loading, canAccessTemplate, handlePreview, router])

  const tabClass = (isActive: boolean) =>
    `inline-flex min-h-[36px] items-center rounded-[var(--radius-pill)] border px-4 py-1.5 font-ui text-xs uppercase tracking-[0.08em] transition duration-150 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none ${
      isActive
        ? 'border-accent bg-accent-soft text-accent-strong'
        : 'border-line text-fg-3 hover:border-line-2 hover:text-fg'
    }`

  return (
    <>
      <div className="bg-bg text-fg">
        <div className="mx-auto max-w-6xl px-5 py-12 sm:px-8 lg:py-16">
          {/* Header */}
          <header>
            <p className="font-ui text-xs uppercase tracking-[0.18em] text-fg-3">Library</p>
            <h1 className="mt-4 max-w-[18ch] text-balance font-display text-[clamp(2.4rem,6vw,4.4rem)] font-semibold leading-[0.98] tracking-[-0.025em] text-fg">
              LaTeX <span className="text-accent">templates</span>, ready to use.
            </h1>
            <p className="mt-6 max-w-[52ch] font-body text-lg text-fg-2">
              Browse professional résumé, academic, and presentation templates. Preview any
              template, then use it to start building.
            </p>
            <div className="mt-6 flex max-w-2xl items-start gap-3 rounded-[var(--radius-lg)] border border-ok/30 bg-ok/5 px-4 py-3">
              <ShieldCheck className="mt-0.5 h-4 w-4 shrink-0 text-ok" aria-hidden="true" />
              <p className="font-body text-sm leading-relaxed text-fg-2">
                <span className="font-semibold text-fg">Verified PDF text contract.</span>{' '}
                Every built-in template is compiled in CI and checked for embedded Unicode mapping
                and readable text extraction. Inspect your edited result in Studio&apos;s ATS Text View;
                employer parsers may differ.
              </p>
            </div>
          </header>

          {/* Search + count */}
          <div className="mt-10 flex flex-col gap-4 border-t border-line pt-6 sm:flex-row sm:items-center sm:justify-between">
            <div className="relative w-full sm:max-w-xs">
              <Search className="pointer-events-none absolute left-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-fg-3" />
              <label htmlFor="template-search" className="sr-only">Search templates</label>
              <input
                ref={searchInputRef}
                id="template-search"
                type="text"
                placeholder="Search templates… (press /)"
                value={search}
                onChange={e => setSearch(e.target.value)}
                className="w-full rounded-[var(--radius-md)] border border-line bg-surface py-2.5 pl-9 pr-10 font-body text-sm text-fg outline-none transition duration-150 placeholder:text-fg-3 focus-visible:border-accent focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none"
              />
              {search && (
                <button
                  type="button"
                  aria-label="Clear search"
                  onClick={() => setSearch('')}
                  className="absolute right-1.5 top-1/2 flex h-8 w-8 -translate-y-1/2 items-center justify-center rounded-[var(--radius-sm)] text-fg-3 transition duration-150 hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent motion-reduce:transition-none"
                >
                  <X size={14} />
                </button>
              )}
            </div>
            <p className="font-ui text-xs uppercase tracking-[0.12em] text-fg-3" role="status" aria-live="polite">
              {loading && templates.length === 0
                ? 'Loading templates…'
                : `${filteredTemplates.length} template${filteredTemplates.length !== 1 ? 's' : ''}`}
            </p>
          </div>

          {/* Category tabs */}
          {loading && availableTemplates.length === 0 ? (
            <div className="mt-5 flex flex-wrap gap-2" role="status" aria-label="Loading template categories">
              {Array.from({ length: 4 }).map((_, i) => (
                <span key={i} className="h-9 w-24 rounded-[var(--radius-pill)] bg-surface-2 motion-safe:animate-pulse" />
              ))}
            </div>
          ) : (
            <div className="mt-5 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={() => setActiveCategory('all')}
                className={tabClass(effectiveActiveCategory === 'all')}
              >
                All ({availableTemplates.length})
              </button>
              {sortedCategories.map(cat => (
                <button
                  key={cat.category}
                  type="button"
                  onClick={() => setActiveCategory(cat.category)}
                  className={tabClass(effectiveActiveCategory === cat.category)}
                >
                  {cat.label} ({cat.count})
                </button>
              ))}
            </div>
          )}

          {templateUseFailure && (
            <div role="alert" className="mt-5 rounded-[var(--radius-lg)] border border-err/30 bg-err/10 p-4">
              <div className="flex items-start justify-between gap-3">
                <p className="text-sm font-semibold text-err">{templateUseFailure.title}</p>
                <span className="rounded border border-err/30 px-1.5 py-0.5 font-mono text-[9px] uppercase tracking-[0.1em] text-err">
                  {templateUseFailure.kind}
                </span>
              </div>
              <p className="mt-1 text-sm text-fg-2">{templateUseFailure.message}</p>
              <div className="mt-3 flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => retryTemplateUse(templateUseFailure.templateId)}
                  disabled={Boolean(usingTemplateId)}
                  className="rounded-[var(--radius-md)] bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg disabled:opacity-50"
                >
                  Retry template
                </button>
                <Link
                  href="/workspace"
                  className="rounded-[var(--radius-md)] border border-line-2 px-3 py-1.5 text-xs text-fg-2 hover:text-fg"
                >
                  Open workspace
                </Link>
              </div>
              {usingTemplateId && (
                <p className="mt-2 text-[10px] text-fg-3">
                  The current request is still in flight. Retry unlocks after it settles so a duplicate document is not created.
                </p>
              )}
            </div>
          )}

          {/* Template grid */}
          <div className="mt-10">
            <h2 className="sr-only">Template catalog</h2>
            {loading ? (
              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
                {Array.from({ length: 12 }).map((_, i) => (
                  <div
                    key={i}
                    className="h-64 rounded-[var(--radius-lg)] border border-line bg-surface-2 motion-safe:animate-pulse"
                  />
                ))}
              </div>
            ) : loadError ? (
              <div role="alert" className="flex flex-col items-center gap-3 border-t border-line py-20 text-center">
                <p className="font-body text-sm font-semibold text-err">Template library could not be loaded</p>
                <p className="max-w-md font-body text-sm text-fg-2">{loadError}</p>
                <button type="button" onClick={() => setLoadAttempt(value => value + 1)} className="rounded-[var(--radius-md)] bg-accent px-4 py-2 font-ui text-xs font-semibold uppercase tracking-[0.08em] text-accent-fg">Retry</button>
              </div>
            ) : filteredTemplates.length === 0 ? (
              <div className="flex flex-col items-center gap-3 border-t border-line py-20 text-center" role="status" aria-live="polite">
                <p className="font-body text-sm text-fg-2">No templates found</p>
                {search && (
                  <button
                    type="button"
                    onClick={() => setSearch('')}
                    className="font-ui text-xs uppercase tracking-[0.08em] text-accent-strong transition duration-150 hover:brightness-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none"
                  >
                    Clear search
                  </button>
                )}
              </div>
            ) : (
              <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
                {filteredTemplates.map(template => (
                  <div key={template.id} className="relative">
                    <TemplateCard
                      template={template}
                      onSelect={canCreateNewDocument ? handleUseTemplate : undefined}
                      onPreview={handlePreview}
                      disabled={usingTemplateId === template.id}
                      allowUse={canCreateNewDocument}
                    />
                    {usingTemplateId === template.id && (
                      <div role="status" aria-live="polite" className="absolute inset-0 z-10 flex items-center justify-center rounded-[var(--radius-lg)] bg-bg/80">
                        <div className="flex flex-col items-center gap-1 font-ui text-xs uppercase tracking-[0.08em] text-fg">
                          <div className="flex items-center gap-2">
                            <div className="h-4 w-4 animate-spin rounded-[var(--radius-pill)] border-2 border-line border-t-accent" />
                            {templateUseElapsed < 1 ? 'Preparing template…' : 'Creating document…'}
                          </div>
                          <span className="text-[10px] normal-case tracking-normal text-fg-3">
                            Step 2 of 3 · {templateUseElapsed}s / {ACTION_TIMEOUTS.templateUseMs / 1_000}s
                          </span>
                        </div>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      </div>

      <TemplatePreviewModal
        templateId={visiblePreviewTemplateId}
        onUse={handleUseFromPreview}
        onClose={handleClosePreview}
        allowUse={canCreateNewDocument}
      />
    </>
  )
}
