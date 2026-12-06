'use client'

import Link from 'next/link'
import { IconArrowRight, IconArrowUpRight } from '@tabler/icons-react'
import { BrandLogo } from '@/components/brand/BrandLogo'
import CapabilityGate from '@/components/CapabilityGate'
import { MarketingCTA } from './MarketingSections'
import { useFeatureFlags } from '@/contexts/FeatureFlagsContext'
import { proofFonts } from './proof-fonts'
import { mailtoHref, SUPPORT_EMAIL } from '@/lib/contact'
import PrivacyChoicesButton from '@/components/analytics/PrivacyChoicesButton'

export default function LandingFooter({ year }: { year: number }) {
    const { billing } = useFeatureFlags()
    return (
        <footer className={`pf-footer ${proofFonts}`}>
            <div className="pf-wrap">
                <section className="pf-closing" aria-labelledby="landing-closing">
                    <p className="pf-eyebrow">08 / The next page</p>
                    <h2 id="landing-closing">
                        Set the next page
                        <br />
                        <em>in type.</em>
                    </h2>
                    <div className="pf-closing-actions">
                        <MarketingCTA label="Start your résumé" />
                        <Link className="pf-text-link" href="/#proof-desk">
                            Inspect the sample
                            <IconArrowRight size={16} aria-hidden="true" />
                        </Link>
                    </div>
                    <p className="pf-closing-note">
                        Guided fields or LaTeX source. Review, tailor, compile. Your words stay
                        yours.
                    </p>
                    <div className="pf-closing-meta" aria-hidden="true">
                        <span>Proof · 01</span>
                        <span>Typeset, not templated</span>
                        <span>Latexy / 2026</span>
                    </div>
                </section>

                <div className="pf-footer-directory">
                    <div className="pf-footer-brand">
                        <Link className="pf-footer-signature" href="/" aria-label="Latexy home">
                            <BrandLogo />
                        </Link>
                        <p>
                            Résumés, applications, and LaTeX documents — from a first draft to a
                            finished PDF.
                        </p>
                    </div>
                    <nav aria-label="Footer navigation" className="pf-footer-links">
                        <div>
                            <h3>Product</h3>
                            <Link href="/platform">Product</Link>
                            <CapabilityGate feature="b04">
                                <Link href="/templates">Templates</Link>
                            </CapabilityGate>
                            {billing && <Link href="/pricing">Pricing</Link>}
                            <Link href="/tracker">Tracker</Link>
                        </div>
                        <div>
                            <h3>Help</h3>
                            <Link href="/resources">Resources</Link>
                            <Link href="/faq">Help &amp; FAQs</Link>
                            <Link href="/login">Sign in</Link>
                        </div>
                        <div>
                            <h3>Company</h3>
                            <Link href="/updates">Product updates</Link>
                            <a href={mailtoHref(SUPPORT_EMAIL)}>Contact us</a>
                            <a className="pf-footer-top" href="#landing-title">
                                Back to top
                                <IconArrowUpRight size={14} aria-hidden="true" />
                            </a>
                        </div>
                    </nav>
                </div>

                <div className="pf-footer-row">
                    <p>© {year} Latexy. All rights reserved.</p>
                    <nav aria-label="Legal navigation">
                        <Link href="/privacy">Privacy</Link>
                        <Link href="/terms">Terms</Link>
                        <Link href="/accessibility">Accessibility</Link>
                        <PrivacyChoicesButton />
                        <a href={mailtoHref(SUPPORT_EMAIL)}>Contact</a>
                    </nav>
                </div>
            </div>
        </footer>
    )
}
