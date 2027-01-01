'use client'

/**
 * TenantThemeSync — Feature 85F.
 *
 * Fetches GET /tenants/current-context once on mount and applies branding
 * via applyTenantTheme() so custom primary colors and logos take effect
 * before the first paint.  Renders nothing visible.
 */

import { useEffect } from 'react'
import { apiClient } from '@/lib/api-client'
import { applyTenantTheme, clearTenantTheme } from '@/lib/tenant-theme'

const FIRST_PARTY_HOSTS = new Set([
  'latexy.xyz',
  'www.latexy.xyz',
  'latexy.io',
  'www.latexy.io',
  'localhost',
  '127.0.0.1',
])
const FIRST_PARTY_HOST_SUFFIXES = ['.vercel.app', '.modal.run']
const TENANT_SUBDOMAIN_SUFFIX = '.latexy.io'

function normalizeHostname(hostname: string): string {
  return hostname.trim().toLowerCase().replace(/\.+$/, '')
}

function configuredAppHostname(): string | null {
  const configured = process.env.NEXT_PUBLIC_APP_URL
  if (!configured) return null
  try {
    return normalizeHostname(new URL(configured).hostname) || null
  } catch {
    return null
  }
}

function isFirstPartyHost(hostname: string): boolean {
  const normalized = normalizeHostname(hostname)
  if (!normalized) return false
  if (FIRST_PARTY_HOSTS.has(normalized)) return true
  if (FIRST_PARTY_HOST_SUFFIXES.some(suffix => normalized.endsWith(suffix))) return true
  // Remaining *.latexy.io hosts are official tenant subdomains, not app hosts.
  if (normalized.endsWith(TENANT_SUBDOMAIN_SUFFIX)) return false

  const appHostname = configuredAppHostname()
  if (!appHostname) return false
  if (appHostname.endsWith(TENANT_SUBDOMAIN_SUFFIX)) return normalized === appHostname
  return normalized === appHostname || normalized.endsWith(`.${appHostname}`)
}

export default function TenantThemeSync() {
  useEffect(() => {
    const hostname = window.location.hostname
    if (isFirstPartyHost(hostname)) {
      clearTenantTheme()
      return
    }

    apiClient.resolveTenantHost(hostname)
      .then(({ tenant }) => {
        if (tenant) {
          applyTenantTheme(tenant)
        } else {
          clearTenantTheme()
        }
      })
      .catch(() => {
        // Non-critical — theme injection is best-effort
      })
  }, [])

  return null
}
