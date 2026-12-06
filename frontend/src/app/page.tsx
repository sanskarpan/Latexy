import type { Metadata } from 'next'
import Link from 'next/link'
import { IconArrowRight, IconPlus } from '@tabler/icons-react'
import ProofDesk from '@/components/marketing/ProofDesk'
import ProofWorkflow from '@/components/marketing/ProofWorkflow'
import ProofReview from '@/components/marketing/ProofReview'
import ProofVersions from '@/components/marketing/ProofVersions'
import ProofSource from '@/components/marketing/ProofSource'
import ProofLedger from '@/components/marketing/ProofLedger'
import LandingMotion from '@/components/marketing/LandingMotion'
import { MarketingCTA } from '@/components/marketing/MarketingSections'
import { proofFonts } from '@/components/marketing/proof-fonts'
import { siteUrl } from '@/lib/site-url'
import './landing-proof.css'

// Public copy and samples are identical for every visitor. Prerender the
// homepage so the headline, proof sheet, and FAQ ship in the server HTML;
// account state and effective feature access still resolve in client gates.
export const dynamic = 'force-static'

const description =
    'A résumé and LaTeX studio for documents that read well to people and parse cleanly for machines. Write, review every line, tailor a version for the role, and compile a PDF.'
export const metadata: Metadata = {
    title: 'Latexy — Your experience, set in type',
    description,
    alternates: { canonical: '/' },
    openGraph: {
        title: 'Latexy — Your experience, set in type',
        description,
        url: '/',
        type: 'website',
    },
    twitter: {
        card: 'summary_large_image',
        title: 'Latexy — Your experience, set in type',
        description,
    },
    // Existing public Search Console ownership proof.
    verification: { google: '-JuXguMIM_kaznXdcKY8ygd7x6Iuhndu1xvV3_arsHs' },
}

const faq = [
    {
        question: 'Can I use Latexy for documents other than résumés?',
        answer: 'Yes. The LaTeX studio also supports papers, reports, and other LaTeX documents. Edit the source, choose pdfLaTeX, XeLaTeX, or LuaLaTeX, and compile a PDF.',
    },
    {
        question: 'Do I need to know LaTeX to use Latexy?',
        answer: 'No. Use familiar fields in the guided builder, or edit visually in the studio. The LaTeX source editor is available when you want detailed control.',
    },
    {
        question: 'Can I try Latexy without creating an account?',
        answer: 'When guest studio access is available, you can edit a sample résumé with limited usage. PDF generation depends on the features currently enabled. A saved workspace and the guided builder require an account.',
    },
    {
        question: 'Will AI change my résumé without asking me?',
        answer: 'You review suggestions and choose what to accept, edit, or keep. Check that every suggestion accurately reflects your real experience.',
    },
    {
        question: 'Does an ATS score guarantee an interview?',
        answer: 'No. ATS feedback helps you examine structure, readability, and keywords. It is guidance, not a hiring decision or a guarantee of compatibility with every applicant tracking system.',
    },
]

