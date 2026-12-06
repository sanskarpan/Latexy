import { expect, it, vi } from 'vitest'

import { metadata } from '../app/page'

// Next compiles next/font at build time; this test exercises metadata.
vi.mock('@/components/marketing/proof-fonts', () => ({ proofFonts: 'proof-fonts' }))

it('publishes the approved Search Console proof only through homepage metadata', () => {
  expect(metadata.verification).toEqual({
    google: '-JuXguMIM_kaznXdcKY8ygd7x6Iuhndu1xvV3_arsHs',
  })
})
