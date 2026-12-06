'use client'

import Link from 'next/link'
import { ArrowRight } from 'lucide-react'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import { useSession } from '@/lib/auth-client'

/**
 * Marketing conversion must not depend on an optional entitlement check.
 *
 * The destination page owns the final gate. If the check is loading or failed,
 * keep the primary CTA visible and send the visitor to the normal studio
 * entry instead of replacing the button with a technical status message.
 */
export function MarketingCTA({
    label = 'Build my résumé',
    href = '/try?mode=visual',
}: {
    label?: string
    href?: string
}) {
    const { can, loading, error } = useEntitlements()
    const { data: session } = useSession()

    const verified = !loading && !error
    const canEdit =
        verified && (Boolean(session?.user?.id) || can('a09')) && can('c01')
    const visualAllowed = canEdit && can('b10')
    const sourceOnly = canEdit && !visualAllowed
    const destination = sourceOnly ? '/try?mode=source' : href
    const ctaLabel = sourceOnly ? 'Open the source editor' : label

    return (
        <Link
            href={destination}
            data-marketing-action="primary"
            className="inline-flex min-h-12 items-center justify-center gap-3 rounded-[var(--radius-md)] bg-accent px-6 py-3 font-semibold text-accent-fg shadow-[var(--shadow-1)] transition hover:brightness-110 focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg motion-reduce:transition-none"
        >
            {ctaLabel}
            <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </Link>
    )
}
