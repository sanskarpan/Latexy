import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import {
  CANDIDATE_OUTCOME_EVENT_TYPES,
  employerResponseDays,
  outcomeBadges,
  rejectionReasonLabel,
} from '@/lib/tracker-outcomes'
import type { ApplicationOutcomeSummary } from '@/lib/api-client'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

const panelSource = read('../components/ApplicationOutcomesPanel.tsx')
const trackerSource = read('../app/tracker/page.tsx')
const apiClientSource = read('../lib/api-client.ts')
const adminSource = read('../app/admin/page.tsx')
const publicServerSource = read('../app/application-signal/[token]/page.tsx')
const publicClientSource = read('../app/application-signal/[token]/ApplicationSignalClient.tsx')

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

describe('application outcomes panel and tracker integration', () => {
  it('separates employer-reported and self-reported sections with explicit non-ghosting copy', () => {
    expect(panelSource).toContain('Employer-reported')
    expect(panelSource).toContain('You-reported (self-reported)')
    expect(panelSource).toContain('not an employer signal')
    expect(panelSource).toContain('Latexy never')
    expect(panelSource).toContain('Self-reported by the candidate. Latexy has not verified this')
    expect(panelSource).toContain('Rejection reason (optional)')
    expect(panelSource).toContain('Outcome note')
    expect(panelSource).toContain('maxLength={500}')
    expect(panelSource).toContain('update_tracker_status')
  })

  it('uses e05 disabled guards for candidate writes and signal updates', () => {
    expect(panelSource).toContain("disabled={!can('e05') || submitting}")
    expect(panelSource).toContain("disabled={!can('e05') || deletingId === item.id}")
    expect(panelSource).toContain("disabled={!can('e05') || signalBusy}")
    expect(panelSource).toContain("if (!can('e05') || !candidateEnabled || submitting) return")
    expect(panelSource).toContain("if (!can('e05') || !signalEnabled || signalBusy) return")
    expect(panelSource).toContain('aria-description={!can(\'e05\')')
  })

  it('never exposes share bearer tokens as raw fields or lets public sharing bypass priority', () => {
    expect(panelSource).not.toContain('share_token:')
    expect(panelSource).toContain('value={signal.share_url}')
    expect(panelSource).toContain('disabled={!can(\'e05\') || signalBusy || !signal.priority}')
    expect(panelSource).toContain('sharing off clears this link')
    expect(panelSource).toContain('No company, role, outcomes, notes, email, or event analytics are')
    expect(panelSource).toContain('are included.')
  })

  it('mounts from the card menu only after safe capabilities fetch and keeps failure non-fatal', () => {
    expect(trackerSource).toContain('.getTrackerOutcomeCapabilities()')
    expect(trackerSource).toContain('.catch(() => {\n        if (!cancelled) setOutcomeCapabilities(null)\n      })')
    expect(trackerSource).toContain('showOutcomePanel')
    expect(trackerSource).toContain('showOutcomes &&')
    expect(trackerSource).toContain('onClick={() => { closeMenu(true); onOutcomes(app) }}')
    expect(trackerSource).toContain('Outcomes &amp; signal')
    expect(trackerSource).toContain('<ApplicationOutcomesPanel')
    expect(trackerSource).toContain('outcomeBadges(app.outcome_summary)')
    expect(trackerSource).toContain('onOutcomes={setOutcomesApp}')
  })

  it('wires all API client methods and keeps the public fetch cacheless/no-tracking', () => {
    expect(apiClientSource).toContain('getTrackerOutcomeCapabilities()')
    expect(apiClientSource).toContain('recordCandidateOutcome(')
    expect(apiClientSource).toContain('deleteCandidateOutcome(')
    expect(apiClientSource).toContain('updateCandidateSignal(')
    expect(apiClientSource).toContain('getPublicApplicationSignal(')
    expect(apiClientSource).toContain('cache: \'no-store\'')
    expect(apiClientSource).toContain('outcome_summary?: ApplicationOutcomeSummary')
  })

  it('filters the admin Feature Flags tab to runtime flags including all three outcome gates', () => {
    for (const key of [
      'tracker_candidate_outcomes',
      'tracker_candidate_signal',
      'tracker_employer_outcomes',
    ]) {
      expect(adminSource).toContain(`'${key}'`)
    }
    expect(adminSource).toContain('RUNTIME_FLAG_KEYS.has(flag.key)')
    expect(adminSource).not.toContain('tracker_candidate_outcomes: true')
  })
})

describe('public application signal page privacy boundary', () => {
  it('is no-index and no-referrer metadata with a forced dynamic render', () => {
    expect(publicServerSource).toContain('index: false')
    expect(publicServerSource).toContain('follow: false')
    expect(publicServerSource).toContain('nocache: true')
    expect(publicServerSource).toContain("referrer: 'no-referrer'")
    expect(publicServerSource).toContain("export const dynamic = 'force-dynamic'")
  })

  it('renders only the allowlisted priority label and disclosure, with no analytics or external links', () => {
    expect(publicClientSource).toContain('getPublicApplicationSignal(token)')
    expect(publicClientSource).toContain('ph-no-capture')
    expect(publicClientSource).toContain('{data.label}')
    expect(publicClientSource).toContain('{data.disclosure}')
    expect(publicClientSource).not.toContain('company_name')
    expect(publicClientSource).not.toContain('role_title')
    expect(publicClientSource).not.toContain('application_id')
    expect(publicClientSource).not.toContain('candidate_no_response')
    expect(publicClientSource).not.toContain('recordCandidateOutcome')
    expect(publicClientSource).not.toContain('getApplicationOutcomes')
    expect(publicClientSource).not.toContain('trackBusinessEvent')
    expect(publicClientSource).not.toContain('captureAnalyticsEvent')
    expect(publicClientSource).not.toContain('posthog')
    expect(publicClientSource).not.toMatch(/<a\s/)
    expect(publicClientSource).not.toContain('href=')
  })

  it('server rejects malformed public payloads instead of rendering arbitrary fields', () => {
    expect(publicClientSource).toContain('response.priority !== true')
    expect(publicClientSource).toContain('setData({\n          priority: true,\n          label: response.label,\n          disclosure: response.disclosure,\n        })')
  })
})
