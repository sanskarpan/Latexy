import { describe, expect, it } from 'vitest'
import { containsMentionToken } from '@/lib/comment-mentions'

describe('editor comment mention boundaries', () => {
  it('uses complete mention-token boundaries', () => {
    expect(containsMentionToken('@Ann, please review', 'Ann')).toBe(true)
    expect(containsMentionToken('@Anna please review', 'Ann')).toBe(false)
    expect(containsMentionToken('x@Ann please review', 'Ann')).toBe(false)
    expect(containsMentionToken('Please ping @Ann.', 'Ann')).toBe(true)
  })
})
