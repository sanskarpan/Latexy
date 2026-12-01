import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const panel = readFileSync(
  new URL('../components/ReferencesPanel.tsx', import.meta.url),
  'utf8',
)

describe('References OAuth connect uses the authenticated POST routes (#2320)', () => {
  it('starts Zotero and Mendeley through the API client instead of a GET popup URL', () => {
    expect(panel).toContain('apiClient.startZoteroOAuth()')
    expect(panel).toContain('apiClient.startMendeleyOAuth()')
    expect(panel).not.toMatch(/window\.open\(`\$\{API_BASE\}\/(zotero|mendeley)\/connect`/)
    expect(panel).not.toContain('/zotero/connect')
    expect(panel).not.toContain('/mendeley/connect')
  })

  it('validates provider authorization URLs before navigating the popup', () => {
    expect(panel).toContain("safeOAuthAuthorizationUrl(rawAuthorizationUrl, {")
    expect(panel).toContain("hostname: 'www.zotero.org'")
    expect(panel).toContain("hostname: 'api.mendeley.com'")
    expect(panel).toContain('popup.location.assign(authorizationUrl)')
  })

  it('keeps a synchronous popup handle so async auth starts are not popup-blocked', () => {
    expect(panel).toMatch(/const popup = window\.open\('', '_blank'/)
    expect(panel).toContain('oauthPopup.current = popup')
  })
})
