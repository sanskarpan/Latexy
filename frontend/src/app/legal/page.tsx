'use client'

import { useAccountRole } from '@/hooks/useAccountRole'
import LegalConsole from '@/components/legal/LegalConsole'

export default function LegalPage() {
  const { role, loading, error, refresh } = useAccountRole()

  if (loading) {
    return (
      <div role="status" className="flex min-h-[60vh] items-center justify-center text-sm text-fg-3">
        Checking legal access…
      </div>
    )
  }
  if (error) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 px-4 text-center">
        <p role="alert" className="text-sm text-err">
          {error}
        </p>
        <button
          type="button"
          onClick={refresh}
          className="rounded-md border border-line px-4 py-2 text-sm text-fg"
        >
          Retry
        </button>
      </div>
    )
  }
  if (role !== 'legal') {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-3 px-4 text-center">
        <p className="text-lg font-semibold text-fg-2">Not authorized</p>
        <p className="max-w-md text-sm text-fg-3">
          Legal cases, holds and case exports require a verified account with the legal role.
          Admin and support accounts cannot access this console.
        </p>
      </div>
    )
  }
  return <LegalConsole />
}
