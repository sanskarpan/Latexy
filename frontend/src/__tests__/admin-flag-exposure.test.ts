import { describe, expect, it } from 'vitest'
import {
  buildFlagExposurePayload,
  type FlagExposureMap,
} from '@/lib/analytics/flag-exposure'

describe('flag exposure payload boundary', () => {
  it('sends only operational flag keys and the evaluated boolean', () => {
    const payload = buildFlagExposurePayload(
      { upgrade_ctas: true, billing: false, deep_analysis_trial: true },
      '550e8400-e29b-41d4-a716-446655440000',
    )

    expect(payload).toEqual({
      anonymous_id: '550e8400-e29b-41d4-a716-446655440000',
      flags: [
        { key: 'deep_analysis_trial', enabled: true },
        { key: 'billing', enabled: false },
        { key: 'upgrade_ctas', enabled: true },
      ],
    })

    const serialized = JSON.stringify(payload).toLowerCase()
    expect(serialized).not.toContain('email')
    expect(serialized).not.toContain('name')
    expect(serialized).not.toContain('document')
    expect(serialized).not.toContain('prompt')
    expect(serialized).not.toContain('token')
    expect(serialized).not.toContain('user_agent')
    expect(serialized).not.toContain('ip_address')
  })

  it('ignores unknown keys and drops an invalid or missing browser id', () => {
    const unknown = {
      upgrade_ctas: true,
      not_a_real_flag: true,
    } as unknown as FlagExposureMap
    expect(buildFlagExposurePayload(unknown, 'abc-123')).toEqual({
      anonymous_id: 'abc-123',
      flags: [{ key: 'upgrade_ctas', enabled: true }],
    })

    expect(buildFlagExposurePayload({ upgrade_ctas: true }, 'person@example.com')).toBeNull()
    expect(buildFlagExposurePayload({ upgrade_ctas: true }, 'has spaces')).toBeNull()
    expect(buildFlagExposurePayload({ upgrade_ctas: true }, null)).toBeNull()
    expect(buildFlagExposurePayload({}, 'abc-123')).toBeNull()
  })
})
