'use client'

import { useEffect, useRef, useState } from 'react'
import { IconRefresh } from '@tabler/icons-react'

const generalLine = 'Worked with engineering to ship the checkout flow.'

const roles = [
    {
        id: 'linear',
        company: 'Linear',
        title: 'Senior Product Designer',
        short: 'Senior PD',
        line: 'Designed the checkout flow with research and engineering.',
        keywords: ['research', 'prototyping', 'product strategy'],
        score: 87,
    },
    {
        id: 'vercel',
        company: 'Vercel',
        title: 'Design Systems Lead',
        short: 'Systems lead',
        line: 'Built the accessible component library used across product surfaces.',
        keywords: ['design systems', 'accessibility', 'components'],
        score: 84,
    },
    {
        id: 'stripe',
        company: 'Stripe',
        title: 'UX Researcher',
        short: 'UX research',
        line: 'Conducted interviews and turned research insights into product improvements.',
        keywords: ['user research', 'interviews', 'insights'],
        score: 89,
    },
] as const

type Variant = 'general' | 'tailored'
type View = 'pdf' | 'tex' | 'ats'
type Sequence = 'idle' | 'replaying'

function TexLine({ line }: { line: string }) {
    const parts = line.split(/(\\[a-zA-Z]+|[{]|[}]|%.*)/g)
    return (
        <>
            {parts.map((part, index) => {
                if (part.startsWith('\\')) {
                    return (
                        <span className="pf-tex-command" key={index}>
                            {part}
                        </span>
                    )
                }
                if (part === '{' || part === '}') {
                    return (
                        <span className="pf-tex-brace" key={index}>
                            {part}
                        </span>
                    )
                }
                if (part.startsWith('%')) {
                    return (
                        <span className="pf-tex-comment" key={index}>
                            {part}
                        </span>
                    )
                }
                return <span key={index}>{part}</span>
            })}
        </>
    )
}

