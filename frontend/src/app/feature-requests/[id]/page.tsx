import type { Metadata } from 'next'
import FeatureRequestDetail from '@/components/FeatureRequestDetail'

export const metadata: Metadata = {
    title: 'Feature Request | Latexy',
    description: 'Read a public Latexy feature request and see its roadmap status.',
    alternates: { canonical: '/feature-requests' },
}

export default async function FeatureRequestDetailPage({
    params,
}: {
    params: Promise<{ id: string }>
}) {
    const { id } = await params
    return <FeatureRequestDetail requestId={id} />
}
