import Link from 'next/link'
import { IconArrowUpRight } from '@tabler/icons-react'

const rows = [
    {
        company: 'Linear',
        role: 'Senior Product Designer',
        version: 'Tailored v3',
        stage: 'Interview',
        tone: 'live',
        updated: 'Today',
    },
    {
        company: 'Vercel',
        role: 'Design Systems Lead',
        version: 'Tailored v2',
        stage: 'Applied',
        tone: 'sent',
        updated: '2 days ago',
    },
    {
        company: 'Stripe',
        role: 'UX Researcher',
        version: 'Tailored v1',
        stage: 'Saved',
        tone: 'draft',
        updated: 'Last week',
    },
] as const

export default function ProofLedger() {
    return (
        <section className="pf-section pf-ledger" id="tracker" aria-labelledby="ledger-heading">
            <div className="pf-wrap pf-split">
                <div className="pf-section-copy pf-reveal">
                    <p className="pf-eyebrow">06 / The trail</p>
                    <h2 id="ledger-heading">
                        From saved
                        <br />
                        <em>to sent.</em>
                    </h2>
                    <p className="pf-deck">
                        The application is part of the document&apos;s story. Keep the version, the
                        stage, and the next step together.
                    </p>
                    <Link className="pf-text-link" href="/tracker">
                        Open the tracker
                        <IconArrowUpRight size={16} aria-hidden="true" />
                    </Link>
                    <p className="pf-fineprint">
                        Illustrative workspace. No outcome is promised by the stage labels.
                    </p>
                </div>

                <div className="pf-ledger-board pf-reveal">
                    <div className="pf-ledger-top">
                        <span>Application ledger</span>
                        <span>Sample workspace</span>
                    </div>
                    <div className="pf-ledger-head" aria-hidden="true">
                        <span>Role</span>
                        <span>Version</span>
                        <span>Stage</span>
                    </div>
                    <ol>
                        {rows.map(row => (
                            <li key={row.company}>
                                <span className="pf-ledger-mark" aria-hidden="true">
                                    {row.company.slice(0, 1)}
                                </span>
                                <div className="pf-ledger-role">
                                    <strong>{row.company}</strong>
                                    <span>{row.role}</span>
                                </div>
                                <span className="pf-ledger-version">{row.version}</span>
                                <span className={`pf-stage pf-stage-${row.tone}`}>{row.stage}</span>
                                <small>{row.updated}</small>
                            </li>
                        ))}
                    </ol>
                    <p className="pf-ledger-foot">
                        Every tailored version stays attached to the application that used it.
                    </p>
                </div>
            </div>
        </section>
    )
}
