import type { Metadata } from 'next'
import ApplicationSignalClient from './ApplicationSignalClient'

export const metadata: Metadata = {
  title: 'Application signal — Latexy',
  description: 'A self-reported candidate priority signal shared through Latexy.',
  robots: {
    index: false,
    follow: false,
    nocache: true,
    googleBot: {
      index: false,
      follow: false,
    },
  },
  referrer: 'no-referrer',
}

export const dynamic = 'force-dynamic'

export default function ApplicationSignalPage() {
  return <ApplicationSignalClient />
}
