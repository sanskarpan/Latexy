import { describe, expect, it } from 'vitest'
import { editorRecoveryLoadBoundary } from '@/hooks/useLatexGeneratorRecovery'

describe('primary authenticated routes', () => {
  it('the editor boundary reports an unresolved session failure while preserving same-owner recovery', () => {
    const failed = {
      preserveRecovery: false,
      sourceStatus: 'error' as const,
      isLoading: false,
      resumeLoadError: null,
      hasSession: false,
      sessionError: new Error('Session lookup failed'),
      offlineDraftLoaded: false,
      offlinePdfLoaded: false,
    }
    expect(editorRecoveryLoadBoundary(failed)).toBe('session-error')
    expect(editorRecoveryLoadBoundary({ ...failed, hasSession: true, sourceStatus: 'ready' })).toBe('editor')
    expect(editorRecoveryLoadBoundary({ ...failed, preserveRecovery: true })).toBe('editor')
  })
})
