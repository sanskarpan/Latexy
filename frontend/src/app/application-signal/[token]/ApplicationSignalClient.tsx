'use client'

import { useEffect, useRef, useState } from 'react'
import { useParams } from 'next/navigation'
import { Flag, RefreshCw, ShieldCheck } from 'lucide-react'
import { apiClient, type PublicApplicationSignalResponse } from '@/lib/api-client'

/**
 * Public, opt-in priority signal page.
 *
 * Shows only the server-provided priority label and self-reported disclosure.
 * No company, role, outcomes, notes, email, events or token text is rendered;
 * the page carries `ph-no-capture` and makes no tracking call itself.
 */
export default function ApplicationSignalClient() {
  const { token } = useParams<{ token: string }>()
  const [data, setData] = useState<PublicApplicationSignalResponse | null>(null)
  const [error, setError] = useState(false)
  const [loading, setLoading] = useState(true)
  const [retryKey, setRetryKey] = useState(0)
  const requestGeneration = useRef(0)

  useEffect(() => {
    const generation = ++requestGeneration.current
    if (!token) {
      setData(null)
      setError(true)
      setLoading(false)
      return () => {
        if (requestGeneration.current === generation) requestGeneration.current += 1
      }
    }
    setLoading(true)
    setError(false)
    setData(null)
    const isCurrent = () => requestGeneration.current === generation
    apiClient
      .getPublicApplicationSignal(token)
      .then((response) => {
        if (!isCurrent()) return
        // Render only the two allowlisted public fields plus the boolean.
        if (response.priority !== true || typeof response.label !== 'string' || typeof response.disclosure !== 'string') {
          setError(true)
          return
        }
        setData({
          priority: true,
          label: response.label,
          disclosure: response.disclosure,
        })
      })
      .catch(() => {
        if (isCurrent()) setError(true)
      })
      .finally(() => {
        if (isCurrent()) setLoading(false)
      })
    return () => {
      if (requestGeneration.current === generation) requestGeneration.current += 1
    }
  }, [token, retryKey])

  return (
    <main
      className="ph-no-capture flex min-h-screen items-center justify-center bg-bg px-5 py-12 text-fg"
      data-ph-no-capture
    >
      <div className="w-full max-w-md rounded-[var(--radius-lg)] border border-line bg-surface p-7 shadow-sm">
        <div className="flex items-center justify-between gap-3">
          <p className="font-ui text-[11px] font-semibold uppercase tracking-[0.16em] text-fg-3">
            Latexy application signal
          </p>
          <span className="inline-flex items-center gap-1 rounded-full bg-surface-2 px-2 py-1 text-[10px] font-semibold text-fg-3 ring-1 ring-line">
            <ShieldCheck size={11} aria-hidden="true" /> No-index page
          </span>
        </div>

        {loading ? (
          <div role="status" aria-live="polite" className="mt-8 flex items-center gap-2 text-sm text-fg-2">
            <RefreshCw size={15} className="animate-spin" aria-hidden="true" /> Loading signal…
          </div>
        ) : error || !data ? (
          <div role="alert" className="mt-8">
            <h1 className="text-lg font-semibold text-fg">Signal unavailable</h1>
            <p className="mt-2 text-sm leading-relaxed text-fg-2">
              This signal is unavailable or is no longer being shared.
            </p>
            <button
              type="button"
              onClick={() => setRetryKey((key) => key + 1)}
              className="mt-5 inline-flex items-center gap-1.5 rounded-[var(--radius-md)] border border-line-2 px-3 py-2 text-xs font-semibold text-fg-2 hover:bg-surface-2"
            >
              <RefreshCw size={13} aria-hidden="true" /> Check again
            </button>
          </div>
        ) : (
          <div className="mt-8">
            <div className="flex h-12 w-12 items-center justify-center rounded-full bg-accent-soft text-accent-strong ring-1 ring-accent/20">
              <Flag size={21} aria-hidden="true" />
            </div>
            <p className="mt-5 text-[11px] font-semibold uppercase tracking-[0.14em] text-accent-strong">
              Self-reported · not employer-verified
            </p>
            <h1 className="mt-1.5 font-display text-3xl font-semibold tracking-tight text-fg">
              {data.label}
            </h1>
            <p className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2 p-3 text-sm leading-relaxed text-fg-2">
              {data.disclosure}
            </p>
            <p className="mt-4 text-xs leading-relaxed text-fg-3">
              This page shows only the candidate&apos;s self-reported priority label and its
              disclosure. It contains no company, role, application outcome, note, contact
              information, or visitor tracking.
            </p>
          </div>
        )}
      </div>
    </main>
  )
}
