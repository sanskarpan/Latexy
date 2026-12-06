'use client'

import Link from 'next/link'
import { BrandLogo } from '@/components/brand/BrandLogo'
import ModeToggle from '@/components/theme/ModeToggle'
import ContrastToggle from '@/components/theme/ContrastToggle'
import CapabilityGate from '@/components/CapabilityGate'
import { useFeatureFlags } from '@/contexts/FeatureFlagsContext'
import type { ReactNode, RefObject } from 'react'
import { proofFonts } from './proof-fonts'
import { MarketingCTA } from './MarketingCTA'

export default function LandingHeader({
    ready = true,
    signedIn,
    menuOpen,
    menuTriggerRef,
    menuLabel,
    menuText,
    onMenuToggle,
    mobileNavigation,
}: {
    ready?: boolean
    signedIn: boolean
    menuOpen: boolean
    menuTriggerRef: RefObject<HTMLButtonElement>
    menuLabel: string
    menuText: string
    onMenuToggle: () => void
    mobileNavigation: ReactNode
}) {
    const { billing } = useFeatureFlags()
    return (
        <header className={`pf-header ${proofFonts}`}>
            <Link className="pf-brand" href="/" aria-label="Latexy home">
                <BrandLogo small />
            </Link>
            <nav aria-label="Main navigation" className="pf-nav">
                <Link href="/platform">Product</Link>
                <CapabilityGate feature="b04">
                    <Link href="/templates">Templates</Link>
                </CapabilityGate>
                <Link href="/resources">Resources</Link>
                {billing && <Link href="/pricing">Pricing</Link>}
            </nav>
            <div className="pf-header-actions">
                <ContrastToggle className="pf-header-control pf-contrast-control" />
                <ModeToggle className="pf-header-control" />
                <Link className="pf-header-link" href={signedIn ? '/dashboard' : '/login'}>
                    {signedIn ? 'Dashboard' : 'Sign in'}
                </Link>
                <div className="pf-header-cta">
                    <MarketingCTA label="Start free" />
                </div>
                <button
                    ref={menuTriggerRef}
                    type="button"
                    disabled={!ready}
                    className="pf-menu-trigger"
                    aria-label={menuLabel}
                    aria-expanded={menuOpen}
                    aria-controls="landing-navigation"
                    onClick={onMenuToggle}
                >
                    <span className="pf-menu-icon" aria-hidden="true">
                        <i />
                        <i />
                    </span>
                    <span>{menuText}</span>
                </button>
            </div>
            <div className="pf-mobile-nav">{mobileNavigation}</div>
        </header>
    )
}
