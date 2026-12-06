'use client'

import { useEffect, useState } from 'react'

const engines = {
    pdfLaTeX: {
        command: 'pdflatex main.tex',
        log: 'Sample pdfLaTeX log. This preview is not a live compile; the studio reports the real engine, page count, output size and errors.',
    },
    XeLaTeX: {
        command: 'xelatex main.tex',
        log: 'Sample XeLaTeX log. This preview is not a live compile; the studio reports the real engine, page count, output size and errors.',
    },
    LuaLaTeX: {
        command: 'lualatex main.tex',
        log: 'Sample LuaLaTeX log. This preview is not a live compile; the studio reports the real engine, page count, output size and errors.',
    },
} as const

type Engine = keyof typeof engines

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
    '  \\item Designed the checkout flow',
    '        with research and engineering.',
    '  \\item Owned the design system and',
    '        component library.',
    '  \\item Partnered with engineering on',
    '        accessible web and mobile features.',
    '\\end{itemize}',
    '',
    '\\section*{Skills}',
    '  Product strategy · interaction design',
    '  · research · design systems',
    '\\end{document}',
]

function TexLine({ line }: { line: string }) {
    return (
        <>
            {line.split(/(\\[a-zA-Z]+|[{]|[}]|%.*)/g).map((part, index) => {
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

export default function ProofSource() {
    const [interactive, setInteractive] = useState(false)
    useEffect(() => setInteractive(true), [])
    const [engine, setEngine] = useState<Engine>('LuaLaTeX')
    const current = engines[engine]

    return (
        <section
            className="pf-section pf-source"
            id="source-to-pdf"
            aria-labelledby="source-heading"
        >
            <div className="pf-wrap pf-split">
                <div className="pf-section-copy pf-reveal">
                    <p className="pf-eyebrow">05 / The source</p>
                    <h2 id="source-heading">
                        Typeset from source,
                        <br />
                        <em>not a screenshot.</em>
                    </h2>
                    <p className="pf-deck">
                        Under the editor is a real LaTeX document. Keep the source portable, or let
                        the studio handle the machinery.
                    </p>
                    <ul className="pf-checks">
                        <li>pdfLaTeX, XeLaTeX, and LuaLaTeX</li>
                        <li>A text layer, not a picture</li>
                        <li>Source you can take with you</li>
                    </ul>
                    <p className="pf-fineprint">
                        This preview is illustrative. Compilation runs in the studio when enabled.
                    </p>
                </div>

                <div className="pf-ide pf-reveal">
                    <div className="pf-ide-bar">
                        <div className="pf-ide-dots" aria-hidden="true">
                            <i />
                            <i />
                            <i />
                        </div>
                        <p>alex-rivera / build</p>
                        <label className="pf-engine">
                            <span>Engine</span>
                            <select
                                value={engine}
                                disabled={!interactive}
                                onChange={event => setEngine(event.target.value as Engine)}
                            >
                                {(Object.keys(engines) as Engine[]).map(value => (
                                    <option key={value} value={value}>
                                        {value}
                                    </option>
                                ))}
                            </select>
                        </label>
                    </div>

                    <div className="pf-ide-grid">
                        <div className="pf-ide-pane">
                            <div className="pf-pane-head">
                                <span>alex-rivera.tex</span>
                                <span>source</span>
                            </div>
                            <pre aria-label="Illustrative LaTeX source" tabIndex={0}>
                                <code>
                                    {sourceLines.map((line, index) => (
                                        <span className="pf-code-line" key={`${index}-${line}`}>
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
                        </div>

                        <div className="pf-ide-pane pf-output-pane">
                            <div className="pf-pane-head">
                                <span>alex-rivera.pdf</span>
                                <span>1 page</span>
                            </div>
                            <div className="pf-pdf-wrap">
                                <article
                                    className="pf-pdf-page"
                                    aria-label="Illustrative compiled PDF preview"
                                >
                                    <header>
                                        <strong>Alex Rivera</strong>
                                        <span>Product Designer</span>
                                        <small>London, UK · alex@example.com</small>
                                    </header>
                                    <p className="pf-pdf-label">Experience</p>
                                    <p className="pf-pdf-entry">
                                        <strong>Product Designer · Nova Systems</strong>
                                        <span>2022—Present</span>
                                    </p>
                                    <ul>
                                        <li>
                                            Designed the checkout flow with research and
                                            engineering.
                                        </li>
                                        <li>
                                            Led the onboarding redesign from research to delivery.
                                        </li>
                                        <li>Owned the design system and component library.</li>
                                    </ul>
                                    <p className="pf-pdf-label">Skills</p>
                                    <p>
                                        Product strategy · interaction design · research · design
                                        systems
                                    </p>
                                </article>
                            </div>
                            <dl className="pf-pdf-facts">
                                <div>
                                    <dt>Text layer</dt>
                                    <dd>Present</dd>
                                </div>
                                <div>
                                    <dt>Page</dt>
                                    <dd>1 of 1</dd>
                                </div>
                                <div>
                                    <dt>Source</dt>
                                    <dd>Portable</dd>
                                </div>
                            </dl>
                        </div>
                    </div>

                    <div className="pf-log" aria-live="polite">
                        <span>log</span>
                        <code>
                            {current.command}
                            {'\n'}
                            {current.log}
                        </code>
                    </div>
                </div>
            </div>
        </section>
    )
}
