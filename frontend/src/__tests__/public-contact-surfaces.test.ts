import { readFileSync } from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

import {
  BILLING_EMAIL,
  CONTACT_DOMAIN,
  LEGAL_EMAIL,
  PRIVACY_EMAIL,
  SUPPORT_EMAIL,
  mailtoHref,
} from '@/lib/contact'

const frontendRoot = process.cwd()
const repoRoot = path.resolve(frontendRoot, '..')

describe('public contact helpers', () => {
  it('builds mailto links with optional encoded subjects', () => {
    expect(mailtoHref('person@example.test')).toBe('mailto:person@example.test')
    expect(mailtoHref('person@example.test', 'Accessibility support')).toBe(
      'mailto:person@example.test?subject=Accessibility%20support',
    )
    expect(mailtoHref('person@example.test', 'Review & reply')).toBe(
      'mailto:person@example.test?subject=Review%20%26%20reply',
    )
  })

  it('publishes distinct contact addresses on the shared contact domain', () => {
    const addresses = [SUPPORT_EMAIL, PRIVACY_EMAIL, LEGAL_EMAIL, BILLING_EMAIL]
    expect(addresses.every((address) => address.endsWith(`@${CONTACT_DOMAIN}`))).toBe(true)
    expect(new Set(addresses).size).toBe(addresses.length)
    for (const address of addresses) {
      expect(mailtoHref(address)).toBe(`mailto:${address}`)
    }
  })

  it('keeps published legal copies byte-identical to the repository source', () => {
    const pairs = [
      ['legal/terms-of-service.md', 'public/legal/terms-of-service.md'],
      ['legal/privacy-policy.md', 'public/legal/privacy-policy.md'],
    ] as const

    for (const [source, published] of pairs) {
      const sourceBytes = readFileSync(path.join(repoRoot, source))
      const publishedBytes = readFileSync(path.join(frontendRoot, published))
      expect(publishedBytes.equals(sourceBytes), source).toBe(true)
    }
  })
})
