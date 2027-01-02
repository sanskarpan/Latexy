import { describe, expect, it } from 'vitest'
import {
  buildConsentEventPayload,
  normalizeConsentIdentifier,
  normalizeConsentSurface,
  resolveConsentDecision,
} from '@/lib/analytics/consent'

describe('first-party consent payload boundary', () => {
  it('sends only the allowlisted consent fields', () => {
    const payload = buildConsentEventPayload(
      'granted',
      'banner',
      '550e8400-e29b-41d4-a716-446655440000',
      '6ba7b810-9dad-11d1-80b4-00c04fd430c8',
      '7c9e6679-7425-40de-944b-e07fc1f90ae7',
    )

    expect(payload).toEqual({
      decision: 'granted',
      surface: 'banner',
      anonymous_id: '550e8400-e29b-41d4-a716-446655440000',
      session_id: '6ba7b810-9dad-11d1-80b4-00c04fd430c8',
      event_id: '7c9e6679-7425-40de-944b-e07fc1f90ae7',
    })
    expect(Object.keys(payload).sort()).toEqual([
      'anonymous_id',
      'decision',
      'event_id',
      'session_id',
      'surface',
    ])
    const serialized = JSON.stringify(payload).toLowerCase()
    expect(serialized).not.toContain('email')
    expect(serialized).not.toContain('name')
    expect(serialized).not.toContain('document')
    expect(serialized).not.toContain('replay')
  })

  it('drops free-form identifiers and buckets unknown surfaces', () => {
    expect(normalizeConsentSurface('banner')).toBe('banner')
    expect(normalizeConsentSurface('privacy_choices')).toBe('privacy_choices')
    expect(normalizeConsentSurface('person@example.com')).toBe('other')
    expect(normalizeConsentSurface('a'.repeat(300))).toBe('other')

    expect(normalizeConsentIdentifier('abc-123_safe:id')).toBe('abc-123_safe:id')
    expect(normalizeConsentIdentifier('person@example.com')).toBeNull()
    expect(normalizeConsentIdentifier('has spaces')).toBeNull()
    expect(normalizeConsentIdentifier('a'.repeat(129))).toBeNull()

    const payload = buildConsentEventPayload(
      'denied',
      'not-a-surface',
      'person@example.com',
      'has spaces',
      'not a valid event id',
    )
    expect(payload.surface).toBe('other')
    expect(payload.anonymous_id).toBeNull()
    expect(payload.session_id).toBeNull()
    expect(payload.event_id).not.toBe('not a valid event id')
  })
})

describe('consent decision transitions', () => {
  it('records a fresh grant or first denial exactly once', () => {
    expect(resolveConsentDecision(null, 'granted')).toBe('granted')
    expect(resolveConsentDecision(null, 'denied')).toBe('denied')
    expect(resolveConsentDecision('denied', 'granted')).toBe('granted')
    expect(resolveConsentDecision('granted', 'granted')).toBeNull()
    expect(resolveConsentDecision('denied', 'denied')).toBeNull()
    expect(resolveConsentDecision('denied', null)).toBeNull()
  })

  it('treats every move away from a grant as a withdrawal', () => {
    expect(resolveConsentDecision('granted', 'denied')).toBe('withdrawn')
    expect(resolveConsentDecision('granted', null)).toBe('withdrawn')
    expect(resolveConsentDecision('granted', 'withdrawn')).toBe('withdrawn')
  })
})
