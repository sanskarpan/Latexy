'use client'

import { Suspense, useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useSearchParams } from 'next/navigation'
import { Check, CircleAlert, Loader2, ShieldCheck, X } from 'lucide-react'
import { apiClient } from '@/lib/api-client'
import { useRequireAuth } from '@/hooks/useRequireAuth'
import {
  DIGILOCKER_VERIFIED_CAVEAT,
  DIGILOCKER_VERIFIED_LABEL,
  classifyDigiLockerTicketFailure,
  digiLockerCallbackErrorMessage,
  formatVerifiedAt,
} from '@/lib/identity-verification'

type Status = 'verifying' | 'success' | 'expired' | 'error'

function VerifyIdentityInner() {
  const params = useSearchParams()
  const { session, isPending } = useRequireAuth()
  const ticket = params.get('ticket')
  const urlError = params.get('error')
  const ranRef = useRef(false)
  const [status, setStatus] = useState<Status>('verifying')
  const [message, setMessage] = useState('')
  const [verifiedAt, setVerifiedAt] = useState<string | null>(null)

  useEffect(() => {
    if (isPending || !session || ranRef.current) return
    ranRef.current = true

    if (urlError) {
      setStatus(urlError === 'expired' ? 'expired' : 'error')
      setMessage(digiLockerCallbackErrorMessage(urlError))
      return
    }
    if (!ticket) {
      setStatus('error')
      setMessage('No DigiLocker verification ticket was provided. Start again from Settings.')
      return
    }

    // The completion ticket is one-time and owner-scoped on the server; this
    // page redeems it exactly once after the authenticated session is ready.
    apiClient
      .completeDigiLockerVerification(ticket)
      .then((result) => {
        if (!result?.verified) {
          setStatus('error')
          setMessage('DigiLocker verification could not be confirmed. Please try again from Settings.')
          return
        }
        setVerifiedAt(result.verified_at)
        setStatus('success')
      })
      .catch((err: unknown) => {
        const errorMessage = err instanceof Error ? err.message : ''
        setStatus(classifyDigiLockerTicketFailure(errorMessage))
        setMessage(
          classifyDigiLockerTicketFailure(errorMessage) === 'expired'
            ? 'This verification link is invalid or has expired. Return to Settings to start again.'
            : 'DigiLocker verification could not be completed. Please try again from Settings.',
        )
      })
  }, [isPending, session, ticket, urlError])

  const formattedVerifiedAt = formatVerifiedAt(verifiedAt)

  return (
    <div className="flex min-h-[80vh] items-center justify-center bg-bg px-5 py-16 sm:px-8">
      <div
        data-testid="verify-identity-card"
        className="w-full max-w-md rounded-[var(--radius-lg)] border border-line bg-surface p-8 text-center shadow-[var(--shadow-2)] sm:p-10"
        aria-live="polite"
      >
        {status === 'verifying' && (
          <>
            <div
              className="mx-auto flex h-12 w-12 items-center justify-center rounded-[var(--radius-md)] border border-line-2 bg-surface-2 text-fg-3"
              aria-hidden="true"
            >
              <Loader2 className="h-6 w-6 motion-safe:animate-spin motion-reduce:animate-none" strokeWidth={2} />
            </div>
            <h1 className="mt-6 font-display text-2xl font-semibold text-fg">
              Verifying with DigiLocker&hellip;
            </h1>
            <p className="mt-3 font-body text-sm text-fg-2">
              Confirming your one-time verification response.
            </p>
          </>
        )}

        {status === 'success' && (
          <>
            <div
              className="mx-auto flex h-12 w-12 items-center justify-center rounded-[var(--radius-md)] border border-line-2 bg-accent-soft text-accent-strong"
              aria-hidden="true"
            >
              <Check className="h-6 w-6" strokeWidth={2} />
            </div>
            <h1 className="mt-6 font-display text-2xl font-semibold text-fg">
              {DIGILOCKER_VERIFIED_LABEL}
            </h1>
            {formattedVerifiedAt && (
              <p className="mt-2 font-body text-sm text-fg-2">Verified on {formattedVerifiedAt}</p>
            )}
            <p className="mt-3 font-body text-sm text-fg-2">{DIGILOCKER_VERIFIED_CAVEAT}</p>
            <p className="mt-3 font-body text-xs text-fg-3">
              This verification is private to your Settings and is not shown on your public
              portfolio.
            </p>
            <Link
              href="/settings"
              className="mt-8 inline-flex min-h-[44px] items-center justify-center rounded-[var(--radius-md)] bg-accent px-6 py-3 font-ui text-sm font-semibold uppercase tracking-[0.06em] text-accent-fg transition duration-150 hover:brightness-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none"
            >
              Back to Settings
            </Link>
          </>
        )}

        {status === 'expired' && (
          <>
            <div
              className="mx-auto flex h-12 w-12 items-center justify-center rounded-[var(--radius-md)] border border-line-2 bg-surface-2 text-fg-3"
              aria-hidden="true"
            >
              <ShieldCheck className="h-6 w-6" strokeWidth={2} />
            </div>
            <h1 className="mt-6 font-display text-2xl font-semibold text-fg">
              Verification link expired
            </h1>
            <p className="mt-3 font-body text-sm text-fg-2">
              {message || 'This verification link is invalid or has expired.'}
            </p>
            <Link
              href="/settings"
              className="mt-8 inline-flex min-h-[44px] items-center justify-center rounded-[var(--radius-md)] bg-accent px-6 py-3 font-ui text-sm font-semibold uppercase tracking-[0.06em] text-accent-fg transition duration-150 hover:brightness-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none"
            >
              Back to Settings
            </Link>
          </>
        )}

        {status === 'error' && (
          <>
            <div
              className="mx-auto flex h-12 w-12 items-center justify-center rounded-[var(--radius-md)] border border-line-2 bg-surface-2 text-err"
              aria-hidden="true"
            >
              <X className="h-6 w-6" strokeWidth={2} />
            </div>
            <h1 className="mt-6 font-display text-2xl font-semibold text-fg">
              Verification failed
            </h1>
            <p className="mt-3 flex items-start justify-center gap-2 font-body text-sm text-err" role="alert">
              <CircleAlert className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <span>{message || 'DigiLocker verification could not be completed.'}</span>
            </p>
            <Link
              href="/settings"
              className="mt-8 inline-flex min-h-[44px] items-center justify-center rounded-[var(--radius-md)] bg-accent px-6 py-3 font-ui text-sm font-semibold uppercase tracking-[0.06em] text-accent-fg transition duration-150 hover:brightness-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none"
            >
              Back to Settings
            </Link>
          </>
        )}
      </div>
    </div>
  )
}

export default function VerifyIdentityPage() {
  return (
    <Suspense fallback={null}>
      <VerifyIdentityInner />
    </Suspense>
  )
}
