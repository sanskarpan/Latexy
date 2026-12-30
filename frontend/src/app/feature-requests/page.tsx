import type { Metadata } from 'next'
import FeatureRequestsBoard from '@/components/FeatureRequestsBoard'
import { marketingSocialImage } from '@/lib/marketing-social-image'

const description =
    'Submit feature requests, vote once on the ideas you want most, and follow the public Latexy roadmap.'

export const metadata: Metadata = {
    title: 'Feature Requests and Public Roadmap | Latexy',
    description,
    alternates: { canonical: '/feature-requests' },
    openGraph: {
        title: 'Feature requests and product roadmap | Latexy',
        description,
        url: '/feature-requests',
        type: 'website',
        images: [marketingSocialImage],
    },
    twitter: {
        card: 'summary_large_image',
        title: 'Feature requests and product roadmap | Latexy',
        description,
        images: [marketingSocialImage.url],
    },
}

export default function FeatureRequestsPage() {
    return <FeatureRequestsBoard />
}
