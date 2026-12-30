'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { apiClient, type BillingAvailability, type CurrentSubscriptionResponse } from '@/lib/api-client'

interface SubscriptionManagerProps {
  authToken: string | null
  billingStatus: BillingAvailability | null
  checkoutReturned?: boolean
  checkoutStatus?: 'failed' | 'cancelled' | null
  refreshKey?: number
  onUpgrade: () => void
  onLoaded?: (subscription: CurrentSubscriptionResponse | null) => void
}

export default function SubscriptionManager({ authToken, billingStatus, checkoutReturned = false, checkoutStatus = null, refreshKey = 0, onUpgrade, onLoaded }: SubscriptionManagerProps) {
  const dodoBackendReady = billingStatus?.provider === 'dodo'
  const [subscription, setSubscription] = useState<CurrentSubscriptionResponse | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [isCheckingCheckout, setIsCheckingCheckout] = useState(false)
  const [isReconciling, setIsReconciling] = useState(false)
  const [reconcileError, setReconcileError] = useState<string | null>(null)
  const [reconcileNotice, setReconcileNotice] = useState<string | null>(null)
  const [isCancelling, setIsCancelling] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // Cancellation failures are shown inline: the subscription is still live, so
  // replacing the card with an error would hide the state the user needs.
  const [cancelError, setCancelError] = useState<string | null>(null)
  const generationRef = useRef(0)
  const latestAuthTokenRef = useRef(authToken)
  const subscriptionRequestRef = useRef(0)
  const lastRefreshKeyRef = useRef(refreshKey)
  // Effect replays (Strict Mode, backend-readiness changes) share one
  // `/subscription/current` request. An explicit retry or refresh key bypasses
  // the cache so the latest billing state can be fetched on demand.
  const subscriptionFetchRef = useRef<{
    token: string
    promise: ReturnType<typeof apiClient.getCurrentSubscription>
  } | null>(null)
  const reconcileRequestRef = useRef<symbol | null>(null)
  const cancelRequestRef = useRef<symbol | null>(null)
  const autoReconcileRef = useRef<{
    token: string
    promise: ReturnType<typeof apiClient.reconcileSubscription>
  } | null>(null)
  // Invalidate during render, before another account's response can publish
  // between rendering its identity and running the replacement effect.
  if (latestAuthTokenRef.current !== authToken) {
    latestAuthTokenRef.current = authToken
    generationRef.current += 1
    autoReconcileRef.current = null
    subscriptionFetchRef.current = null
  }

  const captureRequestContext = useCallback(() => {
    const generation = generationRef.current
    return {
      authToken: authToken ?? '',
      isCurrent: () => generationRef.current === generation && latestAuthTokenRef.current === authToken,
    }
  }, [authToken])

  const fetchSubscription = useCallback(async (quiet = false, force = false): Promise<CurrentSubscriptionResponse | null> => {
    const context = captureRequestContext()
    const request = ++subscriptionRequestRef.current
    if (!quiet) {
      setIsLoading(true)
      setError(null)
    }
    // AuthSync owns the singleton token. Bind dispatch and completion to this
    // account without publishing or overwriting that token from a child.
    const tokenKey = authToken ?? ''
    const cached = subscriptionFetchRef.current
    const canReuse = !force && cached?.token === tokenKey
    const promise = canReuse
      ? cached.promise
      : apiClient.getCurrentSubscription(authToken ? context : undefined)
    if (!canReuse) subscriptionFetchRef.current = { token: tokenKey, promise }
    const response = await promise
    if (!response.success && subscriptionFetchRef.current?.promise === promise) {
      // A failed load should be retryable on the next explicit action.
      subscriptionFetchRef.current = null
    }
    if (!context.isCurrent() || request !== subscriptionRequestRef.current) return null
    setIsLoading(false)
    if (response.success && response.data) {
      setSubscription(response.data)
      onLoaded?.(response.data)
      setError(null)
      return response.data
    }
    if (!quiet) {
      onLoaded?.(null)
      setError(response.error || 'Failed to load subscription')
      setIsLoading(false)
    }
    return null
  }, [authToken, captureRequestContext, onLoaded])

  const showReconcileResult = (result: Awaited<ReturnType<typeof apiClient.reconcileSubscription>>) => {
    if (!result.success || !result.data) {
      setReconcileError(result.error || 'Unable to check payment status right now.')
    } else if (result.data.status === 'unavailable' ||
      (result.data.status === 'reconciled' && !result.data.success)) {
      setReconcileError(result.data.message || 'Unable to check payment status right now.')
    } else if (result.data.status === 'closed') {
      setReconcileNotice(result.data.message || 'This checkout is closed. Your current subscription state is shown below.')
    }
  }

  useEffect(() => {
    let timer: ReturnType<typeof setTimeout> | undefined
    let attempts = 0
    // Only an actual refresh-key change forces a new network read. Replayed
    // effects caused by backend-readiness updates reuse the mount cache.
    const forceRefresh = lastRefreshKeyRef.current !== refreshKey
    lastRefreshKeyRef.current = refreshKey
    const context = captureRequestContext()
    reconcileRequestRef.current = null
    cancelRequestRef.current = null
    setIsReconciling(false)
    setIsCancelling(false)
    setCancelError(null)
    setReconcileError(null)
    setReconcileNotice(null)
    if (!checkoutReturned) autoReconcileRef.current = null
    setIsCheckingCheckout(checkoutReturned && !checkoutStatus && dodoBackendReady)

    const load = async () => {
      const shouldReconcile = attempts === 0 && checkoutReturned && Boolean(authToken) && dodoBackendReady
      if (shouldReconcile && authToken) {
        const request = Symbol('automatic reconciliation')
        reconcileRequestRef.current = request
        setIsReconciling(true)
        // Effect replay or a changed return-status query can await the same
        // owner request. Each new effect owns its own completion and spinner.
        if (autoReconcileRef.current?.token !== authToken) {
          autoReconcileRef.current = {
            token: authToken,
            promise: apiClient.reconcileSubscription(context),
          }
        }
        try {
          const result = await autoReconcileRef.current.promise
          if (!context.isCurrent()) return
          showReconcileResult(result)
        } catch (reconcileFailure) {
          if (!context.isCurrent()) return
          setReconcileError(reconcileFailure instanceof Error
            ? reconcileFailure.message : 'Unable to check payment status right now.')
        } finally {
          if (context.isCurrent() && reconcileRequestRef.current === request) {
            reconcileRequestRef.current = null
            setIsReconciling(false)
          }
        }
      }
      if (!context.isCurrent()) return
      // Checkout polling is an explicit recovery flow, so each attempt must
      // see fresh state; a normal mount still reuses the single cached read.
      const current = await fetchSubscription(attempts > 0, forceRefresh || attempts > 0)
      if (!context.isCurrent()) return
      const paymentConfirmed = Boolean(current && current.planId !== 'free' &&
        ['active', 'cancel_scheduled'].includes(current.status))
      if (!checkoutReturned || checkoutStatus || paymentConfirmed || !dodoBackendReady || attempts >= 11) {
        setIsCheckingCheckout(false)
        return
      }
      attempts += 1
      timer = setTimeout(load, 2_500)
    }
    void load()
    return () => {
      generationRef.current += 1
      if (timer) clearTimeout(timer)
    }
  }, [authToken, checkoutReturned, checkoutStatus, dodoBackendReady, refreshKey, captureRequestContext, fetchSubscription])

  const pendingCheckout = Boolean(subscription && ['checkout_pending', 'checkout_unknown'].includes(subscription.status))

  const handleCheckPaymentStatus = async () => {
    if (!dodoBackendReady || !(checkoutReturned || pendingCheckout) || !authToken || reconcileRequestRef.current) return
    const context = captureRequestContext()
    const request = Symbol('manual reconciliation')
    reconcileRequestRef.current = request
    setIsReconciling(true)
    setReconcileError(null)
    setReconcileNotice(null)
    try {
      const result = await apiClient.reconcileSubscription(context)
      if (!context.isCurrent()) return
      showReconcileResult(result)
    } catch (reconcileFailure) {
      if (!context.isCurrent()) return
      setReconcileError(reconcileFailure instanceof Error
        ? reconcileFailure.message : 'Unable to check payment status right now.')
    } finally {
      if (context.isCurrent()) {
        // Entitlements always come from the authenticated current endpoint.
        await fetchSubscription(false, true)
        if (context.isCurrent() && reconcileRequestRef.current === request) {
          reconcileRequestRef.current = null
          setIsReconciling(false)
        }
      }
    }
  }

  const handleCancel = async () => {
    if (!dodoBackendReady || !subscription || !authToken || cancelRequestRef.current ||
      !confirm('Cancel renewal? Your paid access will continue through the current billing cycle.')) return
    const context = captureRequestContext()
    const request = Symbol('cancellation')
    cancelRequestRef.current = request
    setIsCancelling(true)
    setCancelError(null)
    try {
      const response = await apiClient.cancelSubscription(context)
      if (!context.isCurrent()) return
      if (!response.success) throw new Error(response.error || 'Failed to cancel subscription')
      await fetchSubscription(false, true)
    } catch (err) {
      if (context.isCurrent()) setCancelError(err instanceof Error ? err.message : 'Failed to cancel subscription')
    } finally {
      if (context.isCurrent() && cancelRequestRef.current === request) {
        cancelRequestRef.current = null
        setIsCancelling(false)
      }
    }
  }

  const checkoutRecovery = (checkoutReturned || pendingCheckout) && (
    <div className="mt-3 space-y-2">
      {checkoutStatus && <CheckoutNotice status={checkoutStatus} />}
      {(!subscription || subscription.planId === 'free' || !['active', 'cancel_scheduled'].includes(subscription.status)) && (
        <p role="status" className="text-xs text-fg-3">
          {reconcileNotice || (isCheckingCheckout
            ? 'Checking for your payment confirmation…'
            : 'Payment confirmation has not been verified. Your current plan remains unchanged.')}
        </p>
      )}
      {reconcileError && <p role="alert" className="text-xs text-err">{reconcileError}</p>}
      {authToken && dodoBackendReady && (
        <button
          type="button"
          onClick={() => { void handleCheckPaymentStatus() }}
          disabled={isReconciling}
          className="rounded-[var(--radius-md)] border border-line-2 px-3 py-2 text-sm text-fg hover:bg-surface-2 disabled:cursor-wait disabled:opacity-60"
        >
          {isReconciling ? 'Checking payment status…' : 'Check payment status'}
        </button>
      )}
    </div>
  )

  if (isLoading) {
    return (
      <div role="status" aria-label="Loading subscription state" className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
        <div className="flex items-center justify-between gap-3">
          <div className="h-5 w-28 animate-pulse rounded bg-surface-2" />
          <div className="h-6 w-20 animate-pulse rounded-full bg-surface-2" />
        </div>
        <div className="mt-3 h-4 w-48 animate-pulse rounded bg-surface-2" />
        <div className="mt-5 grid gap-3 sm:grid-cols-2">
          {Array.from({ length: 4 }).map((_, index) => (
            <div key={index} className="rounded-[var(--radius-lg)] border border-line bg-surface p-3">
              <div className="h-3 w-20 animate-pulse rounded bg-surface-2" />
              <div className="mt-2 h-5 w-16 animate-pulse rounded bg-surface-2" />
            </div>
          ))}
        </div>
        <div className="mt-4 h-10 w-32 animate-pulse rounded bg-surface-2" />
        <span className="sr-only">Loading subscription state…</span>
      </div>
    )
  }

  if (error) {
    return (
      <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
        <p role="alert" className="text-sm text-err">{error}</p>
        <button onClick={() => { void fetchSubscription(false, true) }} className="mt-3 rounded-[var(--radius-md)] border border-line-2 px-3 py-2 text-sm text-fg hover:bg-surface-2">
          Retry
        </button>
        {checkoutRecovery}
      </div>
    )
  }

  if (!subscription || subscription.planId === 'free') {
    return (
      <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 text-center">
        <h3 className="text-lg font-semibold text-fg">
          {subscription?.planName ?? 'Free Tier'}
        </h3>
        {/* Free-tier copy is intentionally independent of billingStatus.message,
            which explains why paid plans are unavailable and is unrelated to
            why this user is currently on Free. */}
        <p className="mt-1 text-sm text-fg-2">You&apos;re currently on the Free plan.</p>
        {subscription?.trial?.used && !subscription.trial.active && subscription.trial.endsAt && (
          <p className="mt-1 text-xs text-fg-3">
            Your trial ended on {new Date(subscription.trial.endsAt).toLocaleDateString()}.
          </p>
        )}
        {subscription?.trial?.conversionPrompt.visible && (
          <p role="status" className="mt-3 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 p-3 text-sm text-warn">
            {subscription.trial.conversionPrompt.message}
          </p>
        )}
        {subscription?.dunning?.visible && (
          <p role="alert" className="mt-3 rounded-[var(--radius-md)] border border-err/30 bg-err/10 p-3 text-sm text-err">
            {subscription.dunning.message}
          </p>
        )}
        {checkoutRecovery}
        {billingStatus && !billingStatus.available && (
          <p className="mt-1 text-xs text-fg-3">{billingStatus.message}</p>
        )}
        {billingStatus?.available && (
          <button onClick={onUpgrade} className="mt-4 rounded-[var(--radius-md)] bg-accent px-4 py-2 text-sm font-semibold text-accent-fg hover:brightness-110">
            {(subscription?.trial?.conversionPrompt.visible || subscription?.dunning?.visible)
              ? (subscription?.trial?.conversionPrompt.cta ?? subscription?.dunning?.cta ?? 'Browse Plans')
              : 'Browse Plans'}
          </button>
        )}
      </div>
    )
  }

  const trialActive = Boolean(subscription.trial?.active)
  const cancellationScheduled = subscription.status === 'cancel_scheduled'
  const oneTimeAccess = subscription.planId === 'weekly' || subscription.planId === 'lifetime'
  const renewalLabel = cancellationScheduled || ['past_due', 'on_hold'].includes(subscription.status) ? 'Access until' : 'Renews on'
  // Trials use their own end timestamp; currentPeriodEnd can describe the
  // first paid term after conversion or be absent on a server-granted trial.
  const trialEndsAt = subscription.trial?.endsAt ?? subscription.currentPeriodEnd
  const statusClass =
    subscription.status === 'active' && !trialActive
      ? 'text-ok border-ok/30 bg-ok/10'
      : 'text-warn border-warn/30 bg-warn/10'

  return (
    <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-lg font-semibold text-fg">{subscription.planName}</h3>
        <span className={`rounded-full border px-2 py-1 text-xs uppercase tracking-wider ${statusClass}`}>
          {trialActive ? 'Trial' : cancellationScheduled ? 'Cancellation scheduled' : oneTimeAccess ? 'One-time pass' : subscription.status}
        </span>
      </div>

      <div className="mt-2 text-sm text-fg-2">
        {trialActive
          ? trialEndsAt
            ? `Trial ends on ${new Date(trialEndsAt).toLocaleDateString()}`
            : 'Trial end date unavailable'
          : oneTimeAccess
            ? subscription.planId === 'lifetime'
              ? 'Lifetime access'
              : subscription.currentPeriodEnd
                ? `Access until ${new Date(subscription.currentPeriodEnd).toLocaleDateString()}`
                : 'Access end date unavailable'
            : subscription.currentPeriodEnd
              ? `${renewalLabel} ${new Date(subscription.currentPeriodEnd).toLocaleDateString()}`
              : 'No renewal date'}
      </div>
      {oneTimeAccess && !trialActive && (
        <p className="mt-1 text-xs text-fg-3">This one-time pass does not auto-renew.</p>
      )}

      {subscription.trial?.conversionPrompt.visible && (
        <p role="status" className="mt-3 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 p-3 text-sm text-warn">
          {subscription.trial.conversionPrompt.message}
          {typeof subscription.trial.daysRemaining === 'number' && trialActive
            ? ` ${subscription.trial.daysRemaining} day${subscription.trial.daysRemaining === 1 ? '' : 's'} remaining.`
            : ''}
        </p>
      )}
      {subscription.dunning?.visible && (
        <p role="alert" className="mt-3 rounded-[var(--radius-md)] border border-err/30 bg-err/10 p-3 text-sm text-err">
          {subscription.dunning.message}
        </p>
      )}

      {subscription.features.availabilityUnknown && (
        <p role="status" className="mt-4 text-sm text-fg-2">Current feature availability is temporarily unavailable. Your subscription details and cancellation controls remain available.</p>
      )}
      {checkoutRecovery}

      <div className="mt-4 grid gap-3 sm:grid-cols-2">
        <Metric label="Compilations" value={String(subscription.features.compilations)} />
        <Metric label="Optimizations" value={String(subscription.features.optimizations)} />
        <Metric
          label="History"
          value={subscription.features.historyRetention === 0 ? 'None' : `${subscription.features.historyRetention} days`}
        />
        <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-3">
          <p className="text-xs uppercase tracking-wider text-fg-3">Enabled Features</p>
          <div className="mt-2 flex flex-wrap gap-2 text-xs text-fg">
            {subscription.features.prioritySupport && <Tag text="Priority" />}
            {subscription.features.apiAccess && <Tag text={subscription.features.apiDailyLimit === undefined ? "API" : `API: ${subscription.features.apiDailyLimit} / day`} />}
            {subscription.features.customModels && <Tag text="Custom Models" />}
            {!subscription.features.prioritySupport && !subscription.features.apiAccess && !subscription.features.customModels && (
              <span className="text-fg-3">None</span>
            )}
          </div>
        </div>
      </div>

      <div className="mt-4 flex flex-wrap gap-2">
        <button
          onClick={onUpgrade}
          disabled={!billingStatus?.available || cancellationScheduled}
          className="rounded-[var(--radius-md)] border border-line-2 px-3 py-2 text-sm text-fg hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-60"
        >
          Change Plan
        </button>
        {subscription.status === 'active' && subscription.subscriptionId && !oneTimeAccess && (
          <button
            onClick={handleCancel}
            disabled={isCancelling || !dodoBackendReady}
            className="rounded-[var(--radius-md)] border border-err/30 bg-err/10 px-3 py-2 text-sm text-err hover:bg-err/20 disabled:opacity-60"
          >
            {isCancelling ? 'Cancelling...' : 'Cancel'}
          </button>
        )}
      </div>

      {cancelError && <p className="mt-4 text-sm text-err">{cancelError}</p>}

      {billingStatus && !billingStatus.available && (
        <p className="mt-4 text-sm text-warn">{billingStatus.message}</p>
      )}
    </div>
  )
}

function CheckoutNotice({ status }: { status: 'failed' | 'cancelled' }) {
  return (
    <p role="status" className="mt-3 text-sm text-warn">
      {status === 'failed'
        ? 'This checkout was reported as unsuccessful. Your current subscription status is shown below.'
        : 'This checkout was reported as cancelled. Your current subscription status is shown below.'}
    </p>
  )
}

function Metric({ label, value }: { label: string; value: string }) {
  return (
    <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-3">
      <p className="text-xs uppercase tracking-wider text-fg-3">{label}</p>
      <p className="mt-1 text-lg font-semibold text-accent-strong">{value}</p>
    </div>
  )
}

function Tag({ text }: { text: string }) {
  return <span className="rounded-full border border-accent bg-accent-soft px-2 py-1 text-accent-strong">{text}</span>
}
