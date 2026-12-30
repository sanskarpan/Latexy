'use client'

import { useEffect, useMemo, useState } from 'react'
import { usePathname } from 'next/navigation'
import { useSession } from '@/lib/auth-client'
import { readAnalyticsConsent } from '@/lib/analytics/posthog'
import {
    PRODUCT_FEEDBACK_SURVEY,
    recordSurveyExperimentEvent,
    resolveSurveySurface,
} from '@/lib/analytics/surveys-experiments'

type PromptState = 'hidden' | 'open' | 'submitted' | 'dismissed'

/**
 * Consent-gated in-app survey surface. It renders only on allowlisted product
 * routes (never on document/share/portfolio/guest-editor surfaces) and records
 * the first-party exposure, dismissal and completion events through the shared
 * authenticated API client.
 */
export default function SurveyPrompt() {
    const pathname = usePathname()
    const { data: session } = useSession()
    const [state, setState] = useState<PromptState>('hidden')
    const [score, setScore] = useState<string>('')

    const surface = useMemo(() => resolveSurveySurface(pathname), [pathname])

    useEffect(() => {
        if (!session?.user?.id) return
        if (readAnalyticsConsent() !== 'granted') return
        if (!surface) return
        // Show on authenticated product surfaces, not on auth/marketing pages.
        if (
            !pathname ||
            !['dashboard', 'tracker', 'templates', 'settings', 'billing', 'pricing', 'byok'].includes(
                surface
            )
        ) {
            return
        }
        setState(current => (current === 'hidden' ? 'open' : current))
        recordSurveyExperimentEvent({
            itemType: 'survey',
            itemId: PRODUCT_FEEDBACK_SURVEY.itemId,
            event: 'exposure',
            surface,
        })
    }, [pathname, session?.user?.id, surface])

    if (state === 'hidden' || !surface) return null
    if (state === 'submitted' || state === 'dismissed') return null

    const parsedScore = score === '' ? null : Number(score)
    const validScore =
        parsedScore != null && Number.isInteger(parsedScore) && parsedScore >= 0 && parsedScore <= 10

    const handleSubmit = () => {
        if (!validScore) return
        recordSurveyExperimentEvent({
            itemType: 'survey',
            itemId: PRODUCT_FEEDBACK_SURVEY.itemId,
            event: 'completion',
            surface,
            score: parsedScore,
        })
        setState('submitted')
    }

    const handleDismiss = () => {
        recordSurveyExperimentEvent({
            itemType: 'survey',
            itemId: PRODUCT_FEEDBACK_SURVEY.itemId,
            event: 'dismissal',
            surface,
        })
        setState('dismissed')
    }

    return (
        <section
            aria-label="Product feedback survey"
            className="mx-auto mb-4 w-full max-w-5xl rounded-[var(--radius-lg)] border border-line bg-surface p-4 text-sm text-fg shadow-sm"
        >
            <div className="flex flex-wrap items-start justify-between gap-3">
                <div>
                    <p className="text-xs font-semibold uppercase tracking-wider text-fg-3">
                        {PRODUCT_FEEDBACK_SURVEY.name}
                    </p>
                    <p className="mt-1 font-medium text-fg">
                        {PRODUCT_FEEDBACK_SURVEY.headline}
                    </p>
                    <p className="mt-0.5 text-xs text-fg-3">
                        {PRODUCT_FEEDBACK_SURVEY.ratingQuestion}
                    </p>
                </div>
                <div className="flex flex-wrap items-end gap-2">
                    <label className="text-[11px] text-fg-2">
                        Score
                        <select
                            aria-label="Survey score"
                            value={score}
                            onChange={event => setScore(event.target.value)}
                            className="ml-2 rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
                        >
                            <option value="">Select</option>
                            {Array.from({ length: 11 }, (_, value) => (
                                <option key={value} value={String(value)}>
                                    {value}
                                </option>
                            ))}
                        </select>
                    </label>
                    <button
                        type="button"
                        onClick={handleSubmit}
                        disabled={!validScore}
                        className="rounded bg-accent px-3 py-1.5 text-xs font-medium text-bg disabled:opacity-50"
                    >
                        Submit feedback
                    </button>
                    <button
                        type="button"
                        onClick={handleDismiss}
                        className="rounded border border-line px-3 py-1.5 text-xs text-fg-2 hover:bg-surface-2"
                    >
                        Dismiss survey
                    </button>
                </div>
            </div>
        </section>
    )
}
