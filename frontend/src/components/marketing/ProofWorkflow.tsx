import Link from 'next/link'
import { IconArrowNarrowRight } from '@tabler/icons-react'

const steps = [
    {
        number: '01',
        title: 'Write',
        copy: 'Start with what you did. Guided fields when you want speed; LaTeX source when you want control.',
        href: '#proof-desk',
    },
    {
        number: '02',
        title: 'Review',
        copy: 'Read it like an editor. Notes on structure, evidence, and clarity — each one yours to keep or refuse.',
        href: '#resume-feedback',
    },
    {
        number: '03',
        title: 'Tailor',
        copy: 'Bring the relevant work forward. A version for the role, drawn from the same experience.',
        href: '#tailor-application',
    },
    {
        number: '04',
        title: 'Compile',
        copy: 'Set the page in real LaTeX. A PDF with a clean text layer, and source you can keep.',
        href: '#source-to-pdf',
    },
] as const

export default function ProofWorkflow() {
    return (
        <section className="pf-section pf-workflow" id="workflow" aria-labelledby="workflow-heading">
            <div className="pf-wrap">
                <div className="pf-section-intro pf-reveal">
                    <p className="pf-eyebrow">02 / The passes</p>
                    <h2 id="workflow-heading">
                        Four passes.
                        <br />
                        <em>One page.</em>
                    </h2>
                    <p className="pf-deck">
                        The same document moves through every pass. Nothing is thrown away, and
                        nothing is invented.
                    </p>
                </div>
                <ol className="pf-steps">
                    {steps.map((step, index) => (
                        <li key={step.title} className="pf-step pf-reveal">
                            <Link href={step.href}>
                                <span className="pf-step-number">{step.number}</span>
                                <span className="pf-step-rule" aria-hidden="true" />
                                <h3>{step.title}</h3>
                                <p>{step.copy}</p>
                                <span className="pf-step-arrow" aria-hidden="true">
                                    <IconArrowNarrowRight size={22} stroke={1.3} />
                                </span>
                            </Link>
                            {index < steps.length - 1 && (
                                <span className="pf-step-tick" aria-hidden="true" />
                            )}
                        </li>
                    ))}
                </ol>
            </div>
        </section>
    )
}
