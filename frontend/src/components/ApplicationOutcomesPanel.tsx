'use client'

import { useCallback, useEffect, useState } from 'react'
import { X, Trash2, Copy, RefreshCw, Share2, Flag, Building2, UserRound } from 'lucide-react'
import { toast } from 'sonner'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import {
  apiClient,
  type ApplicationCandidateSignal,
  type ApplicationOutcomesResponse,
  type CandidateOutcomeEventType,
  type JobApplication,
  type OutcomeRejectionReason,
  type TrackerOutcomeCapabilities,
} from '@/lib/api-client'
import {
  CANDIDATE_OUTCOME_EVENT_TYPES,
  REJECTION_REASON_OPTIONS,
  candidateOutcomeLabel,
  employerOutcomeLabel,
  rejectionReasonLabel,
} from '@/lib/tracker-outcomes'

interface ApplicationOutcomesPanelProps {
  app: JobApplication
  capabilities: TrackerOutcomeCapabilities
  onClose: () => void
  onApplicationUpdated?: (app: JobApplication) => void
}

function formatTimestamp(value: string | null | undefined): string {
  if (!value) return 'Not recorded'
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return 'Not recorded'
  return parsed.toLocaleString()
}

export default function ApplicationOutcomesPanel({
  app,
  capabilities,
  onClose,
  onApplicationUpdated,
}: ApplicationOutcomesPanelProps) {
  const { can } = useEntitlements()
  const [data, setData] = useState<ApplicationOutcomesResponse | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [eventType, setEventType] = useState<CandidateOutcomeEventType>('interview')
  const [reasonCode, setReasonCode] = useState<OutcomeRejectionReason | ''>('')
  const [note, setNote] = useState('')
  const [updateTrackerStatus, setUpdateTrackerStatus] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [signalBusy, setSignalBusy] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const response = await apiClient.getApplicationOutcomes(app.id)
      setData(response)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to load outcomes')
    } finally {
      setLoading(false)
    }
  }, [app.id])

  useEffect(() => {
    void load()
  }, [load])

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  const canWrite = can('e05')
  const candidateEnabled = capabilities.candidate_outcomes
  const signalEnabled = capabilities.candidate_signal
  const summary = data?.summary
  const events = data?.events ?? []
  const employerEvents = events.filter((item) => item.source === 'employer')
  const candidateEvents = events.filter((item) => item.source === 'candidate')
  const signal: ApplicationCandidateSignal = data?.candidate_signal ?? {
    priority: false,
    visible_to_employer: false,
    share_url: null,
    share_token_created_at: null,
  }
  const statusSyncingEvent =
    eventType === 'offer' || eventType === 'rejected' || eventType === 'withdrawn'

  async function submitOutcome(event: React.FormEvent) {
    event.preventDefault()
    if (!can('e05') || !candidateEnabled || submitting) return
    setSubmitting(true)
    try {
      const response = await apiClient.recordCandidateOutcome(app.id, {
        event: eventType,
        reason_code: eventType === 'rejected' && reasonCode ? reasonCode : null,
        note: note.trim() ? note.trim() : null,
        update_tracker_status: statusSyncingEvent ? updateTrackerStatus : true,
      })
      toast.success('Outcome saved as self-reported')
      setNote('')
      setReasonCode('')
      await load()
      onApplicationUpdated?.(response.application)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to save outcome')
    } finally {
      setSubmitting(false)
    }
  }

  async function deleteOutcome(eventId: string) {
    if (!can('e05') || deletingId) return
    setDeletingId(eventId)
    try {
      await apiClient.deleteCandidateOutcome(app.id, eventId)
      toast.success('Self-reported outcome removed')
      await load()
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to remove outcome')
    } finally {
      setDeletingId(null)
    }
  }

  async function updateSignal(nextPriority: boolean, nextVisible: boolean) {
    if (!can('e05') || !signalEnabled || signalBusy) return
    setSignalBusy(true)
    try {
      const updated = await apiClient.updateCandidateSignal(app.id, {
        priority: nextPriority,
        visible_to_employer: nextVisible,
      })
      setData((current) =>
        current
          ? {
              ...current,
              candidate_signal: updated,
              summary: {
                ...current.summary,
                priority: updated.priority,
                visible_to_employer: updated.visible_to_employer,
              },
            }
          : current,
      )
      if (nextVisible) toast.success('Priority signal shared via new public link')
      else if (!nextPriority) toast.success('Priority signal updated')
      else toast.success('Priority signal link revoked')
    } catch (err) {
      toast.error(err instanceof Error ? err.message : 'Failed to update signal')
    } finally {
      setSignalBusy(false)
    }
  }

  async function copyShareLink() {
    if (!signal.share_url) return
    try {
      await navigator.clipboard.writeText(signal.share_url)
      toast.success('Public signal link copied')
    } catch {
      toast.error('Could not copy link')
    }
  }

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--overlay)] p-4"
      onClick={onClose}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="application-outcomes-heading"
        className="max-h-[90vh] w-full max-w-2xl overflow-y-auto rounded-[var(--radius-lg)] border border-line bg-bg shadow-[var(--shadow-2)]"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="sticky top-0 z-10 flex items-start justify-between gap-3 border-b border-line bg-bg px-5 py-4">
          <div className="min-w-0">
            <h2 id="application-outcomes-heading" className="text-sm font-semibold text-fg">
              Outcomes &amp; signals
            </h2>
            <p className="mt-0.5 truncate text-xs text-fg-3">
              {app.company_name} · {app.role_title}
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close outcomes panel"
            className="rounded-[var(--radius-md)] p-1.5 text-fg-3 hover:text-fg"
          >
            <X size={16} />
          </button>
        </div>

        <div className="space-y-5 p-5">
          <p className="rounded-[var(--radius-md)] border border-line bg-surface-2 p-3 text-xs leading-relaxed text-fg-2">
            Employer-reported events and your self-reported outcomes are kept separate. Latexy never
            labels an application as &ldquo;ghosted&rdquo; and does not turn your own reports into
            employer activity.
          </p>

          {loading ? (
            <div role="status" className="flex items-center gap-2 rounded-[var(--radius-md)] border border-line bg-surface p-4 text-xs text-fg-2">
              <RefreshCw size={14} className="animate-spin" /> Loading outcomes…
            </div>
          ) : error ? (
            <div role="alert" className="rounded-[var(--radius-md)] border border-err/30 bg-err/5 p-4 text-xs text-err">
              <p>{error}</p>
              <button
                type="button"
                onClick={() => { void load() }}
                className="mt-2 rounded-[var(--radius-md)] border border-err/30 px-3 py-1.5 font-semibold hover:bg-err/10"
              >
                Retry
              </button>
            </div>
          ) : (
            <>
              <section aria-labelledby="employer-reported-heading" className="space-y-3">
                <div className="flex items-center gap-2">
                  <Building2 size={15} className="text-ok" />
                  <h3 id="employer-reported-heading" className="text-sm font-semibold text-fg">
                    Employer-reported
                  </h3>
                </div>
                <p className="text-[11px] leading-relaxed text-fg-3">
                  Only events delivered by a connected employer/ATS integration appear here. Response
                  time is measured only from these employer-reported events; it is not a ghosting
                  prediction.
                </p>
                {!capabilities.employer_outcomes && (
                  <p className="rounded-[var(--radius-md)] border border-line bg-surface-2 p-2.5 text-[11px] text-fg-3">
                    New employer outcome ingestion is disabled by an administrator. Existing
                    employer-reported events remain visible.
                  </p>
                )}
                <div className="grid gap-2 sm:grid-cols-2">
                  <div className="rounded-[var(--radius-md)] border border-line bg-surface p-3">
                    <p className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">Viewed</p>
                    <p className="mt-1 text-xs text-fg">{formatTimestamp(summary?.employer_viewed_at)}</p>
                  </div>
                  <div className="rounded-[var(--radius-md)] border border-line bg-surface p-3">
                    <p className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">Resume downloaded</p>
                    <p className="mt-1 text-xs text-fg">{formatTimestamp(summary?.employer_downloaded_at)}</p>
                  </div>
                  <div className="rounded-[var(--radius-md)] border border-line bg-surface p-3">
                    <p className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">First employer response</p>
                    <p className="mt-1 text-xs text-fg">{formatTimestamp(summary?.first_employer_response_at)}</p>
                    {summary?.first_employer_response_at && summary.days_to_first_employer_response != null && (
                      <p className="mt-0.5 text-[11px] text-ok">
                        {summary.days_to_first_employer_response} day{summary.days_to_first_employer_response === 1 ? '' : 's'} after applying
                      </p>
                    )}
                  </div>
                  <div className="rounded-[var(--radius-md)] border border-line bg-surface p-3">
                    <p className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">Latest employer event</p>
                    {summary?.latest_employer_event ? (
                      <p className="mt-1 text-xs text-fg">
                        {employerOutcomeLabel(summary.latest_employer_event.event)} · {formatTimestamp(summary.latest_employer_event.occurred_at)}
                      </p>
                    ) : (
                      <p className="mt-1 text-xs text-fg-3">Not recorded</p>
                    )}
                  </div>
                </div>
                {employerEvents.length === 0 ? (
                  <p className="rounded-[var(--radius-md)] border border-dashed border-line p-3 text-xs text-fg-3">
                    No employer-reported events recorded.
                  </p>
                ) : (
                  <ul className="space-y-1.5">
                    {employerEvents.map((item) => (
                      <li key={item.id} className="flex flex-wrap items-center gap-2 rounded-[var(--radius-md)] border border-line bg-surface px-3 py-2 text-xs">
                        <span className="font-semibold text-fg">{employerOutcomeLabel(item.event)}</span>
                        {item.reason_code && <span className="text-fg-2">Reason: {rejectionReasonLabel(item.reason_code)}</span>}
                        <span className="ml-auto text-[11px] text-fg-3">{formatTimestamp(item.occurred_at)}</span>
                      </li>
                    ))}
                  </ul>
                )}
              </section>

              <section aria-labelledby="you-reported-heading" className="space-y-3 border-t border-line pt-4">
                <div className="flex items-center gap-2">
                  <UserRound size={15} className="text-accent-strong" />
                  <h3 id="you-reported-heading" className="text-sm font-semibold text-fg">
                    You-reported (self-reported)
                  </h3>
                </div>
                <p className="text-[11px] leading-relaxed text-fg-3">
                  These are your own reports. They are not employer confirmation, do not appear in the
                  employer-reported section, and do not create a ghosting score.
                </p>
                {candidateEvents.length === 0 ? (
                  <p className="rounded-[var(--radius-md)] border border-dashed border-line p-3 text-xs text-fg-3">
                    You have not reported an outcome yet.
                  </p>
                ) : (
                  <ul className="space-y-1.5">
                    {candidateEvents.map((item) => (
                      <li key={item.id} className="rounded-[var(--radius-md)] border border-line bg-surface p-3 text-xs">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="font-semibold text-fg">{candidateOutcomeLabel(item.event)}</span>
                          {item.reason_code && <span className="text-fg-2">Reason: {rejectionReasonLabel(item.reason_code)}</span>}
                          <span className="ml-auto text-[11px] text-fg-3">{formatTimestamp(item.occurred_at)}</span>
                        </div>
                        {item.note && <p className="mt-1.5 whitespace-pre-wrap text-fg-2">{item.note}</p>}
                        <button
                          type="button"
                          onClick={() => { void deleteOutcome(item.id) }}
                          disabled={!can('e05') || deletingId === item.id}
                          aria-description={!can('e05') ? 'Unavailable for your current plan or feature settings' : undefined}
                          className="mt-2 inline-flex items-center gap-1 rounded border border-line px-2 py-1 text-[11px] text-err hover:bg-err/10 disabled:opacity-50"
                        >
                          <Trash2 size={11} /> {deletingId === item.id ? 'Removing…' : 'Remove'}
                          {!can('e05') && <span className="text-fg-3">(Unavailable)</span>}
                        </button>
                      </li>
                    ))}
                  </ul>
                )}

                {candidateEnabled ? (
                  <form onSubmit={(event) => { void submitOutcome(event) }} className="space-y-3 rounded-[var(--radius-md)] border border-line bg-surface p-3">
                    <div className="grid gap-3 sm:grid-cols-2">
                      <label className="text-[11px] font-semibold text-fg-2">
                        Outcome
                        <select
                          aria-label="Self-reported outcome"
                          value={eventType}
                          onChange={(event) => {
                            const next = event.target.value as CandidateOutcomeEventType
                            setEventType(next)
                            if (next !== 'rejected') setReasonCode('')
                          }}
                          className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-2 text-xs text-fg"
                        >
                          {CANDIDATE_OUTCOME_EVENT_TYPES.map((value) => (
                            <option key={value} value={value}>{candidateOutcomeLabel(value)}</option>
                          ))}
                        </select>
                      </label>
                      {eventType === 'rejected' && (
                        <label className="text-[11px] font-semibold text-fg-2">
                          Rejection reason (optional)
                          <select
                            aria-label="Rejection reason"
                            value={reasonCode}
                            onChange={(event) => setReasonCode(event.target.value as OutcomeRejectionReason | '')}
                            className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-2 text-xs text-fg"
                          >
                            <option value="">Not stated</option>
                            {REJECTION_REASON_OPTIONS.map((option) => (
                              <option key={option.value} value={option.value}>{option.label}</option>
                            ))}
                          </select>
                        </label>
                      )}
                    </div>
                    <label className="block text-[11px] font-semibold text-fg-2">
                      Note for yourself (optional, up to 500 characters)
                      <textarea
                        aria-label="Outcome note"
                        value={note}
                        onChange={(event) => setNote(event.target.value)}
                        maxLength={500}
                        rows={2}
                        placeholder="What did you hear, and from whom?"
                        className="mt-1 w-full rounded border border-line bg-bg px-2.5 py-2 text-xs text-fg"
                      />
                    </label>
                    <p className="text-[10px] text-fg-3">{note.length}/500 · Notes are private to you.</p>
                    {statusSyncingEvent && (
                      <label className="flex items-start gap-2 text-[11px] text-fg-2">
                        <input
                          type="checkbox"
                          checked={updateTrackerStatus}
                          onChange={(event) => setUpdateTrackerStatus(event.target.checked)}
                          className="mt-0.5"
                        />
                        Also update tracker status to match this self-reported outcome
                      </label>
                    )}
                    <button
                      type="submit"
                      disabled={!can('e05') || submitting}
                      aria-description={!can('e05') ? 'Unavailable for your current plan or feature settings' : undefined}
                      className="inline-flex items-center gap-1.5 rounded-[var(--radius-md)] bg-accent px-3 py-2 text-xs font-semibold text-accent-fg hover:brightness-110 disabled:opacity-50"
                    >
                      {submitting ? 'Saving…' : 'Save self-reported outcome'}
                      {!can('e05') && <span className="text-[10px]">(Unavailable)</span>}
                    </button>
                  </form>
                ) : (
                  <p className="rounded-[var(--radius-md)] border border-line bg-surface-2 p-2.5 text-[11px] text-fg-3">
                    Candidate outcome reporting is disabled by an administrator.
                  </p>
                )}
              </section>

              {signalEnabled && (
                <section aria-labelledby="candidate-signal-heading" className="space-y-3 border-t border-line pt-4">
                  <div className="flex items-center gap-2">
                    <Flag size={15} className="text-accent-strong" />
                    <h3 id="candidate-signal-heading" className="text-sm font-semibold text-fg">
                      Priority signal (self-reported)
                    </h3>
                  </div>
                  <p className="text-[11px] leading-relaxed text-fg-3">
                    This is an explicit self-reported priority marker. It is not an employer signal,
                    endorsement, or ghosting assessment. Sharing is opt-in; leaving it off keeps this
                    application out of public signal links.
                  </p>
                  <div className="space-y-3 rounded-[var(--radius-md)] border border-line bg-surface p-3">
                    <label className="flex items-start gap-2 text-xs text-fg-2">
                      <input
                        type="checkbox"
                        checked={signal.priority}
                        disabled={!can('e05') || signalBusy}
                        onChange={(event) => {
                          const nextPriority = event.target.checked
                          void updateSignal(nextPriority, nextPriority ? signal.visible_to_employer : false)
                        }}
                        className="mt-0.5"
                      />
                      <span>
                        <span className="font-semibold text-fg">Mark as a priority candidate (self-reported)</span>
                        <span className="mt-0.5 block text-[11px] text-fg-3">Self-reported only. Sharing below is disabled until this is on.</span>
                      </span>
                    </label>
                    <label className="flex items-start gap-2 text-xs text-fg-2">
                      <input
                        type="checkbox"
                        checked={signal.visible_to_employer}
                        disabled={!can('e05') || signalBusy || !signal.priority}
                        onChange={(event) => {
                          const nextVisible = event.target.checked
                          void updateSignal(nextVisible ? true : signal.priority, nextVisible)
                        }}
                        className="mt-0.5"
                      />
                      <span>
                        <span className="font-semibold text-fg">Share priority signal via public link</span>
                        <span className="mt-0.5 block text-[11px] text-fg-3">
                          Anyone with the link sees only the self-reported priority label and its disclosure. No company, role, outcomes, notes, email, or event analytics are included.
                        </span>
                      </span>
                    </label>
                    {!can('e05') && (
                      <p className="text-[11px] text-fg-3">
                        Priority and sharing changes are unavailable for your current plan or feature settings.
                      </p>
                    )}
                    {signal.share_url ? (
                      <div className="space-y-2 rounded-[var(--radius-md)] border border-line bg-bg p-2.5">
                        <p className="text-[10px] font-semibold uppercase tracking-wide text-fg-3">Public signal link (shared only)</p>
                        <div className="flex flex-wrap gap-2">
                          <input
                            readOnly
                            aria-label="Public priority signal link"
                            value={signal.share_url}
                            onFocus={(event) => event.currentTarget.select()}
                            className="min-w-0 flex-1 rounded border border-line bg-surface-2 px-2 py-1.5 text-[11px] text-fg-2"
                          />
                          <button
                            type="button"
                            onClick={() => { void copyShareLink() }}
                            className="inline-flex items-center gap-1 rounded border border-line px-2.5 py-1.5 text-[11px] font-semibold text-fg-2 hover:bg-surface-2"
                          >
                            <Copy size={11} /> Copy link
                          </button>
                        </div>
                        <p className="text-[10px] leading-relaxed text-fg-3">
                          Public page copy: “Self-reported by the candidate. Latexy has not verified this
                          signal and it does not represent an employer endorsement or interest.” Turning
                          sharing off clears this link permanently; enabling it again creates a new link.
                        </p>
                      </div>
                    ) : (
                      <p className="flex items-center gap-1.5 text-[11px] text-fg-3">
                        <Share2 size={12} /> Not shared. No public signal link exists.
                      </p>
                    )}
                  </div>
                </section>
              )}
            </>
          )}
        </div>
      </div>
    </div>
  )
}
