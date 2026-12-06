'use client'

import { useEffect, useState } from 'react'
import * as Tabs from '@radix-ui/react-tabs'
import { IconArrowBackUp, IconCheck } from '@tabler/icons-react'

type Topic = 'Structure' | 'Evidence' | 'Clarity'

const topics: Record<
    Topic,
    {
        kicker: string
        heading: string
        note: string
        original: string
        suggestion: string
    }
> = {
    Structure: {
        kicker: 'Line review · 01',
        heading: 'Start with the work you owned.',
        note: 'The sentence leads with the collaboration. Put your contribution first, then show how the team shaped it.',
        original: 'Worked with engineering to ship the checkout flow.',
        suggestion: 'Designed the checkout flow with research and engineering.',
    },
    Evidence: {
        kicker: 'Line review · 02',
        heading: 'Make the claim concrete.',
        note: '“Owned” is broad. Name the system and show how other teams used it — without adding a fact you cannot defend.',
        original: 'Owned the design system and component library.',
        suggestion: 'Maintained the design system and documented how product teams used it.',
    },
    Clarity: {
        kicker: 'Line review · 03',
        heading: 'Give the sentence one job.',
        note: 'Research and improvement are doing a lot of work. Name the turn from finding to shipped change.',
        original: 'Conducted user research and turned insights into product improvements.',
        suggestion:
            'Interviewed customers, then shipped the improvements their feedback pointed to.',
    },
}

const topicOrder: Topic[] = ['Structure', 'Evidence', 'Clarity']

export default function ProofReview() {
    const [interactive, setInteractive] = useState(false)
    useEffect(() => setInteractive(true), [])
    const [topic, setTopic] = useState<Topic>('Structure')
    const [accepted, setAccepted] = useState<Record<Topic, boolean>>({
        Structure: false,
        Evidence: false,
        Clarity: false,
    })
    const [status, setStatus] = useState('')

    function galley(active: Topic) {
        return (
            <article className="pf-galley" aria-label="Illustrative résumé excerpt">
                <header>
                    <h3>Alex Morgan</h3>
                    <p>Product Designer · Nova Systems</p>
                </header>
                <p className="pf-galley-label">Experience</p>
                <ul>
                    <li>Led the onboarding redesign from research to delivery.</li>
                    {topicOrder.map(key => (
                        <li
                            key={key}
                            className={
                                key === active
                                    ? accepted[key]
                                        ? 'pf-galley-active pf-galley-accepted'
                                        : 'pf-galley-active'
                                    : accepted[key]
                                      ? 'pf-galley-accepted'
                                      : undefined
                            }
                        >
                            {accepted[key] ? topics[key].suggestion : topics[key].original}
                        </li>
                    ))}
                </ul>
                <p className="pf-galley-note">
                    Illustrative sample. No model is running on this page.
                </p>
            </article>
        )
    }

    return (
        <section
            className="pf-section pf-review"
            id="resume-feedback"
            aria-labelledby="review-heading"
        >
            <div className="pf-wrap pf-split">
                <div className="pf-section-copy pf-reveal">
                    <p className="pf-eyebrow">03 / The margin</p>
                    <h2 id="review-heading">
                        Most résumés are written.
                        <br />
                        <em>Few are edited.</em>
                    </h2>
                    <p className="pf-deck">
                        Latexy reads the lines you would skip: the claim with no evidence, the verb
                        doing too little, the sentence that hides your part. You decide what stays.
                    </p>
                    <p className="pf-fineprint">
                        ATS feedback is guidance, not a hiring prediction.
                    </p>
                </div>

                <Tabs.Root
                    className="pf-review-desk pf-reveal"
                    value={topic}
                    onValueChange={value => {
                        setTopic(value as Topic)
                        setStatus('')
                    }}
                >
                    <Tabs.List className="pf-review-tabs" aria-label="Review a line">
                        {topicOrder.map(key => (
                            <Tabs.Trigger key={key} value={key} disabled={!interactive}>
                                {key}
                            </Tabs.Trigger>
                        ))}
                    </Tabs.List>

                    {topicOrder.map(key => {
                        const current = topics[key]
                        return (
                            <Tabs.Content value={key} key={key} className="pf-review-panel">
                                {galley(key)}
                                <aside className="pf-review-note">
                                    <p className="pf-note-kicker">{current.kicker}</p>
                                    <h3>{current.heading}</h3>
                                    <p>{current.note}</p>
                                    <div className="pf-suggestion">
                                        <span>Suggested revision</span>
                                        <p>{current.suggestion}</p>
                                    </div>
                                    <div className="pf-review-actions">
                                        <button
                                            type="button"
                                            className="pf-button pf-button-primary"
                                            disabled={!interactive}
                                            onClick={() => {
                                                const next = !accepted[key]
                                                setAccepted(value => ({
                                                    ...value,
                                                    [key]: next,
                                                }))
                                                setStatus(
                                                    next
                                                        ? 'Revision applied to this sample. You can undo it.'
                                                        : 'Previous wording restored.'
                                                )
                                            }}
                                        >
                                            {accepted[key] ? (
                                                <>
                                                    <IconArrowBackUp size={14} aria-hidden="true" />
                                                    Undo revision
                                                </>
                                            ) : (
                                                <>
                                                    Use this revision
                                                    <IconCheck size={14} aria-hidden="true" />
                                                </>
                                            )}
                                        </button>
                                        <button
                                            type="button"
                                            className="pf-button pf-button-ghost"
                                            disabled={!interactive}
                                            onClick={() => {
                                                setAccepted(value => ({
                                                    ...value,
                                                    [key]: false,
                                                }))
                                                setStatus(
                                                    'Original wording kept. You choose what goes on the page.'
                                                )
                                            }}
                                        >
                                            Keep original
                                        </button>
                                    </div>
                                </aside>
                            </Tabs.Content>
                        )
                    })}

                    <p className="pf-review-status" role="status">
                        {status}
                    </p>
                </Tabs.Root>
            </div>
        </section>
    )
}
