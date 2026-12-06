import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import ProofDesk from '@/components/marketing/ProofDesk'
import ProofWorkflow from '@/components/marketing/ProofWorkflow'
import ProofReview from '@/components/marketing/ProofReview'
import ProofVersions from '@/components/marketing/ProofVersions'
import ProofSource from '@/components/marketing/ProofSource'
import ProofLedger from '@/components/marketing/ProofLedger'

describe('Proof landing public HTML', () => {
    it('renders the workflow destinations and a real document instead of an image', () => {
        const workflow = renderToStaticMarkup(createElement(ProofWorkflow))
        for (const destination of [
            '#proof-desk',
            '#resume-feedback',
            '#tailor-application',
            '#source-to-pdf',
        ]) {
            expect(workflow).toContain(`href="${destination}"`)
        }

        const desk = renderToStaticMarkup(createElement(ProofDesk))
        expect(desk).toContain('Alex Morgan')
        expect(desk).toContain('Designed the checkout flow with research and engineering.')
        expect(desk).toContain('Worked with engineering to ship the checkout flow.')
        expect(desk).toContain('pf-paper-old')
        expect(desk).toContain('aria-label="Replay the tailoring proof"')
        expect(desk).toContain(
            'aria-label="Illustrative tailored résumé proof for Alex Morgan, with one revised line"'
        )
        expect(desk).toContain('role="status"')
        expect(desk).toContain('Illustrative sample. ATS feedback is guidance')
        expect(desk).not.toMatch(/<(img|canvas)\b/)
        expect(desk).toContain('disabled=""')
    })

    it('keeps review, ATS and compilation limits beside the demonstrations', () => {
        const review = renderToStaticMarkup(createElement(ProofReview))
        expect(review).toContain('ATS feedback is guidance, not a hiring prediction.')
        expect(review).toContain('Illustrative sample. No model is running on this page.')
        expect(review).toContain('Start with the work you owned.')

        const source = renderToStaticMarkup(createElement(ProofSource))
        expect(source).toContain('This preview is illustrative.')
        expect(source).toContain('aria-label="Illustrative LaTeX source"')
        expect(source).toContain('Text layer')
        expect(source).not.toMatch(/<(img|canvas)\b/)
    })

    it('renders two versions from the same experience and no invented outcomes', () => {
        const versions = renderToStaticMarkup(createElement(ProofVersions))
        expect(versions).toContain('aria-label="Illustrative general résumé version"')
        expect(versions).toContain(
            'aria-label="Illustrative résumé version tailored for Linear"'
        )
        expect(versions).toContain('Illustrative versions. Your history stays yours.')
        expect(versions.match(/<article/g)).toHaveLength(2)

        const ledger = renderToStaticMarkup(createElement(ProofLedger))
        expect(ledger).toContain('Illustrative workspace.')
        expect(ledger).toContain('No outcome is promised by the stage labels.')
        expect(ledger).not.toMatch(/\d+%|guarantee|callback/i)
    })
})
