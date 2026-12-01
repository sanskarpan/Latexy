'use client'

import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useSession } from '@/lib/auth-client'
import Link from 'next/link'
import { usePathname } from 'next/navigation'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import { capabilityRouteFor } from '@/lib/capability-ui-policy'
import { createBootstrapDeadline } from '@/lib/optimize-bootstrap'
import CapabilityGate from '@/components/CapabilityGate'
import { CapabilityRecoveryContext, downloadCapabilityDraft, type CapabilityDraftRecovery } from '@/contexts/CapabilityRecoveryContext'

/** A route check must resolve or offer Retry/Back within this window. */
export const FEATURE_CHECK_TIMEOUT_MS = 8_000

/** Generation and optional editing modes only. Owned data, recovery, settings,
 * sharing revocation and billing management routes are deliberately reachable.
 */
export default function CapabilityRouteBoundary({ children }: { children: ReactNode }) {
  const pathname = usePathname()
  const { data: session, refetch: refetchSession } = useSession()
  const { can, loading, error, refresh } = useEntitlements()
  const identity = session?.user?.id ?? 'anonymous'
  const [checkTimedOut, setCheckTimedOut] = useState(false)
  const [recovery, setRecovery] = useState<CapabilityDraftRecovery | null>(null)
  const retained = useRef<{ identity: string; pathname: string } | null>(null)
  const policy = capabilityRouteFor(pathname)
  const feature = policy?.feature ?? null
  const shellWhileLoading = Boolean(policy?.shellWhileLoading)
  const allowed = !feature || can(feature)
  const unresolved = Boolean(feature) && !allowed && loading && !error
  if (retained.current?.identity !== identity || retained.current?.pathname !== pathname) retained.current = null
  if (allowed) retained.current = { identity, pathname }
  const ownedRecovery = recovery?.ownerId === identity && recovery.pathname === pathname ? recovery : null
  useEffect(() => {
    if (!feature || allowed || !unresolved) {
      setCheckTimedOut(false)
      return
    }
    const deadline = createBootstrapDeadline(() => setCheckTimedOut(true), FEATURE_CHECK_TIMEOUT_MS)
    deadline.start()
    return () => deadline.cancel()
  }, [feature, allowed, unresolved, pathname])
  useEffect(() => {
    if (allowed || !ownedRecovery?.dirty) return
    const warn = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [allowed, ownedRecovery?.dirty])
  if (!feature) return <>{children}</>
  const confirmLeave = (event: React.MouseEvent<HTMLAnchorElement>) => {
    if (ownedRecovery?.dirty && !window.confirm('This page contains unsaved builder fields. Download the current draft before leaving. Leave anyway?')) event.preventDefault()
  }
  const builderResumeId = /^\/workspace\/builder\/([^/]+)$/.exec(pathname)?.[1]
  // Every gated document tool can still hand the user its source editor.
  const toolResumeId = /^\/workspace\/([^/]+)\/(?:optimize|batch-tailor|career)\/?$/.exec(pathname)?.[1]
  const variantResumeId = /^\/workspace\/variant\/([^/]+)\/?$/.exec(pathname)?.[1]
  const sourceEditorId = builderResumeId && builderResumeId !== 'new'
    ? builderResumeId
    : variantResumeId ?? toolResumeId
  const availabilityFailed = Boolean(error) || checkTimedOut
  const retry = () => {
    setCheckTimedOut(false)
    if (typeof refetchSession === 'function') void Promise.resolve(refetchSession()).catch(() => {})
    refresh()
  }
  // A convenience page can show its own shell while grants resolve. Denied
  // requests still replace it once availability settles without the feature.
  const showShell = shellWhileLoading && !allowed && (unresolved || availabilityFailed)
  return (
    <CapabilityRecoveryContext.Provider value={setRecovery}>
      {/* Keep an already-open draft mounted during refresh/revocation. Inert +
          hidden removes every interaction while retaining unsaved local input.
          A different identity never receives the retained subtree. */}
      {showShell && <div role={availabilityFailed ? 'alert' : 'status'} aria-live="polite" className={`flex flex-wrap items-center justify-center gap-x-4 gap-y-2 border-b px-4 py-2 text-xs ${availabilityFailed ? 'border-warn/30 bg-warn/10 text-fg-2' : 'border-line bg-surface-2 text-fg-3'}`}>
        <span>
          {availabilityFailed
            ? 'Feature availability could not be verified. Optimize stays available from source while you retry.'
            : 'Checking feature availability in the background — your editor stays usable.'}
        </span>
        {availabilityFailed && <>
          <button type="button" onClick={retry} className="font-semibold text-accent-strong underline">Retry</button>
          <Link onClick={confirmLeave} href={sourceEditorId ? `/workspace/${encodeURIComponent(sourceEditorId)}/edit` : '/workspace'} className="font-semibold text-accent-strong underline">Back</Link>
        </>}
      </div>}
      {shellWhileLoading
        ? (allowed || showShell) && <div className="contents">{children}</div>
        : retained.current && <div hidden={!allowed} ref={(node) => { if (node) node.inert = !allowed }}>{children}</div>}
      {!allowed && !showShell && <div className="mx-auto max-w-xl space-y-4 px-4 py-12">
        <h1 className="text-2xl font-semibold text-fg">
          {loading && !availabilityFailed ? 'Checking feature availability' : availabilityFailed ? 'Feature availability could not be verified' : 'Feature unavailable'}
        </h1>
        <CapabilityGate feature={feature} fallback>{null}</CapabilityGate>
        {availabilityFailed && <div className="flex flex-wrap gap-4 text-sm text-accent-strong">
          <button type="button" onClick={retry} className="font-semibold underline">Retry</button>
          <Link onClick={confirmLeave} href="/workspace" className="font-semibold underline">Back to workspace</Link>
        </div>}
        {ownedRecovery && <div className="space-y-2 rounded-lg border border-warn/30 bg-warn/10 p-4 text-sm text-fg-2">
          <p>{ownedRecovery.dirty ? 'Your unsaved builder fields are still held in this page.' : 'Your current builder fields are still held in this page.'} Download them before navigating away. The source editor contains the last saved version.</p>
          <button type="button" className="font-semibold text-accent-strong underline" onClick={() => downloadCapabilityDraft(ownedRecovery)}>Download current builder draft (.json)</button>
        </div>}
        <p className="text-sm text-fg-3">Your saved documents and source editor remain available.</p>
        <div className="flex gap-4 text-sm text-accent-strong">
          {sourceEditorId && <Link onClick={confirmLeave} href={`/workspace/${encodeURIComponent(sourceEditorId)}/edit`}>Open source editor</Link>}
          <Link onClick={confirmLeave} href="/workspace">Back to workspace</Link>
        </div>
      </div>}
    </CapabilityRecoveryContext.Provider>
  )
}
