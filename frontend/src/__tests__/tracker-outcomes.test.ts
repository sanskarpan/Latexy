import { describe, expect, it } from 'vitest'
import {
  CANDIDATE_OUTCOME_EVENT_TYPES,
  employerResponseDays,
  outcomeBadges,
  rejectionReasonLabel,
} from '@/lib/tracker-outcomes'
import type { ApplicationOutcomeSummary } from '@/lib/api-client'

const summary = (overrides: Partial<ApplicationOutcomeSummary> = {}): ApplicationOutcomeSummary => ({
  employer_viewed_at: null,
  employer_downloaded_at: null,
  first_employer_response_at: null,
  days_to_first_employer_response: null,
  latest_employer_event: null,
  candidate_no_response_reported: false,
  priority: false,
  visible_to_employer: false,
  ...overrides,
})

describe('tracker outcome helper semantics', () => {
  it('keeps candidate self-reports separate from employer-reported badges', () => {
    const badges = outcomeBadges(
      summary({
        candidate_no_response_reported: true,
        priority: true,
      }),
    )
    expect(badges.map((badge) => badge.label)).toEqual([
      'Priority (self-reported)',
      'You reported no response',
    ])
    const candidateOnly = badges.find((badge) => badge.key === 'candidate-no-response')
    expect(candidateOnly?.title).toContain('does not label this application as ghosted')
    expect(JSON.stringify(badges).toLowerCase()).not.toContain('"ghosted":true')
  })

  it('shows response days only when an employer-reported response timestamp exists', () => {
    expect(employerResponseDays(summary({ days_to_first_employer_response: 4 }))).toBeNull()
    const employerSummary = summary({
      first_employer_response_at: '2026-12-04T00:00:00Z',
      days_to_first_employer_response: 4,
      employer_viewed_at: '2026-12-01T00:00:00Z',
      employer_downloaded_at: '2026-12-01T01:00:00Z',
    })
    expect(employerResponseDays(employerSummary)).toBe(4)
    expect(outcomeBadges(employerSummary).map((badge) => badge.label)).toEqual([
      'Employer viewed',
      'Employer downloaded',
      'Employer responded · 4d',
    ])
  })

  it('offers candidate event/reason choices including explicit no-response', () => {
    expect(CANDIDATE_OUTCOME_EVENT_TYPES).toContain('no_response')
    expect(CANDIDATE_OUTCOME_EVENT_TYPES).not.toContain('viewed')
    expect(rejectionReasonLabel('timing')).toBe('Timing or role filled')
  })
})
