/**
 * Decides whether the workspace tour should auto-open.
 *
 * The tour is only welcome for a brand-new account with no saved resumes. An
 * existing library must render immediately: never cover it with onboarding
 * while the list is still loading, and persist completion for accounts that
 * already have work so a later reload does not re-open the tour.
 */
export type OnboardingGateDecision = 'wait' | 'open' | 'mark-complete' | 'noop'

export function onboardingGateDecision(input: {
  signedIn: boolean
  onboardingReady: boolean
  hasCompletedOnboarding: boolean
  workspaceLoaded: boolean
  resumeCount: number
}): OnboardingGateDecision {
  if (!input.signedIn || !input.onboardingReady || input.hasCompletedOnboarding) return 'noop'
  // Wait for the authoritative library response before deciding. Opening while
  // the list is empty would briefly cover an existing user's resumes.
  if (!input.workspaceLoaded) return 'wait'
  return input.resumeCount > 0 ? 'mark-complete' : 'open'
}
