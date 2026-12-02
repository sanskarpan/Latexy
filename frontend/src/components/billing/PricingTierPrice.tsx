'use client'

import { useEffect, useState } from 'react'
import { apiClient } from '@/lib/api-client'
import { formatCatalogPrice, type CatalogPlan } from '@/lib/plan-catalog'

type Catalog = Record<string, CatalogPlan>

// The marketing page renders one price line per tier. Share a single in-flight
// catalog request so four cards never cause four `/subscription/plans` calls.
let catalogRequest: Promise<{ plans: Catalog } | { error: string }> | null = null

function loadCatalog(force = false) {
  if (!force && catalogRequest) return catalogRequest
  catalogRequest = apiClient.getSubscriptionPlans()
    .then((response) => response.success && response.data
      ? { plans: response.data.plans as Catalog }
      : { error: response.error || 'Current pricing is temporarily unavailable.' })
    .catch((error: unknown) => ({
      error: error instanceof Error ? error.message : 'Current pricing is temporarily unavailable.',
    }))
    .then((result) => {
      if ('error' in result) catalogRequest = null
      return result
    })
  return catalogRequest
}

function priceLabel(plan: CatalogPlan): string {
  if (plan.price === 0) return 'Free'
  return formatCatalogPrice(plan.price, plan.currency)
}

function intervalLabel(plan: CatalogPlan): string {
  if (plan.price === 0) return 'forever'
  if (plan.purchase_type === 'one_time') return 'one-time'
  return plan.interval === 'year' ? 'per year' : plan.interval === 'week' ? 'per week' : 'per month'
}

/**
 * Live catalog price for one marketing tier. The id can have a separate annual
 * SKU (`pro_annual`); render both when the server exposes one.
 */
export default function PricingTierPrice({ planId }: { planId: string }) {
  const [catalog, setCatalog] = useState<Catalog | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let active = true
    void loadCatalog().then((result) => {
      if (!active) return
      if ('error' in result) setError(result.error)
      else setCatalog(result.plans)
    })
    return () => { active = false }
  }, [])

  if (planId === 'byok') {
    return (
      <p className="mt-3 min-h-10 font-body text-sm text-fg-2">
        Billed by your AI provider
      </p>
    )
  }

  if (error) {
    return (
      <p className="mt-3 min-h-10 font-body text-xs text-fg-3" role="status">
        Current price unavailable. See the live plan catalog below.
      </p>
    )
  }

  if (!catalog) {
    return (
      <div className="mt-3 min-h-10" role="status" aria-label="Loading price">
        <span className="inline-block h-4 w-24 animate-pulse rounded bg-surface-2" />
      </div>
    )
  }

  const monthly = catalog[planId]
  const annual = catalog[`${planId}_annual`]
    ?? Object.values(catalog).find((plan) => plan.plan_family === planId && plan.interval === 'year')

  if (!monthly && !annual) {
    return (
      <p className="mt-3 min-h-10 font-body text-xs text-fg-3" role="status">
        Current price unavailable. See the live plan catalog below.
      </p>
    )
  }

  return (
    <div className="mt-3 min-h-10 font-body text-sm text-fg-2">
      {monthly && (
        <p>
          <span className="text-xl font-semibold text-fg">{priceLabel(monthly)}</span>{' '}
          <span className="text-xs">{intervalLabel(monthly)}</span>
        </p>
      )}
      {annual && (
        <p className="mt-0.5 text-xs">
          <span className="font-semibold text-fg">{priceLabel(annual)}</span>{' '}
          {intervalLabel(annual)}
        </p>
      )}
      <p className="mt-1 text-xs text-fg-3">Same live catalog as billing. No sign-in required.</p>
    </div>
  )
}
