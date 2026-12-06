'use client'

import { useEffect, useState } from 'react'
import { IconArrowRight, IconCheck } from '@tabler/icons-react'

const baseLines = [
    'Led the onboarding redesign from research to delivery.',
    'Worked with engineering to ship the checkout flow.',
    'Owned the design system and component library.',
    'Partnered with engineering on accessible web and mobile features.',
]

type Version = {
    id: string
    company: string
    title: string
    summary: string
    tuned: string
    changed: number[]
    moved: number[]
    lines: string[]
}

const versions: Version[] = [
    {
        id: 'product',
        company: 'Linear',
        title: 'Senior Product Designer',
        summary:
            'Checkout work moves first, with your contribution and the collaboration in one line.',
        tuned: '1 line reworded · 1 line moved',
        changed: [0],
        moved: [],
        lines: [
            'Designed the checkout flow with research and engineering.',
            'Led the onboarding redesign from research to delivery.',
            'Owned the design system and component library.',
            'Partnered with engineering on accessible web and mobile features.',
        ],
    },
    {
        id: 'systems',
        company: 'Vercel',
        title: 'Design Systems Lead',
        summary:
            'The system and component work lead the page. The rest of the history stays in view.',
        tuned: '2 lines moved · 1 line reworded',
        changed: [2],
        moved: [0, 1],
        lines: [
            'Owned the design system and component library.',
            'Partnered with engineering on accessible web and mobile features.',
            'Designed the checkout flow with research and engineering.',
            'Led the onboarding redesign from research to delivery.',
        ],
    },
    {
        id: 'research',
        company: 'Stripe',
        title: 'UX Researcher',
        summary:
            'Research language comes forward, and the onboarding story leads with the work of understanding.',
        tuned: '1 line reworded · 2 lines moved',
        changed: [0],
        moved: [2],
        lines: [
            'Led research for the onboarding redesign, from interviews to delivery.',
            'Designed the checkout flow with research and engineering.',
            'Partnered with engineering on accessible web and mobile features.',
            'Owned the design system and component library.',
        ],
    },
] as const

export default function ProofVersions() {
    const [interactive, setInteractive] = useState(false)
    useEffect(() => setInteractive(true), [])
    const [index, setIndex] = useState(0)
    const [status, setStatus] = useState('Showing the version tailored for Linear.')

    const version = versions[index]

    function choose(next: number) {
        setIndex(next)
        setStatus(
            `Showing the version tailored for ${versions[next].company}, from the same four facts.`
        )
    }

    return (
        <section
            className="pf-section pf-versions"
            id="tailor-application"
            aria-labelledby="tailor-heading"
        >
            <div className="pf-wrap pf-split">
                <div className="pf-section-copy pf-reveal">
                    <p className="pf-eyebrow">04 / The versions</p>
                    <h2 id="tailor-heading">
                        One experience.
                        <br />
                        <em>Every role.</em>
                    </h2>
                    <p className="pf-deck">
                        Keep a general version. Make a copy for the job. Change the emphasis, never
                        the facts.
                    </p>

                    <div
                        className="pf-version-list"
                        role="group"
                        aria-label="Choose a tailored version"
                    >
                        {versions.map((item, itemIndex) => (
                            <button
                                type="button"
                                key={item.id}
                                disabled={!interactive}
                                aria-pressed={index === itemIndex}
                                onClick={() => choose(itemIndex)}
                            >
                                <span className="pf-version-index">
                                    {String(itemIndex + 1).padStart(2, '0')}
                                </span>
                                <span className="pf-version-name">
                                    <strong>{item.title}</strong>
                                    <small>{item.company}</small>
                                </span>
                                {index === itemIndex ? (
                                    <IconCheck size={16} aria-hidden="true" />
                                ) : (
                                    <IconArrowRight size={16} aria-hidden="true" />
                                )}
                            </button>
                        ))}
                    </div>

                    <p className="pf-fineprint">
                        Illustrative versions. Your history stays yours.
                    </p>
                </div>

                <div className="pf-version-stage pf-reveal">
                    <div className="pf-version-meta">
                        <span>
                            <i className="pf-legend-changed" aria-hidden="true" /> reworded
                        </span>
                        <span>
                            <i className="pf-legend-moved" aria-hidden="true" /> moved
                        </span>
                        <span className="pf-version-count">{version.tuned}</span>
                    </div>

                    <div className="pf-version-spread">
                        <figure className="pf-mini">
                            <figcaption>
                                <span>General version</span>
                                <small>Same experience, balanced</small>
                            </figcaption>
                            <article
                                className="pf-mini-paper"
                                aria-label="Illustrative general résumé version"
                            >
                                <header>
                                    <strong>Alex Morgan</strong>
                                    <span>Product Designer</span>
                                </header>
                                <p className="pf-mini-label">Experience</p>
                                <ul>
                                    {baseLines.map(line => (
                                        <li key={line}>{line}</li>
                                    ))}
                                </ul>
                                <span className="pf-mini-foot" aria-hidden="true">
                                    1 / 1
                                </span>
                            </article>
                        </figure>

                        <figure className="pf-mini pf-mini-tailored">
                            <figcaption>
                                <span>
                                    Tailored · {version.company}
                                </span>
                                <small>{version.title}</small>
                            </figcaption>
                            <article
                                className="pf-mini-paper"
                                aria-label={`Illustrative résumé version tailored for ${version.company}`}
                            >
                                <header>
                                    <strong>Alex Morgan</strong>
                                    <span>Product Designer</span>
                                </header>
                                <p className="pf-mini-label">Experience</p>
                                <ul>
                                    {version.lines.map((line, lineIndex) => {
                                        const changed = version.changed.includes(lineIndex)
                                        const moved = version.moved.includes(lineIndex)
                                        return (
                                            <li
                                                key={line}
                                                className={
                                                    changed
                                                        ? 'pf-mini-changed'
                                                        : moved
                                                          ? 'pf-mini-moved'
                                                          : undefined
                                                }
                                            >
                                                {line}
                                            </li>
                                        )
                                    })}
                                </ul>
                                <span className="pf-mini-foot" aria-hidden="true">
                                    1 / 1
                                </span>
                            </article>
                            <p className="pf-mini-note">{version.summary}</p>
                        </figure>
                    </div>
                    <p className="pf-version-status" role="status">
                        {status}
                    </p>
                </div>
            </div>
        </section>
    )
}
