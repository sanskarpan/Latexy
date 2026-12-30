'use client'

import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useParams } from 'next/navigation'
import Link from 'next/link'
import { FileText, Loader2, AlertCircle, EyeOff, RefreshCw } from 'lucide-react'
import { apiClient, type SharedResumeResponse } from '@/lib/api-client'
import { classifyShareLinkError, SHARE_LINK_ERROR_COPY, type ShareLinkErrorKind } from '@/lib/share-link-state'
import ReviewCommentsPanel from '@/components/ReviewCommentsPanel'

export default function SharedResumePage() {
  const { token } = useParams<{ token: string }>()
  const [data, setData] = useState<SharedResumeResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [errorKind, setErrorKind] = useState<ShareLinkErrorKind | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [view, setView] = useState<'pdf' | 'text'>('pdf')
  const [retryKey, setRetryKey] = useState(0)
  const requestGeneration = useRef(0)

  useEffect(() => {
    const generation = ++requestGeneration.current
    if (!token) {
      setData(null)
      setError(null)
      setErrorKind(null)
      setIsLoading(false)
      return () => {
        if (requestGeneration.current === generation) requestGeneration.current += 1
      }
    }

    setData(null)
    setError(null)
    setErrorKind(null)
    setIsLoading(true)

    const isCurrent = () => requestGeneration.current === generation
    apiClient
      .getSharedResume(token)
      .then((response) => {
        if (isCurrent()) setData(response)
      })
      .catch((err: unknown) => {
        if (!isCurrent()) return
        const msg = err instanceof Error ? err.message : String(err)
        const kind = classifyShareLinkError(msg)
        setErrorKind(kind)
        if (kind === 'unknown') {
          setError('Something went wrong loading this resume.')
        } else {
          setError(SHARE_LINK_ERROR_COPY[kind].message)
        }
      })
      .finally(() => {
        if (isCurrent()) setIsLoading(false)
      })

    return () => {
      if (requestGeneration.current === generation) requestGeneration.current += 1
    }
  }, [token, retryKey])

  if (isLoading) {
    return (
      <div className="ph-no-capture flex min-h-screen items-center justify-center bg-bg" data-ph-no-capture>
        <div role="status" aria-live="polite" className="flex flex-col items-center gap-3">
          <Loader2 size={28} aria-hidden="true" className="animate-spin text-fg-3" />
          <p className="text-sm text-fg-3">Loading resume…</p>
        </div>
      </div>
    )
  }

  if (errorKind === 'no-artifact' || errorKind === 'artifact-unavailable') {
    const copy = SHARE_LINK_ERROR_COPY[errorKind]
    return (
      <PublicShell>
        <div className="w-full max-w-lg rounded-[var(--radius-md)] border border-line bg-surface p-8">
          <div className="mb-4 flex justify-center">
            <div className="flex h-12 w-12 items-center justify-center rounded-full bg-accent-soft ring-1 ring-accent">
              <FileText size={22} aria-hidden="true" className="text-accent-strong" />
            </div>
          </div>
          <div role="alert">
            <h1 className="text-center text-lg font-semibold text-fg">{copy.title}</h1>
            <p className="mt-2 text-sm text-fg-2">{copy.message}</p>
          </div>
          <ol className="mt-4 space-y-1.5 rounded-[var(--radius-md)] border border-line bg-surface-2 p-4 text-xs text-fg-2">
            <li>1. Open the résumé in the Latexy workspace.</li>
            <li>2. Compile the latest source and accept the PDF build.</li>
            <li>3. Return here and check again.</li>
          </ol>
          <div className="mt-6 flex flex-wrap justify-center gap-2">
            <button
              type="button"
              onClick={() => { setIsLoading(true); setRetryKey((key) => key + 1) }}
              className="inline-flex items-center gap-2 rounded-[var(--radius-md)] bg-accent px-4 py-2 text-xs font-semibold text-accent-fg transition hover:brightness-110"
            >
              <RefreshCw size={14} aria-hidden="true" /> Check again
            </button>
            <Link
              href="/workspace"
              className="rounded-[var(--radius-md)] border border-line-2 bg-surface-2 px-4 py-2 text-xs font-semibold text-fg-2 transition hover:text-fg"
            >
              Open workspace
            </Link>
          </div>
        </div>
        <PublicFooter />
      </PublicShell>
    )
  }

  if (error || !data) {
    return (
      <PublicShell>
        <div className="w-full max-w-md rounded-[var(--radius-md)] border border-line bg-surface p-8 text-center">
          <div className="mb-4 flex justify-center">
            <div className="flex h-12 w-12 items-center justify-center rounded-full bg-err/10 ring-1 ring-err/20">
              <AlertCircle size={22} aria-hidden="true" className="text-err" />
            </div>
          </div>
          <div role="alert">
            <h1 className="text-lg font-semibold text-fg">Link unavailable</h1>
            <p className="mt-2 text-sm text-fg-2">
              {error ?? 'This share link is not available.'}
            </p>
          </div>
          <Link
            href="/"
            className="mt-6 inline-block rounded-[var(--radius-md)] border border-line-2 bg-surface-2 px-4 py-2 text-xs font-semibold text-fg-2 transition hover:bg-surface-2"
          >
            Go to Latexy
          </Link>
        </div>
        <PublicFooter />
      </PublicShell>
    )
  }

  if (data.anonymous_processing) {
    return (
      <div className="ph-no-capture flex min-h-screen flex-col bg-bg" data-ph-no-capture>
        <div className="content-shell flex flex-1 items-center justify-center py-12">
          <div className="w-full max-w-3xl rounded-[var(--radius-md)] border border-line bg-surface p-6 sm:p-8">
            <div className="flex items-start gap-3">
              <EyeOff size={20} aria-hidden="true" className="mt-0.5 shrink-0 text-accent-strong" />
              <div>
                <h1 className="text-lg font-semibold text-fg">Anonymous PDF not available yet</h1>
                <p role="status" aria-live="polite" className="mt-1 text-sm text-fg-2">
                  The original PDF is never shown. Check again after compilation. If the PDF stays
                  unavailable, ask the owner to regenerate the anonymous copy. The redacted text
                  alternative is available below.
                </p>
              </div>
            </div>
            <button
              type="button"
              onClick={() => { setIsLoading(true); setRetryKey((key) => key + 1) }}
              className="mt-5 inline-flex items-center gap-2 rounded-[var(--radius-md)] border border-line-2 px-3 py-2 text-sm font-semibold text-fg-2 hover:text-fg"
            >
              <RefreshCw size={14} aria-hidden="true" /> Check again
            </button>
            <section aria-labelledby="accessible-resume-heading" className="mt-8 border-t border-line pt-6">
              <h2 id="accessible-resume-heading" className="text-base font-semibold text-fg">
                Accessible text
              </h2>
              <div
                role="region"
                aria-label="Accessible redacted resume text"
                tabIndex={0}
                className="mt-3 max-h-[60vh] overflow-auto rounded-[var(--radius-md)]"
              >
                <pre className="whitespace-pre-wrap font-sans text-sm leading-relaxed text-fg-2">
                  {data.accessible_text || 'The text alternative is not available yet.'}
                </pre>
              </div>
            </section>
          </div>
        </div>
      </div>
    )
  }

  if (!data.pdf_url) {
    const copy = SHARE_LINK_ERROR_COPY['no-artifact']
    return (
      <PublicShell>
        <div className="w-full max-w-lg rounded-[var(--radius-md)] border border-line bg-surface p-8">
          <div role="alert">
            <h1 className="text-center text-lg font-semibold text-fg">{copy.title}</h1>
            <p className="mt-2 text-sm text-fg-2">{copy.message}</p>
          </div>
          <div className="mt-6 flex flex-wrap justify-center gap-2">
            <button
              type="button"
              onClick={() => { setIsLoading(true); setRetryKey((key) => key + 1) }}
              className="inline-flex items-center gap-2 rounded-[var(--radius-md)] bg-accent px-4 py-2 text-xs font-semibold text-accent-fg transition hover:brightness-110"
            >
              <RefreshCw size={14} aria-hidden="true" /> Check again
            </button>
            <Link
              href="/workspace"
              className="rounded-[var(--radius-md)] border border-line-2 bg-surface-2 px-4 py-2 text-xs font-semibold text-fg-2 transition hover:text-fg"
            >
              Open workspace
            </Link>
          </div>
        </div>
        <PublicFooter />
      </PublicShell>
    )
  }

  const showReviewPdf = Boolean(data.review_comments && data.pdf_url)

  return (
    <div className="ph-no-capture flex min-h-screen flex-col bg-bg" data-ph-no-capture>
      {data.is_anonymous && (
        <div role="status" className="flex items-center justify-center gap-2 border-b border-warn/30 bg-warn/10 px-4 py-2 text-xs font-medium text-warn">
          <EyeOff size={13} aria-hidden="true" />
          Anonymous review copy — detected personal identifiers have been redacted.
        </div>
      )}
      {/* Minimal header */}
      <header className="flex h-10 shrink-0 items-center justify-between border-b border-line bg-surface px-4">
        <div className="flex min-w-0 items-center gap-2">
          <FileText size={13} aria-hidden="true" className="text-fg-3" />
          <h1 id="shared-resume-title" className="truncate max-w-[300px] text-sm font-medium text-fg-2">
            {data.resume_title}
          </h1>
          <span className="rounded bg-surface-2 px-1.5 py-0.5 text-[10px] font-medium text-fg-3">
            View only
          </span>
        </div>
        <div role="group" aria-label="Document view" className="flex items-center gap-1">
          <button
            type="button"
            aria-pressed={view === 'pdf'}
            aria-controls="shared-pdf-view"
            onClick={() => setView('pdf')}
            className={`rounded px-2 py-1 text-xs transition ${view === 'pdf' ? 'bg-surface-2 text-fg' : 'text-fg-3 hover:text-fg-2'}`}
          >
            PDF
          </button>
          <button
            type="button"
            aria-pressed={view === 'text'}
            aria-controls="shared-text-view"
            onClick={() => setView('text')}
            className={`rounded px-2 py-1 text-xs transition ${view === 'text' ? 'bg-surface-2 text-fg' : 'text-fg-3 hover:text-fg-2'}`}
          >
            Accessible text
          </button>
        </div>
      </header>

      {/* PDF viewer */}
      <div className="flex min-h-0 flex-1 flex-col md:flex-row">
        <div className="min-h-0 min-w-0 flex-1">
          <div id="shared-pdf-view" hidden={view !== 'pdf' || showReviewPdf} className="h-full">
            {view === 'pdf' && !showReviewPdf && (
              <iframe
                src={data.pdf_url}
                className="h-full w-full"
                style={{ minHeight: 'calc(100vh - 40px)' }}
                title={`${data.resume_title} PDF`}
              />
            )}
          </div>
          {view === 'pdf' && showReviewPdf && (
            <ReviewCommentsPanel shareToken={token} pdfUrl={data.pdf_url} title="Review comments" />
          )}
          <div id="shared-text-view" hidden={view !== 'text'} className="h-full">
            {view === 'text' && (
              <article className="content-shell w-full py-10" aria-labelledby="shared-resume-title">
                <h2 className="font-display text-3xl font-semibold text-fg">
                  {data.resume_title}
                </h2>
                <div
                  role="region"
                  aria-label={`${data.resume_title} accessible text`}
                  tabIndex={0}
                  className="mt-6 max-h-[70vh] overflow-auto rounded-[var(--radius-md)]"
                >
                  <pre className="whitespace-pre-wrap font-sans text-base leading-relaxed text-fg-2">
                    {data.accessible_text || 'The text alternative is not available for this document.'}
                  </pre>
                </div>
              </article>
            )}
          </div>
        </div>
        {data.review_comments && token && !(view === 'pdf' && data.pdf_url) && (
          <aside className="min-h-[24rem] w-full shrink-0 border-t border-line bg-surface md:min-h-0 md:w-80 md:border-l md:border-t-0">
            <ReviewCommentsPanel shareToken={token} pdfUrl={data.pdf_url} />
          </aside>
        )}
      </div>

      {/* Footer */}
      <footer className="flex h-8 shrink-0 items-center justify-center border-t border-line bg-surface">
        <p className="text-[10px] text-fg-3">
          Powered by{' '}
          <Link href="/" className="text-fg-3 hover:text-fg-2 transition">
            Latexy
          </Link>{' '}
          — Build your LaTeX resume at latexy.xyz
        </p>
      </footer>
    </div>
  )
}

function PublicShell({ children }: { children: ReactNode }) {
  return (
    <div className="ph-no-capture flex min-h-screen flex-col items-center justify-center bg-bg px-4" data-ph-no-capture>
      {children}
    </div>
  )
}

function PublicFooter() {
  return (
    <p className="mt-6 text-[11px] text-fg-3">
      Powered by{' '}
      <Link href="/" className="text-fg-3 transition hover:text-fg-2">
        Latexy
      </Link>{' '}
      — Build your LaTeX resume
    </p>
  )
}
