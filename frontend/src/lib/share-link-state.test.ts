import { describe, expect, it } from 'vitest'
import {
  classifyShareLinkError,
  SHARE_LINK_ERROR_COPY,
} from '@/lib/share-link-state'

describe('share link error classification', () => {
  it('keeps revoked and missing tokens distinct from a valid no-artifact link', () => {
    expect(classifyShareLinkError('HTTP 404: Share link not found or has been revoked')).toBe('revoked')
    expect(classifyShareLinkError('Not found or revoked')).toBe('revoked')
    expect(classifyShareLinkError('HTTP 404: No compiled PDF available yet. Please compile your resume first.')).toBe('no-artifact')
    expect(classifyShareLinkError('Resume has not been compiled yet.')).toBe('no-artifact')
    expect(classifyShareLinkError('HTTP 404: PDF no longer available. Please recompile your resume and regenerate the share link.')).toBe('artifact-unavailable')
  })

  it('does not turn transport errors into a false artifact claim', () => {
    expect(classifyShareLinkError('Failed to fetch')).toBe('unknown')
    expect(classifyShareLinkError('')).toBe('unknown')
  })

  it('explains the owner action for a valid link without an accepted PDF', () => {
    const copy = SHARE_LINK_ERROR_COPY['no-artifact']
    expect(copy.title).toBe('No accepted PDF yet')
    expect(copy.needsOwnerAction).toBe(true)
    expect(copy.message).toMatch(/compile/i)
    expect(copy.message).toMatch(/accept/i)
    expect(SHARE_LINK_ERROR_COPY.revoked.needsOwnerAction).toBe(false)
    expect(SHARE_LINK_ERROR_COPY.revoked.title).toBe('Link unavailable')
  })
})
