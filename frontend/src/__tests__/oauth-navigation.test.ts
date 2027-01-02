import { describe, expect, it } from 'vitest'

import { safeOAuthAuthorizationUrl } from '../lib/oauth-navigation'

const GITHUB = { hostname: 'github.com', pathname: '/login/oauth/authorize' }

describe('safeOAuthAuthorizationUrl', () => {
  it('accepts the exact HTTPS provider endpoint', () => {
    expect(
      safeOAuthAuthorizationUrl('https://github.com/login/oauth/authorize?state=opaque', GITHUB),
    ).toBe('https://github.com/login/oauth/authorize?state=opaque')
  })

  it.each([
    'http://github.com/login/oauth/authorize?state=opaque',
    'https://evil.example/login/oauth/authorize?state=opaque',
    'https://user:secret@github.com/login/oauth/authorize?state=opaque',
    'https://github.com:444/login/oauth/authorize?state=opaque',
    'https://github.com/login/oauth/authorize/evil?state=opaque',
    'javascript:alert(1)',
  ])('rejects an unsafe authorization URL: %s', (value) => {
    expect(safeOAuthAuthorizationUrl(value, GITHUB)).toBeNull()
  })
})
