'use client'

import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { usePathname } from 'next/navigation'
import { useSession } from '@/lib/auth-client'
import { apiClient, type EligibleSurvey } from '@/lib/api-client'
import {
  ANALYTICS_CONSENT_EVENT,
  ANALYTICS_CONSENT_KEY,
  readAnalyticsConsent,
  type AnalyticsConsent,
} from '@/lib/analytics/posthog'
import { consentAnonymousId, consentSessionId } from '@/lib/analytics/consent'
import {
  buildSurveyDismissPayload,
  buildSurveyResponsePayload,
  canShowSurveys,
  isSurveyBlockedSurface,
  isValidSurveyScore,
  pickPromptSurvey,
  surveyDisplayStorageKey,
  surveyScoreScale,
  surveySurfaceForPathname,
  surveyTriggersForSurface,
  SURVEY_TRIGGER_EVENTS,
  withinSurveyDisplayCap,
} from '@/lib/analytics/surveys'

function reserveSurveyDisplay(survey: EligibleSurvey): boolean {
  if (typeof window === 'undefined') return true
  try {
    const key = surveyDisplayStorageKey(survey.id)
    const stored = Number(window.sessionStorage.getItem(key) ?? '0')
    const count = Number.isFinite(stored) && stored > 0 ? Math.floor(stored) : 0
    if (!withinSurveyDisplayCap(count, survey.display_cap)) return false
    window.sessionStorage.setItem(key, String(count + 1))
    return true
  } catch {
    // Storage may be unavailable in private browsing; the server still
    // enforces eligibility and rate limits.
    return true
  }
}