export default function LandingPage() {
    const applicationSchema = {
        '@context': 'https://schema.org',
        '@type': 'SoftwareApplication',
        name: 'Latexy',
        url: siteUrl(),
        applicationCategory: 'BusinessApplication',
        operatingSystem: 'Web',
        description,
    }
    const faqSchema = {
        '@context': 'https://schema.org',
        '@type': 'FAQPage',
        mainEntity: faq.map(item => ({
            '@type': 'Question',
            name: item.question,
            acceptedAnswer: { '@type': 'Answer', text: item.answer },
        })),
    }

    return (
        <div className={`pf-page ${proofFonts}`}>
            <LandingMotion />
            <script
                type="application/ld+json"
                dangerouslySetInnerHTML={{
                    __html: JSON.stringify(applicationSchema).replace(/</g, '\\u003c'),
                }}
            />
            <script
                type="application/ld+json"
                dangerouslySetInnerHTML={{
                    __html: JSON.stringify(faqSchema).replace(/</g, '\\u003c'),
                }}
            />

            <section className="pf-hero" aria-labelledby="landing-title">
                <div className="pf-wrap pf-hero-grid">
                    <div className="pf-hero-copy">
                        <p className="pf-eyebrow pf-reveal">01 / The proof sheet</p>
                        <h1 id="landing-title" className="pf-reveal">
                            Your experience,
                            <br />
                            <em>set in type.</em>
                        </h1>
                        <p className="pf-hero-deck pf-reveal">
                            Write once. Review every line. Tailor a version for the role. Then
                            compile a PDF that reads like a document — because it is one.
                        </p>
                        <div className="pf-hero-actions pf-reveal">
                            <MarketingCTA label="Start your résumé" />
                            <Link className="pf-hero-secondary" href="#proof-desk">
                                Inspect the sample
                                <IconArrowRight size={16} aria-hidden="true" />
                            </Link>
                        </div>
                        <p className="pf-hero-note pf-reveal">
                            Illustrative sample. No invented experience, and no promised
                            interviews.
                        </p>
                        <ul className="pf-hero-meta pf-reveal">
                            <li>LaTeX underneath</li>
                            <li>PDF output</li>
                            <li>Every change shown</li>
                        </ul>
                        <nav className="pf-hero-index" aria-label="On this page">
                            <p>In this edition</p>
                            <ol>
                                <li>
                                    <a href="#workflow">
                                        <span>02</span> The passes
                                    </a>
                                </li>
                                <li>
                                    <a href="#resume-feedback">
                                        <span>03</span> The margin
                                    </a>
                                </li>
                                <li>
                                    <a href="#tailor-application">
                                        <span>04</span> The versions
                                    </a>
                                </li>
                                <li>
                                    <a href="#source-to-pdf">
                                        <span>05</span> The source
                                    </a>
                                </li>
                                <li>
                                    <a href="#tracker">
                                        <span>06</span> The trail
                                    </a>
                                </li>
                                <li>
                                    <a href="#landing-faq">
                                        <span>07</span> Questions
                                    </a>
                                </li>
                            </ol>
                        </nav>
                    </div>

                    <div className="pf-hero-desk pf-reveal" id="proof-desk">
                        <ProofDesk />
                        <p className="pf-desk-caption">
                            Proof 01 <span aria-hidden="true">·</span> Alex Morgan{' '}
                            <span aria-hidden="true">·</span> illustrative sample
                        </p>
                    </div>
                </div>
            </section>

            <div className="pf-ticker">
                <p className="pf-ticker-track">
                    <span>LaTeX typeset</span>
                    <span>ATS preview</span>
                    <span>Versioned</span>
                    <span>Line review</span>
                    <span>Tailored</span>
                    <span>Source you keep</span>
                </p>
            </div>

            <ProofWorkflow />
            <ProofReview />
            <ProofVersions />
            <ProofSource />
            <ProofLedger />

            <section
                className="pf-section pf-faq"
                id="landing-faq"
                aria-labelledby="landing-faq-heading"
            >
                <div className="pf-wrap pf-faq-grid">
                    <div className="pf-section-copy pf-reveal">
                        <p className="pf-eyebrow">07 / Questions</p>
                        <h2 id="landing-faq-heading">
                            Before
                            <br />
                            <em>you start.</em>
                        </h2>
                        <p className="pf-deck">
                            A few quick answers about the studio, the source, and what a score can
                            and cannot tell you.
                        </p>
                    </div>
                    <div className="pf-faq-list pf-reveal">
                        {faq.map(item => (
                            <details key={item.question}>
                                <summary>
                                    <span>{item.question}</span>
                                    <IconPlus
                                        className="pf-faq-icon"
                                        size={18}
                                        aria-hidden="true"
                                    />
                                </summary>
                                <p>{item.answer}</p>
                            </details>
                        ))}
                    </div>
                </div>
            </section>
        </div>
    )
}
