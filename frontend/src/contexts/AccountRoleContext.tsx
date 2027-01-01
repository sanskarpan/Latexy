'use client'

import { createContext, type ReactNode } from 'react'
import { useAccountRoleState, type AccountRoleState } from '@/hooks/useAccountRoleState'

export const AccountRoleContext = createContext<AccountRoleState | null>(null)

/**
 * One shared role snapshot for GlobalHeader, the admin control plane and the
 * legal console. Without this, each consumer mounted its own 30s/focus/interval
 * /me verification loop.
 */
export function AccountRoleProvider({ children }: { children: ReactNode }) {
  const value = useAccountRoleState(true)
  return <AccountRoleContext.Provider value={value}>{children}</AccountRoleContext.Provider>
}