export default function SurveyPrompt() {
  const pathname = usePathname()
  const { data: session } = useSession()
  const [consent, setConsent] = useState<AnalyticsConsent>(null)
  const [survey, setSurvey] = useState<EligibleSurvey | null>(null)
  const [selectedScore, setSelectedScore] = useState<number | null>(null)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [eventTrigger, setEventTrigger] = useState<{ event: string; nonce: number } | null>(null)
  const generation = useRef(0)
  const panelRef = useRef<HTMLDivElement>(null)
  const titleId = useId()
  const descriptionId = useId()
  const userId = session?.user?.id ?? null
  const blocked = isSurveyBlockedSurface(pathname)
  const surface = surveySurfaceForPathname(pathname)
  const allowed = canShowSurveys(consent, pathname, Boolean(userId))

  useEffect(() => {
    setConsent(readAnalyticsConsent())
    const onConsent = (event: Event) => {
      const next = (event as CustomEvent<AnalyticsConsent>).detail ?? null
      setConsent(next)
      if (next !== 'granted') {
        // Hide immediately and ignore any in-flight eligibility response.
        generation.current += 1
        setSurvey(null)
        setSelectedScore(null)
        setSubmitting(false)
        setError(null)
      }
    }
    const onStorage = (event: StorageEvent) => {
      if (event.key !== ANALYTICS_CONSENT_KEY && event.key !== null) return
      const next = readAnalyticsConsent()
      setConsent(next)
      if (next !== 'granted') {
        generation.current += 1
        setSurvey(null)
        setSelectedScore(null)
        setSubmitting(false)
        setError(null)
      }
    }
    window.addEventListener(ANALYTICS_CONSENT_EVENT, onConsent)
    window.addEventListener('storage', onStorage)
    return () => {
      window.removeEventListener(ANALYTICS_CONSENT_EVENT, onConsent)
      window.removeEventListener('storage', onStorage)
    }
  }, [])

  useEffect(() => {
    setEventTrigger(null)
  }, [pathname, userId])

  useEffect(() => {
    const onSurveyTrigger = (event: Event) => {
      const detail = (event as CustomEvent<{ trigger_event?: unknown } | string>).detail
      const trigger =
        typeof detail === 'string'
          ? detail
          : detail && typeof detail === 'object'
            ? detail.trigger_event
            : null
      if (
        typeof trigger !== 'string' ||
        !(SURVEY_TRIGGER_EVENTS as readonly string[]).includes(trigger)
      ) {
        return
      }
      setEventTrigger({ event: trigger, nonce: Date.now() })
    }
    window.addEventListener('latexy:survey-trigger', onSurveyTrigger)
    return () => window.removeEventListener('latexy:survey-trigger', onSurveyTrigger)
  }, [])

  useEffect(() => {
    if (blocked || !allowed || consent !== 'granted' || !userId || !surface) {
      generation.current += 1
      setSurvey(null)
      return
    }
    const requestId = ++generation.current
    let cancelled = false
    setSurvey(null)
    setSelectedScore(null)
    setError(null)
    const triggers = Array.from(
      new Set([
        ...(eventTrigger ? [eventTrigger.event] : []),
        ...surveyTriggersForSurface(surface),
      ]),
    )
    const load = async () => {
      try {
        // Belt-and-suspenders: never request survey metadata without a stored
        // grant, even if state briefly lags a withdrawal event.
        if (readAnalyticsConsent() !== 'granted') return
        const results = await Promise.allSettled(
          triggers.map((trigger) =>
            apiClient.getEligibleSurveys({ surface, trigger_event: trigger }),
          ),
        )
        if (cancelled || requestId !== generation.current) return
        if (readAnalyticsConsent() !== 'granted') return
        const byId = new Map<string, EligibleSurvey>()
        for (const result of results) {
          if (result.status !== 'fulfilled') continue
          for (const item of result.value.surveys) {
            if (!byId.has(item.id)) byId.set(item.id, item)
          }
        }
        const candidate = pickPromptSurvey([...byId.values()])
        if (!candidate) return
        if (!reserveSurveyDisplay(candidate)) return
        setSelectedScore(null)
        setError(null)
        setSurvey(candidate)
      } catch {
        // Eligibility is best-effort and must never break or block the page.
      }
    }
    void load()
    return () => {
      cancelled = true
    }
  }, [allowed, blocked, consent, eventTrigger, pathname, surface, userId])

  useEffect(() => {
    if (!survey) return
    const frame = window.requestAnimationFrame(() => {
      panelRef.current?.focus()
    })
    return () => window.cancelAnimationFrame(frame)
  }, [survey])

  const handleDismiss = useCallback(async () => {
    if (!survey) return
    const current = survey
    setSurvey(null)
    setSelectedScore(null)
    setError(null)
    if (readAnalyticsConsent() !== 'granted') return
    try {
      await apiClient.dismissSurvey(
        current.id,
        buildSurveyDismissPayload(null),
      )
    } catch {
      // Dismissal is best-effort; the prompt is already hidden locally.
    }
  }, [survey])

  const handleSubmit = useCallback(async () => {
    if (!survey || selectedScore === null || submitting) return
    if (readAnalyticsConsent() !== 'granted' || isSurveyBlockedSurface(pathname)) {
      setSurvey(null)
      return
    }
    if (!isValidSurveyScore(survey.kind, selectedScore)) return
    const actualSurface =
      survey.surface === 'app' ? (surface ?? 'app') : survey.surface
    const payload = buildSurveyResponsePayload({
      surveyKey: survey.key,
      score: selectedScore,
      kind: survey.kind,
      triggerEvent: survey.trigger_event,
      surface: actualSurface,
      anonymousId: consentAnonymousId(),
      sessionId: consentSessionId(),
    })
    if (!payload) return
    setSubmitting(true)
    setError(null)
    try {
      await apiClient.submitSurveyResponse(survey.id, payload)
      setSurvey(null)
      setSelectedScore(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not submit score')
    } finally {
      setSubmitting(false)
    }
  }, [survey, selectedScore, submitting, pathname, surface])

  if (!survey || !allowed || blocked) return null

  const scores = surveyScoreScale(survey.kind)
  const scaleHint =
    survey.kind === 'nps'
      ? '0 = not at all likely · 10 = extremely likely'
      : '1 = very dissatisfied · 5 = very satisfied'

  return (
    <div
      ref={panelRef}
      role="region"
      aria-labelledby={titleId}
      aria-describedby={descriptionId}
      aria-live="polite"
      tabIndex={-1}
      data-ph-no-capture
      onKeyDown={(event) => {
        if (event.key === 'Escape') {
          event.preventDefault()
          void handleDismiss()
        }
      }}
      className="fixed bottom-4 left-4 z-30 w-[min(22rem,calc(100vw-2rem))] rounded-[var(--radius-lg)] border border-line bg-surface p-4 text-fg shadow-[var(--shadow-2)] focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
    >
      <div className="flex items-start justify-between gap-3">
        <div>
          <p className="text-[10px] font-semibold uppercase tracking-[0.18em] text-fg-3">
            {survey.kind === 'nps' ? 'Quick question · NPS' : 'Quick question · CSAT'}
          </p>
          <h2 id={titleId} className="mt-1 text-sm font-semibold text-fg">
            {survey.name}
          </h2>
        </div>
        <button
          type="button"
          onClick={() => void handleDismiss()}
          aria-label={`Dismiss survey: ${survey.name}`}
          className="rounded border border-line px-2 py-1 text-[11px] font-medium text-fg-2 hover:bg-surface-2 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
        >
          Not now
        </button>
      </div>
      <p id={descriptionId} className="mt-2 text-xs leading-relaxed text-fg-2">
        {survey.prompt}
      </p>
      <p className="mt-2 text-[10px] text-fg-3">{scaleHint}</p>
      <div
        className="mt-2 flex flex-wrap gap-1"
        role="group"
        aria-label={`Score from ${survey.score_min} to ${survey.score_max}`}
      >
        {scores.map((score) => {
          const selected = selectedScore === score
          return (
            <button
              key={score}
              type="button"
              aria-label={`${score} out of ${survey.score_max}`}
              aria-pressed={selected}
              disabled={submitting}
              onClick={() => setSelectedScore(score)}
              className={`h-8 min-w-8 rounded border px-2 text-xs font-semibold focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:opacity-50 ${
                selected
                  ? 'border-accent bg-accent-soft text-accent-strong'
                  : 'border-line bg-surface-2 text-fg-2 hover:bg-surface'
              }`}
            >
              {score}
            </button>
          )
        })}
      </div>
      {error && (
        <p role="alert" className="mt-2 text-[11px] text-err">
          {error}
        </p>
      )}
      <div className="mt-3 flex items-center justify-between gap-2">
        <p className="text-[10px] leading-relaxed text-fg-3">
          Score only. No free-text comments or document content are collected.
        </p>
        <button
          type="button"
          onClick={() => void handleSubmit()}
          disabled={selectedScore === null || submitting}
          className="shrink-0 rounded-[var(--radius-md)] bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:opacity-90 focus:outline-none focus-visible:ring-2 focus-visible:ring-accent disabled:cursor-not-allowed disabled:opacity-40"
        >
          {submitting ? 'Submitting…' : 'Submit'}
        </button>
      </div>
    </div>
  )
}
