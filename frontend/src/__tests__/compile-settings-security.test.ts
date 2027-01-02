import { describe, expect, it } from 'vitest'
import { ALLOWED_LATEXMK_FLAGS } from '@/lib/api-client'

describe('compile-settings security contract', () => {
  it('never offers shell escape as a compiler flag', () => {
    expect(ALLOWED_LATEXMK_FLAGS).not.toContain('--shell-escape')
  })
})
