import type {
  ApplicationOutcomeSummary,
  CandidateOutcomeEventType,
  EmployerOutcomeEventType,
  OutcomeRejectionReason,
} from './api-client'

export const CANDIDATE_OUTCOME_EVENT_TYPES: CandidateOutcomeEventType[] = [
  'interview',
  'offer',
  'rejected',
  'withdrawn',
  'no_response',
]

export const REJECTION_REASON_OPTIONS: Array<{ value: OutcomeRejectionReason; label: string }> = [
  { value: 'qualifications', label: 'Qualifications or experience' },
  { value: 'experience', label: 'Experience level' },
  { value: 'timing', label: 'Timing or role filled' },
  { value: 'role_closed', label: 'Role closed' },
  { value: 'other', label: 'Other or not stated' },
]

const CANDIDATE_LABELS: Record<CandidateOutcomeEventType, string> = {
  interview: 'Interview',
  offer: 'Offer',
  rejected: 'Rejected',
  withdrawn: 'I withdrew',
  no_response: 'No response (self-reported)',
}

const EMPLOYER_LABELS: Record<EmployerOutcomeEventType, string> = {
  viewed: 'Viewed application',
  downloaded: 'Downloaded resume',
  responded: 'Responded',
  rejected: 'Rejected',
  offer: 'Offer',
  interview: 'Interview',
}

export function candidateOutcomeLabel(event: string): string {
  return CANDIDATE_LABELS[event as CandidateOutcomeEventType] ?? event
}

export function employerOutcomeLabel(event: string): string {
  return EMPLOYER_LABELS[event as EmployerOutcomeEventType] ?? event
}

export function rejectionReasonLabel(code: string | null | undefined): string | null {
  if (!code) return null
  return REJECTION_REASON_OPTIONS.find((item) => item.value === code)?.label ?? code
}

export type OutcomeBadgeTone = 'accent' | 'ok' | 'warn' | 'neutral'

export interface OutcomeBadge {
  key: string
  label: string
  title: string
  tone: OutcomeBadgeTone
}

export function employerResponseDays(summary?: ApplicationOutcomeSummary | null): number | null {
  // Response-day copy is allowed only when an employer-sourced response exists.
  if (!summary?.first_employer_response_at) return null
  return typeof summary.days_to_first_employer_response === 'number'
    ? summary.days_to_first_employer_response
    : null
}

export function outcomeBadges(summary?: ApplicationOutcomeSummary | null): OutcomeBadge[] {
  if (!summary) return []
  const badges: OutcomeBadge[] = []
  if (summary.visible_to_employer && summary.priority) {
    badges.push({
      key: 'priority-visible',
      label: 'Priority shared',
      title: 'Self-reported priority signal. Sharing is opt-in and the public link contains only the priority label and disclosure.',
      tone: 'accent',
    })
  } else if (summary.priority) {
    badges.push({
      key: 'priority',
      label: 'Priority (self-reported)',
      title: 'Self-reported priority signal, not an employer signal or endorsement.',
      tone: 'neutral',
    })
  }
  if (summary.employer_viewed_at) {
    badges.push({
      key: 'employer-viewed',
      label: 'Employer viewed',
      title: 'Employer-reported event from a connected ATS integration.',
      tone: 'ok',
    })
  }
  if (summary.employer_downloaded_at) {
    badges.push({
      key: 'employer-downloaded',
      label: 'Employer downloaded',
      title: 'Employer-reported resume download from a connected ATS integration.',
      tone: 'ok',
    })
  }
  if (summary.first_employer_response_at) {
    const days = employerResponseDays(summary)
    badges.push({
      key: 'employer-response',
      label: days == null ? 'Employer responded' : `Employer responded · ${days}d`,
      title: 'Employer-reported response from a connected ATS integration.',
      tone: 'ok',
    })
  }
  if (summary.candidate_no_response_reported) {
    badges.push({
      key: 'candidate-no-response',
      label: 'You reported no response',
      title: 'Self-reported by you. Latexy does not label this application as ghosted.',
      tone: 'warn',
    })
  }
  return badges
}

export function badgeToneClass(tone: OutcomeBadgeTone): string {
  switch (tone) {
    case 'accent':
      return 'bg-accent-soft text-accent-strong ring-accent/20'
    case 'ok':
      return 'bg-ok/10 text-ok ring-ok/20'
    case 'warn':
      return 'bg-warn/10 text-warn ring-warn/20'
    default:
      return 'bg-surface-2 text-fg-2 ring-line'
  }
}
