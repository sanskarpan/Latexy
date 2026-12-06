import { Instrument_Serif } from 'next/font/google'
import { GeistMono } from 'geist/font/mono'

/**
 * The proof-sheet face: a high-contrast editorial serif for display, paired
 * with Geist for interface copy and Geist Mono for source, parse sheets and
 * folio labels. Self-hosted through next/font, so there is no render-blocking
 * request to a third-party font CDN.
 */
export const proofDisplay = Instrument_Serif({
    subsets: ['latin'],
    weight: '400',
    style: ['normal', 'italic'],
    display: 'swap',
    variable: '--font-proof-display',
    fallback: ['Iowan Old Style', 'Palatino Linotype', 'Georgia', 'serif'],
})

export const proofMono = GeistMono

export const proofFonts = `${proofDisplay.variable} ${proofMono.variable}`