export default function ProofDesk() {
    const [interactive, setInteractive] = useState(false)
    useEffect(() => setInteractive(true), [])
    const [variant, setVariant] = useState<Variant>('tailored')
    const [view, setView] = useState<View>('pdf')
    const [roleIndex, setRoleIndex] = useState(0)
    const [sequence, setSequence] = useState<Sequence>('idle')
    const [message, setMessage] = useState(
        'Sample tailored for Linear. Same experience, new emphasis.'
    )
    const [displayScore, setDisplayScore] = useState(87)
    const deskRef = useRef<HTMLDivElement>(null)
    const timers = useRef<number[]>([])
    const displayScoreRef = useRef(87)

    const role = roles[roleIndex]
    const score = variant === 'general' ? 62 : role.score
    const activeLine = variant === 'general' ? generalLine : role.line
    const keywords = variant === 'general' ? ['design systems'] : role.keywords

    // Start the proof choreography only when the sheet is actually on screen.
    useEffect(() => {
        const node = deskRef.current
        if (!node) return
        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
        const observer = new IntersectionObserver(
            entries => {
                if (entries.some(entry => entry.isIntersecting)) {
                    node.dataset.entrance = 'play'
                    observer.disconnect()
                }
            },
            { threshold: 0.35 }
        )
        observer.observe(node)
        return () => observer.disconnect()
    }, [])

    useEffect(() => {
        displayScoreRef.current = displayScore
    }, [displayScore])

    // Animate the score toward its state without making the live region noisy.
    useEffect(() => {
        if (!interactive || window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
            setDisplayScore(score)
            return
        }
        const from = displayScoreRef.current
        if (from === score) {
            setDisplayScore(score)
            return
        }
        const start = performance.now()
        const duration = 620
        let frame = 0
        const step = (now: number) => {
            const progress = Math.min(1, (now - start) / duration)
            const eased = 1 - Math.pow(1 - progress, 3)
            setDisplayScore(Math.round(from + (score - from) * eased))
            if (progress < 1) frame = requestAnimationFrame(step)
        }
        frame = requestAnimationFrame(step)
        return () => cancelAnimationFrame(frame)
    }, [score, interactive])

    useEffect(
        () => () => {
            timers.current.forEach(window.clearTimeout)
            timers.current = []
        },
        []
    )

    function clearSequence() {
        timers.current.forEach(window.clearTimeout)
        timers.current = []
        setSequence('idle')
    }

    function chooseVariant(next: Variant) {
        clearSequence()
        setVariant(next)
        setMessage(
            next === 'general'
                ? 'General version. The base document, with no tailoring applied.'
                : `Sample tailored for ${role.company}. Every change stays visible.`
        )
    }

    function chooseRole(nextIndex: number) {
        clearSequence()
        const next = roles[nextIndex]
        setRoleIndex(nextIndex)
        setVariant('tailored')
        setView('pdf')
        setMessage(`Sample tailored for ${next.company}. Same experience, new emphasis.`)
    }

    function replay() {
        if (!interactive) return
        clearSequence()
        setSequence('replaying')
        setView('pdf')
        setVariant('general')
        setMessage('The general version. Watch the proof tailor.')
        timers.current.push(
            window.setTimeout(() => {
                setVariant('tailored')
                setMessage(
                    `Sample tailored for ${roles[roleIndex].company}. Same experience, new emphasis.`
                )
            }, 1050)
        )
        timers.current.push(
            window.setTimeout(() => {
                setSequence('idle')
            }, 2800)
        )
    }

    const sourceLines = [
        '\\documentclass[11pt]{article}',
        '\\usepackage[margin=0.75in]{geometry}',
        '\\usepackage[T1]{fontenc}',
        '\\usepackage{lmodern}',
        '',
        '\\begin{document}',
        '\\begin{center}',
        '  {\\LARGE Alex Rivera}\\\\',
        '  Product Designer\\\\',
        '  London, UK · alex@example.com',
        '\\end{center}',
        '',
        '\\section*{Experience}',
        '\\textbf{Product Designer}, Nova Systems \\hfill 2022--Present',
        '\\begin{itemize}',
        '  \\item Led the onboarding redesign',
        '        from research to delivery.',
        `  \\item ${activeLine}`,
        '  \\item Owned the design system',
        '        and component library.',
        '  \\item Partnered with engineering on',
        '        accessible web and mobile features.',
        '\\end{itemize}',
        '',
        '\\section*{Skills}',
        '  Product strategy · interaction design',
        '  · research · design systems',
        '\\end{document}',
    ]

    const parsedLines = [
        { kind: 'name', text: 'Alex Rivera' },
        { kind: 'role', text: 'Product Designer' },
        { kind: 'contact', text: 'London, UK · alex@example.com' },
        { kind: 'section', text: 'EXPERIENCE' },
        { kind: 'entry', text: 'Product Designer — Nova Systems · 2022—Present' },
        { kind: 'bullet', text: 'Led the onboarding redesign from research to delivery.' },
        { kind: 'bullet', text: activeLine },
        { kind: 'bullet', text: 'Owned the design system and component library.' },
        {
            kind: 'bullet',
            text: 'Partnered with engineering on accessible web and mobile features.',
        },
        { kind: 'section', text: 'SKILLS' },
        {
            kind: 'skills',
            text: 'Product strategy · interaction design · research · design systems',
        },
    ]

    const file =
        view === 'pdf' ? 'alex-rivera.pdf' : view === 'tex' ? 'alex-rivera.tex' : 'ats-parse.txt'

    return (
        <div
            ref={deskRef}
            className="pf-desk"
            data-testid="proof-desk"
            data-view={view}
            data-variant={variant}
            data-target={role.id}
            data-sequence={sequence}
        >
            <div className="pf-desk-bar">
                <p className="pf-desk-file">
                    <span className="pf-desk-file-mark" aria-hidden="true" />
                    {file}
                </p>
                <span className="pf-desk-engine">
                    <span className="pf-pulse" aria-hidden="true" />
                    lualatex
                </span>
            </div>

            <div className="pf-desk-toolbar">
                <div className="pf-view-switch" role="group" aria-label="Document view">
                    {(['pdf', 'tex', 'ats'] as const).map(value => (
                        <button
                            key={value}
                            type="button"
                            disabled={!interactive}
                            aria-pressed={view === value}
                            onClick={() => {
                                clearSequence()
                                setView(value)
                            }}
                        >
                            {value === 'pdf' ? 'PDF' : value === 'tex' ? 'LaTeX' : 'ATS'}
                        </button>
                    ))}
                </div>
                <p className="pf-desk-toolbar-note">Illustrative sample · edits stay here</p>
            </div>

            <div className="pf-desk-job">
                <span className="pf-desk-job-label">Tailoring for</span>
                <div className="pf-target-chips" role="group" aria-label="Choose a target role">
                    {roles.map((item, index) => (
                        <button
                            type="button"
                            key={item.id}
                            className="pf-target-chip"
                            disabled={!interactive}
                            aria-pressed={variant === 'tailored' && roleIndex === index}
                            aria-label={`${item.title} at ${item.company}`}
                            title={`${item.title} · ${item.company}`}
                            onClick={() => chooseRole(index)}
                        >
                            <strong>{item.company}</strong>
                            <span>{item.short}</span>
                        </button>
                    ))}
                </div>
                {variant === 'tailored' ? (
                    <ul className="pf-desk-keywords" aria-label="Sample matched keywords">
                        {keywords.map(keyword => (
                            <li key={keyword}>{keyword}</li>
                        ))}
                    </ul>
                ) : (
                    <p className="pf-desk-keywords-note">Base version · no target role</p>
                )}
                <button
                    type="button"
                    className="pf-replay"
                    data-testid="proof-replay"
                    data-replaying={sequence === 'replaying'}
                    disabled={!interactive}
                    onClick={replay}
                    aria-label="Replay the tailoring proof"
                >
                    <IconRefresh size={12} aria-hidden="true" />
                    <span>{sequence === 'replaying' ? 'Replaying' : 'Replay proof'}</span>
                </button>
            </div>

            <div className="pf-desk-stage">
                <aside className="pf-rail pf-rail-left" aria-hidden="true">
                    <span className="pf-rail-kicker">Proof</span>
                    <strong className="pf-rail-folio">No. 01</strong>
                    <span className="pf-rail-vertical">Alex Rivera / sample</span>
                    <span className="pf-rail-mark">+</span>
                </aside>

                <div className="pf-paper-wrap">
                    {view === 'pdf' && (
                        <article
                            className="pf-paper"
                            data-variant={variant}
                            aria-label={
                                variant === 'tailored'
                                    ? 'Illustrative tailored résumé proof for Alex Rivera, with one revised line'
                                    : 'Illustrative general résumé proof for Alex Rivera'
                            }
                        >
                            <header className="pf-paper-head">
                                <h2>Alex Rivera</h2>
                                <p className="pf-paper-role">Product Designer</p>
                                <p className="pf-paper-contact">
                                    London, UK <span aria-hidden="true">·</span> alex@example.com{' '}
                                    <span aria-hidden="true">·</span> alexrivera.example
                                </p>
                            </header>
                            <section className="pf-paper-section">
                                <h3>Experience</h3>
                                <div className="pf-paper-entry">
                                    <strong>Product Designer</strong>
                                    <span>Nova Systems</span>
                                    <small>2022—Present</small>
                                </div>
                                <ul>
                                    <li>Led the onboarding redesign from research to delivery.</li>
                                    {variant === 'tailored' && (
                                        <li className="pf-paper-old" title="Original line">
                                            {generalLine}
                                        </li>
                                    )}
                                    <li
                                        className={
                                            variant === 'tailored' ? 'pf-paper-changed' : undefined
                                        }
                                        data-testid="proof-tailored-line"
                                    >
                                        {activeLine}
                                    </li>
                                    <li>Owned the design system and component library.</li>
                                    <li>
                                        Partnered with engineering on accessible web and mobile
                                        features.
                                    </li>
                                </ul>
                            </section>
                            <section className="pf-paper-section">
                                <h3>Selected work</h3>
                                <p>Checkout flow · onboarding · design system</p>
                            </section>
                            <section className="pf-paper-section">
                                <h3>Skills</h3>
                                <p>
                                    Product strategy · interaction design · research · design
                                    systems
                                </p>
                            </section>
                            <p className="pf-paper-foot" aria-hidden="true">
                                {variant === 'general'
                                    ? 'General version'
                                    : `Tailored · ${role.company}`}
                            </p>
                        </article>
                    )}

                    {view === 'tex' && (
                        <article
                            className="pf-paper pf-source-sheet"
                            aria-label="Illustrative LaTeX source for the sample résumé"
                        >
                            <div className="pf-source-head">
                                <span>alex-rivera.tex</span>
                                <span>UTF-8 · lualatex</span>
                            </div>
                            <pre aria-label="LaTeX source" tabIndex={0}>
                                <code>
                                    {sourceLines.map((line, index) => (
                                        <span
                                            className="pf-code-line"
                                            key={`${index}-${line}`}
                                            data-changed={
                                                line.includes(activeLine) ? 'true' : undefined
                                            }
                                        >
                                            <span className="pf-code-number" aria-hidden="true">
                                                {String(index + 1).padStart(2, '0')}
                                            </span>
                                            <span className="pf-code-text">
                                                <TexLine line={line} />
                                            </span>
                                        </span>
                                    ))}
                                </code>
                            </pre>
                            <div className="pf-source-foot" aria-hidden="true">
                                <span>sample source</span>
                                <span>not a live compile</span>
                            </div>
                        </article>
                    )}

                    {view === 'ats' && (
                        <article
                            className="pf-paper pf-ats-sheet"
                            aria-label="Illustrative ATS parse of the sample résumé"
                        >
                            <div className="pf-ats-head">
                                <span>ats-parse.txt</span>
                                <span>{score} match · sample</span>
                            </div>
                            <ol className="pf-ats-lines">
                                {parsedLines.map((line, index) => (
                                    <li key={`${line.kind}-${index}`}>
                                        <span className="pf-ats-number" aria-hidden="true">
                                            {String(index + 1).padStart(2, '0')}
                                        </span>
                                        <div>
                                            <span className="pf-ats-kind">{line.kind}</span>
                                            <p>{line.text}</p>
                                        </div>
                                    </li>
                                ))}
                            </ol>
                            <div className="pf-ats-keywords">
                                <span>Matched</span>
                                {keywords.map(keyword => (
                                    <em key={keyword}>{keyword}</em>
                                ))}
                            </div>
                            <p className="pf-ats-note">
                                Text layer present. Reading order not verified. Sample parse only;
                                results vary by system.
                            </p>
                        </article>
                    )}
                </div>

                <aside className="pf-rail pf-rail-right">
                    <div className="pf-rail-note">
                        <span>01 / Edit</span>
                        <p>
                            {variant === 'general'
                                ? 'Base version. No tailoring applied.'
                                : 'One line rewritten from your own history.'}
                        </p>
                    </div>
                    <div className="pf-rail-note">
                        <span>02 / Parse</span>
                        <p>Text layer present. Reading order not verified.</p>
                    </div>
                    <div className="pf-rail-note pf-rail-note-muted">
                        <span>03 / Keep</span>
                        <p>Nothing is sent or saved from this sample.</p>
                    </div>
                </aside>
            </div>

            <div className="pf-desk-controls">
                <div className="pf-variant" role="group" aria-label="Document version">
                    <button
                        type="button"
                        disabled={!interactive}
                        aria-pressed={variant === 'general'}
                        onClick={() => chooseVariant('general')}
                    >
                        General
                    </button>
                    <button
                        type="button"
                        disabled={!interactive}
                        aria-pressed={variant === 'tailored'}
                        onClick={() => chooseVariant('tailored')}
                    >
                        Tailored
                    </button>
                </div>
                <p className="pf-desk-score">
                    <strong data-testid="proof-score" aria-hidden="true">
                        {displayScore}
                    </strong>
                    <span aria-hidden="true">sample match</span>
                    <span className="sr-only" aria-live="polite">
                        Sample match: {score}.
                    </span>
                </p>
            </div>

            <p className="pf-desk-status" role="status">
                {message}
            </p>
            <p className="pf-desk-disclaimer">
                Illustrative sample. ATS feedback is guidance, not a hiring prediction.
            </p>
        </div>
    )
}
