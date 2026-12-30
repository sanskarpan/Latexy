'use client'

import { useEffect, useState } from 'react'
import { CheckCircle, Loader2, ShieldCheck, Unlink } from 'lucide-react'
import { apiClient, type DigiLockerStatusResponse } from '@/lib/api-client'
import {
  DIGILOCKER_VERIFIED_CAVEAT,
  DIGILOCKER_VERIFIED_LABEL,
  formatVerifiedAt,
} from '@/lib/identity-verification'
import { safeOAuthAuthorizationUrl } from '@/lib/oauth-navigation'

export default function IdentityVerificationCard() {
  const [status, setStatus] = useState<DigiLockerStatusResponse | null>(null)
  const [connecting, setConnecting] = useState(false)
  const [unlinking, setUnlinking] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let active = true
    apiClient
      .getDigiLockerStatus()
      .then((next) => {
        if (active) setStatus(next)
      })
      .catch(() => {
        // Unconfigured/unavailable verification stays hidden in Settings.
        if (active) setStatus(null)
      })
    return () => {
      active = false
    }
  }, [])

  if (!status) return null
  // Hide the pilot entirely when it is unconfigured and this account has no
  // existing verification. Existing verifications remain visible so a user can
  // unlink even after an operator disables the pilot.
  if (!status.enabled && !status.verified) return null

  async function handleConnect() {
    setConnecting(true)
    setError(null)
    try {
      const { authorization_url: rawAuthorizationUrl } = await apiClient.startDigiLockerVerification()
      const authorizationUrl = safeOAuthAuthorizationUrl(rawAuthorizationUrl, {
        hostname: 'digilocker.meripehchaan.gov.in',
        pathname: '/public/oauth2/1/authorize',
      })
      if (!authorizationUrl) {
        throw new Error('DigiLocker returned an invalid authorization URL. Please retry.')
      }
      window.location.assign(authorizationUrl)
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to start DigiLocker verification')
      setConnecting(false)
    }
  }

  async function handleUnlink() {
    setUnlinking(true)
    setError(null)
    try {
      await apiClient.unlinkDigiLockerVerification()
      setStatus((current) => current ? {
        ...current,
        verified: false,
        verified_at: null,
        assurance_level: null,
      } : current)
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : 'Failed to unlink DigiLocker verification')
    } finally {
      setUnlinking(false)
    }
  }

  const verifiedDate = formatVerifiedAt(status.verified_at)

  return (
    <div
      data-testid="identity-verification-card"
      className="rounded-[var(--radius-lg)] border border-line bg-surface p-6 space-y-4"
    >
      <div className="flex items-center gap-2.5">
        <div className="flex h-7 w-7 items-center justify-center rounded-[var(--radius-md)] bg-accent-soft">
          <ShieldCheck size={14} className="text-accent-strong" />
        </div>
        <h2 className="text-base font-semibold text-fg">Identity verification</h2>
      </div>

      {status.verified ? (
        <div className="space-y-3">
          <div className="flex min-w-0 items-center gap-3">
            <div className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-ok/15">
              <CheckCircle size={14} className="text-ok" />
            </div>
            <div className="min-w-0">
              <p className="text-sm font-medium text-fg">{DIGILOCKER_VERIFIED_LABEL}</p>
              {verifiedDate && (
                <p className="text-[11px] text-fg-3">Verified on {verifiedDate}</p>
              )}
            </div>
          </div>
          <p className="text-[11px] leading-relaxed text-fg-3">{DIGILOCKER_VERIFIED_CAVEAT}</p>
          <p className="text-[11px] leading-relaxed text-fg-3">
            This verification is private to your Settings and is not shown on your public
            portfolio. Latexy stores only a one-way HMAC identifier and the verification time.
          </p>
          <button
            type="button"
            onClick={handleUnlink}
            disabled={unlinking}
            className="flex items-center gap-1.5 rounded-[var(--radius-md)] border border-err/20 px-3 py-1.5 text-[11px] font-medium text-err transition hover:bg-err/10 disabled:opacity-40"
          >
            {unlinking ? <Loader2 size={11} className="animate-spin" /> : <Unlink size={11} />}
            {unlinking ? 'Unlinking…' : 'Unlink DigiLocker verification'}
          </button>
        </div>
      ) : status.enabled ? (
        <div className="space-y-3">
          <p className="text-[12px] leading-relaxed text-fg-3">
            Verify your identity through DigiLocker, India&apos;s national digital document
            wallet. Latexy never receives your documents and stores only a one-way HMAC
            identifier with the verification time — never your raw DigiLocker ID or tokens.
          </p>
          <button
            type="button"
            onClick={handleConnect}
            disabled={connecting}
            className="flex items-center gap-2 rounded-[var(--radius-md)] bg-accent-soft px-4 py-2 text-sm font-semibold text-accent-strong ring-1 ring-accent/20 transition hover:brightness-110 disabled:cursor-not-allowed disabled:opacity-50"
          >
            {connecting ? <Loader2 size={14} className="animate-spin" /> : <ShieldCheck size={14} />}
            {connecting ? 'Redirecting…' : 'Verify with DigiLocker'}
          </button>
          <p className="text-[10px] leading-relaxed text-fg-3">
            Verification is private to Settings. It is not a background check and not a
            government endorsement.
          </p>
        </div>
      ) : null}

      {error && (
        <p
          role="alert"
          className="rounded-[var(--radius-md)] bg-err/10 px-3 py-2 text-[11px] text-err ring-1 ring-err/20"
        >
          {error}
        </p>
      )}
    </div>
  )
}
