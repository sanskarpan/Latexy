import Link from 'next/link'
import { AlertTriangle, ArrowLeft, RotateCcw } from 'lucide-react'

import { resumeSourceEditorHref } from '@/lib/resume-navigation'

type OptimizeLoadStateProps = {
  state: 'loading' | 'timeout' | 'error'
  resumeId?: string
  message?: string
  onRetry?: () => void
}

/**
 * Presentational only: the optimize route renders this immediately so a slow
 * entitlement or resume request never leaves a blank spinner. Retry/Back are
 * always reachable without waiting for another request to settle.
 */
export default function OptimizeLoadState(props: OptimizeLoadStateProps) {
  if (props.state === 'loading') {
    return (
      <div className="content-shell min-h-screen space-y-6 pb-12" role="status" aria-live="polite" aria-busy="true">
        <header className="flex flex-col gap-4 sm:flex-row sm:items-end sm:justify-between">
          <div className="min-w-0">
            <p className="font-ui text-xs uppercase tracking-[0.16em] text-fg-3">Optimization</p>
            <h1 className="mt-2 text-3xl font-semibold tracking-tight text-fg">Targeted Optimization</h1>
            <p className="mt-1 text-sm text-fg-2">Loading your resume and preparing the editor…</p>
          </div>
          <span className="rounded-[var(--radius-md)] border border-line px-3 py-2 text-[10px] font-semibold uppercase tracking-[0.14em] text-fg-3">
            Preparing
          </span>
        </header>
        <div className="grid gap-6 lg:grid-cols-[380px_minmax(0,1fr)]">
          <div className="space-y-6" aria-hidden="true">
            {[0, 1, 2].map((index) => (
              <div key={index} className="h-40 animate-pulse rounded-[var(--radius-lg)] border border-line bg-surface" />
            ))}
          </div>
          <div className="grid gap-6 xl:grid-cols-2" aria-hidden="true">
            <div className="h-[420px] animate-pulse rounded-[var(--radius-lg)] border border-line bg-surface" />
            <div className="h-[420px] animate-pulse rounded-[var(--radius-lg)] border border-line bg-surface" />
          </div>
        </div>
      </div>
    )
  }

  const timedOut = props.state === 'timeout'
  return (
    <div className="content-shell flex min-h-[70vh] items-center justify-center px-6">
      <div role="alert" className="w-full max-w-lg rounded-[var(--radius-lg)] border border-err/20 bg-err/10 p-6 text-center">
        <AlertTriangle aria-hidden className="mx-auto h-6 w-6 text-err" />
        <h1 className="mt-3 text-lg font-semibold text-fg">
          {timedOut ? 'Optimization is taking longer than expected' : 'Optimization workspace could not be loaded'}
        </h1>
        <p className="mt-2 text-sm text-fg-2">
          {timedOut
            ? 'We could not finish loading this resume within 8 seconds. Your document is safe. Retry, or edit the source while availability recovers.'
            : props.message || 'We could not load this resume. Your document is safe. Retry, or edit the source.'}
        </p>
        <div className="mt-5 flex flex-wrap justify-center gap-2">
          <Link href={resumeSourceEditorHref(props.resumeId ?? '')} className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border border-line px-4 py-2 text-sm text-fg-2">
            <ArrowLeft size={13} aria-hidden />
            Back to editor
          </Link>
          <button type="button" onClick={props.onRetry} className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] bg-accent px-4 py-2 text-sm font-medium text-accent-fg">
            <RotateCcw size={13} aria-hidden />
            Retry
          </button>
        </div>
        <Link href="/workspace" className="mt-3 inline-block text-xs text-fg-3 underline">
          Back to workspace
        </Link>
      </div>
    </div>
  )
}
