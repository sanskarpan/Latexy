'use client'

import { useContext } from 'react'
import { AccountRoleContext } from '@/contexts/AccountRoleContext'
import { useAccountRoleState, type AccountRoleState } from '@/hooks/useAccountRoleState'

export type { AccountRoleState }

/**
 * Consume the shared provider snapshot when one is present, otherwise fall
 * back to an isolated instance (kept hook-order stable by disabling the
 * fallback instance while the provider is authoritative).
 */
export function useAccountRole(): AccountRoleState {
  const shared = useContext(AccountRoleContext)
  const standalone = useAccountRoleState(shared === null)
  return shared ?? standalone
}
