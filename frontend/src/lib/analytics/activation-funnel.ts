/**
 * Canonical activation funnel milestones.
 *
 * The same six milestone keys are used by the first-party admin activation
 * report (`backend/app/services/admin_growth_service.py`) and by the PostHog
 * saved funnel. The JSON contract is the single source of truth so the two
 * funnels cannot silently drift again (#2308).
 *
 * Every `event` here must have at least one live server-side writer. The
 * backend contract test (`backend/test/test_analytics_funnel_contract.py`)
 * enumerates the allowlisted mirror vocabulary and fails CI when a milestone
 * loses its emitter.
 */

import contract from './activation-funnel.json'

export type ActivationMilestoneKey =
  | 'signup'
  | 'first_resume'
  | 'first_compile'
  | 'first_export'
  | 'first_optimize'
  | 'first_paid'

export interface ActivationMilestone {
  key: ActivationMilestoneKey
  label: string
  event: string
  writer: string
}

export const ACTIVATION_FUNNEL: readonly ActivationMilestone[] =
  contract.milestones.map((milestone) => ({
    key: milestone.key as ActivationMilestoneKey,
    label: milestone.label,
    event: milestone.event,
    writer: milestone.writer,
  }))

export const ACTIVATION_FUNNEL_EVENTS: readonly string[] = ACTIVATION_FUNNEL.map(
  (milestone) => milestone.event,
)

/** Stable order for PostHog funnel steps; never sort or dedupe this list. */
export function activationFunnelEvents(): string[] {
  return [...ACTIVATION_FUNNEL_EVENTS]
}
