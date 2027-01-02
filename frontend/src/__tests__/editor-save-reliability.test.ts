import { describe, expect, it } from 'vitest'
import { editorRecoveryLoadBoundary } from '@/hooks/useLatexGeneratorRecovery'

describe('editor save reliability', () => {
  it('restores pending drafts after refresh and supports a fully offline reload', () => {
    const signedOut = {
      preserveRecovery: false,
      sourceStatus: 'ready' as const,
      isLoading: false,
      resumeLoadError: null,
      hasSession: false,
      sessionError: null,
      offlineDraftLoaded: false,
      offlinePdfLoaded: false,
    }
    expect(editorRecoveryLoadBoundary(signedOut)).toBe('empty')
    expect(editorRecoveryLoadBoundary({ ...signedOut, offlineDraftLoaded: true })).toBe('editor')
    expect(
      editorRecoveryLoadBoundary({
        ...signedOut,
        sourceStatus: 'pdf-only',
        offlinePdfLoaded: true,
      }),
    ).toBe('editor')
  })
})
