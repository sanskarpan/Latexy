'use client'

import { useEffect, useState, type FormEvent } from 'react'
import { usePathname } from 'next/navigation'
import { toast } from 'sonner'
import { apiClient } from '@/lib/api-client'
import { useSession } from '@/lib/auth-client'
import {
  ANALYTICS_CONSENT_EVENT,
  ANALYTICS_CONSENT_KEY,
  currentAnalyticsSessionId,
  readAnalyticsConsent,
} from '@/lib/analytics/posthog'
import { consentAnonymousId, consentSessionId } from '@/lib/analytics/consent'
import {
  FEEDBACK_CATEGORIES,
  FEEDBACK_CATEGORY_LABELS,
  FEEDBACK_MESSAGE_MAX,
  FEEDBACK_MESSAGE_MIN,
  isFeedbackBlockedPath,
  isFeedbackMessageValid,
  sanitizeFeedbackRoute,
  type FeedbackCategory,
} from '@/lib/feedback'

/**
 * Authenticated customer product-feedback dialog.
 *
 * The widget is intentionally absent on document/workspace/share/portfolio
 * surfaces (pathname guard blocks /workspace, /workspaces, /try, /r/, /u/,
 * /share and /portfolio). Replay-session attachment is opt-in, off by default,
 * and disabled unless analytics consent is currently granted. The message
 * textarea is bounded at 4000 characters.
 */
export default function FeedbackWidget() {
  const pathname = usePathname()
  const { data: session, isPending } = useSession()
  const [open, setOpen] = useState(false)
  const [category, setCategory] = useState<FeedbackCategory>('bug')
  const [message, setMessage] = useState('')
  const [attachReplay, setAttachReplay] = useState(false)
  const [consentGranted, setConsentGranted] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    const sync = () => {
      const granted = readAnalyticsConsent() === 'granted'
      setConsentGranted(granted)
      if (!granted) setAttachReplay(false)
    }
    sync()
    const onConsent = (event: Event) => {
      const next = (event as CustomEvent<'granted' | 'denied' | null>).detail
      const granted = next === 'granted'
      setConsentGranted(granted)
      if (!granted) setAttachReplay(false)
    }
    const onStorage = (event: StorageEvent) => {
      if (event.key !== ANALYTICS_CONSENT_KEY && event.key !== null) return
      sync()
    }
    window.addEventListener(ANALYTICS_CONSENT_EVENT, onConsent)
    window.addEventListener('storage', onStorage)
    return () => {
      window.removeEventListener(ANALYTICS_CONSENT_EVENT, onConsent)
      window.removeEventListener('storage', onStorage)
    }
  }, [])

  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [open])

  const blocked = isFeedbackBlockedPath(pathname)
  const authenticated = !isPending && Boolean(session?.user?.id)
  if (!authenticated || blocked) return null

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (submitting) return
    setError(null)
    if (!isFeedbackMessageValid(message)) {
      setError(`Message must be between ${FEEDBACK_MESSAGE_MIN} and ${FEEDBACK_MESSAGE_MAX} characters.`)
      return
    }
    const attach = attachReplay && consentGranted
    const consentSession = attach ? consentSessionId() : null
    const replaySession = attach ? currentAnalyticsSessionId() : null
    setSubmitting(true)
    try {
      await apiClient.createFeedback({
        category,
        message: message.trim(),
        route: sanitizeFeedbackRoute(pathname),
        analytics_session_id: replaySession,
        consent_anonymous_id: attach ? consentAnonymousId() : null,
        consent_session_id: consentSession,
      })
      setMessage('')
      setAttachReplay(false)
      setCategory('bug')
      setOpen(false)
      toast.success('Thanks — your feedback was sent.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not send feedback. Please try again.')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="fixed bottom-4 right-4 z-40 flex flex-col items-end gap-2">
      {open && (
        <section
          role="dialog"
          aria-modal="true"
          aria-labelledby="feedback-widget-title"
          data-ph-no-capture
          className="ph-no-capture w-[min(22rem,calc(100vw-2rem))] rounded-[var(--radius-lg)] border border-line bg-surface p-4 shadow-[var(--shadow-2)]"
        >
          <div className="flex items-start justify-between gap-2">
            <div>
              <h2 id="feedback-widget-title" className="text-sm font-semibold text-fg">
                Send product feedback
              </h2>
              <p className="mt-0.5 text-[11px] leading-relaxed text-fg-3">
                Share a bug, feature request or workflow issue. Do not paste documents, secrets or personal data.
              </p>
            </div>
            <button
              type="button"
              onClick={() => setOpen(false)}
              className="rounded border border-line px-2 py-0.5 text-xs text-fg-2 hover:bg-surface-2"
              aria-label="Close feedback dialog"
            >
              Close
            </button>
          </div>
          <form onSubmit={submit} className="mt-3 space-y-3">
            <label className="block text-[11px] font-medium text-fg-2">
              Category
              <select
                value={category}
                onChange={(event) => setCategory(event.target.value as FeedbackCategory)}
                disabled={submitting}
                className="mt-1 w-full rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
              >
                {FEEDBACK_CATEGORIES.map((value) => (
                  <option key={value} value={value}>
                    {FEEDBACK_CATEGORY_LABELS[value]}
                  </option>
                ))}
              </select>
            </label>
            <label className="block text-[11px] font-medium text-fg-2">
              Message
              <textarea
                value={message}
                onChange={(event) => setMessage(event.target.value)}
                maxLength={FEEDBACK_MESSAGE_MAX}
                minLength={FEEDBACK_MESSAGE_MIN}
                required
                rows={5}
                disabled={submitting}
                placeholder="Describe what happened or what would help."
                className="mt-1 w-full resize-y rounded border border-line bg-bg px-2 py-1.5 text-xs text-fg"
              />
            </label>
            <div className="flex justify-between text-[10px] text-fg-3">
              <span>No HTML, LaTeX or document content.</span>
              <span>
                {message.length}/{FEEDBACK_MESSAGE_MAX}
              </span>
            </div>
            <label className="flex items-start gap-2 rounded border border-line bg-surface-2/30 p-2 text-[11px] text-fg-2">
              <input
                type="checkbox"
                checked={attachReplay}
                disabled={!consentGranted || submitting}
                onChange={(event) => setAttachReplay(event.target.checked)}
                className="mt-0.5"
              />
              <span>
                Attach my consented analytics replay session (optional)
                <span className="mt-0.5 block text-[10px] text-fg-3">
                  {consentGranted
                    ? 'Off by default. Only the opaque session id is attached after server consent verification.'
                    : 'Disabled: analytics consent is not granted. You can enable it from Privacy choices first.'}
                </span>
              </span>
            </label>
            {error && (
              <p role="alert" className="rounded border border-danger/30 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
                {error}
              </p>
            )}
            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded bg-accent px-3 py-1.5 text-xs font-semibold text-accent-fg hover:brightness-110 disabled:opacity-50"
            >
              {submitting ? 'Sending…' : 'Send feedback'}
            </button>
          </form>
        </section>
      )}
      <button
        type="button"
        onClick={() => setOpen((value) => !value)}
        aria-haspopup="dialog"
        aria-expanded={open}
        className="rounded-full border border-line bg-surface px-3 py-2 text-xs font-semibold text-fg-2 shadow-[var(--shadow-2)] hover:bg-surface-2"
      >
        Feedback
      </button>
    </div>
  )
}
