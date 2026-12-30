import type { Metadata } from 'next'
import FeatureRequestsBoard from '@/components/FeatureRequestsBoard'
import { marketingSocialImage } from '@/lib/marketing-social-image'

const description =
    'Vote on the Latexy roadmap and submit product feature requests. One vote per account, plain-text requests.'

export const metadata: Metadata = {
    title: 'Public Roadmap and Feature Voting | Latexy',
    description,
    alternates: { canonical: '/roadmap' },
    openGraph: {
        title: 'Public roadmap and feature voting | Latexy',
        description,
        url: '/roadmap',
        type: 'website',
        images: [marketingSocialImage],
    },
    twitter: {
        card: 'summary_large_image',
        title: 'Public roadmap and feature voting | Latexy',
        description,
        images: [marketingSocialImage.url],
    },
}

export default function RoadmapPage() {
    return <FeatureRequestsBoard />
}
