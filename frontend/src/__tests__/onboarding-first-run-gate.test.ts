import { describe, expect, it } from 'vitest'
import { onboardingGateDecision } from '@/lib/onboarding-gate'

const base = {
  signedIn: true,
  onboardingReady: true,
  hasCompletedOnboarding: false,
  workspaceLoaded: true,
  resumeCount: 0,
}

describe('workspace onboarding gate', () => {
  it('waits for the library response before opening on a new account', () => {
    expect(onboardingGateDecision({ ...base, workspaceLoaded: false })).toBe('wait')
    expect(onboardingGateDecision(base)).toBe('open')
  })

  it('never covers an existing library and persists completion instead', () => {
    expect(onboardingGateDecision({ ...base, resumeCount: 3 })).toBe('mark-complete')
    expect(onboardingGateDecision({ ...base, hasCompletedOnboarding: true })).toBe('noop')
    expect(onboardingGateDecision({ ...base, signedIn: false })).toBe('noop')
  })

  it('keeps a previously dismissed tour closed without a server round trip', () => {
    expect(onboardingGateDecision({
      ...base,
      hasCompletedOnboarding: true,
      workspaceLoaded: false,
    })).toBe('noop')
  })
})
