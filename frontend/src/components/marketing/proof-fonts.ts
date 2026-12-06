import { Instrument_Serif } from 'next/font/google'

/**
 * The proof-sheet face: a high-contrast editorial serif for display, paired
 * with the app's Geist Sans body and JetBrains Mono UI roles. Instrument Serif
 * is self-hosted by next/font; Tinos remains the document specimen only.
 */
export const proofDisplay = Instrument_Serif({
    subsets: ['latin'],
    weight: '400',
    style: ['normal', 'italic'],
    display: 'swap',
    variable: '--font-proof-display',
    fallback: ['Iowan Old Style', 'Palatino Linotype', 'Georgia', 'serif'],
})

export const proofFonts = proofDisplay.variable
