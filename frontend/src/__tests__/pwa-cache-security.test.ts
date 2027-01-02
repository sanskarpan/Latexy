import { existsSync, readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const MANIFEST = JSON.parse(readFileSync(new URL('../../public/manifest.json', import.meta.url), 'utf8'))

describe('PWA cache privacy contract', () => {
  it('ships installable PNG icons including a maskable icon', () => {
    expect(MANIFEST.id).toBe('/')
    expect(MANIFEST.scope).toBe('/')
    expect(MANIFEST.display).toBe('standalone')
    expect(MANIFEST.icons).toEqual(expect.arrayContaining([
      expect.objectContaining({ src: '/icons/icon-192.png', sizes: '192x192', type: 'image/png' }),
      expect.objectContaining({ src: '/icons/icon-512.png', sizes: '512x512', type: 'image/png' }),
      expect.objectContaining({ src: '/icons/icon-512-maskable.png', purpose: 'maskable' }),
    ]))
    for (const icon of MANIFEST.icons) {
      expect(existsSync(new URL(`../../public${icon.src}`, import.meta.url))).toBe(true)
    }
  })
})
