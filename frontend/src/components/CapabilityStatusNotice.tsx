'use client'

import { usePathname } from 'next/navigation'
import { useEntitlements } from '@/contexts/EntitlementsContext'

const PUBLIC_MARKETING_ROUTES = [
  '/',
  '/pricing',
  '/platform',
  '/resources',
  '/templates',
  '/privacy',
  '/terms',
  '/login',
  '/signup',
]

/**
 * Keep core documents usable while making failed optional-tool checks explicit.
 * Public marketing pages must never show a technical availability alert; the
 * primary CTA stays available and the studio page owns the gate.
 */
export default function CapabilityStatusNotice() {
  const { error, refresh } = useEntitlements()
  const pathname = usePathname() || '/'
  const publicMarketing =
    PUBLIC_MARKETING_ROUTES.includes(pathname) ||
    PUBLIC_MARKETING_ROUTES.some(route => route !== '/' && pathname.startsWith(`${route}/`))

  if (!error || publicMarketing) return null
  return (
    <div role="alert" className="flex flex-wrap items-center justify-center gap-3 border-b border-warn/30 bg-warn/10 px-4 py-2 text-xs text-fg-2">
      <span>New work is unavailable while feature access is checked. Your saved documents and source remain available.</span>
      <button type="button" onClick={refresh} className="font-semibold text-accent-strong underline">Retry feature access</button>
    </div>
  )
}
