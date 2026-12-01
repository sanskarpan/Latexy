'use client'

import { useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { Users, Plus, Loader2, Building2, Trash2 } from 'lucide-react'
import { toast } from 'sonner'
import { apiClient, type WorkspaceResponse } from '@/lib/api-client'
import { useRequireAuth } from '@/hooks/useRequireAuth'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import LoadingSpinner from '@/components/LoadingSpinner'
import SessionLoadError from '@/components/SessionLoadError'

export default function WorkspacesPage() {
  const { session, isPending: sessionLoading, error: sessionError } = useRequireAuth()
  const { can } = useEntitlements()
  const canCreate = can('f08')
  const canCreateRef = useRef(canCreate)
  canCreateRef.current = canCreate
  const [workspaces, setWorkspaces] = useState<WorkspaceResponse[]>([])
  const [loading, setLoading] = useState(true)
  const [creating, setCreating] = useState(false)
  const [newName, setNewName] = useState('')
  const [showCreate, setShowCreate] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [reloadNonce, setReloadNonce] = useState(0)

  useEffect(() => {
    if (!session?.user) {
      setLoading(false)
      return
    }
    setLoading(true)
    setLoadError(null)
    apiClient
      .listWorkspaces()
      .then(setWorkspaces)
      .catch((error) => {
        setLoadError(error instanceof Error ? error.message : 'Failed to load workspaces')
        toast.error('Failed to load workspaces')
      })
      .finally(() => setLoading(false))
  }, [session, reloadNonce])

  async function handleCreate() {
    if (!canCreateRef.current) return
    const name = newName.trim()
    if (!name) return
    setCreating(true)
    try {
      const ws = await apiClient.createWorkspace(name)
      setWorkspaces((prev) => [ws, ...prev])
      setNewName('')
      setShowCreate(false)
      toast.success(`Workspace "${ws.name}" created`)
    } catch {
      toast.error('Failed to create workspace')
    } finally {
      setCreating(false)
    }
  }

  async function handleDelete(ws: WorkspaceResponse) {
    if (!confirm(`Delete workspace "${ws.name}"? This cannot be undone.`)) return
    try {
      await apiClient.deleteWorkspace(ws.id)
      setWorkspaces((prev) => prev.filter((w) => w.id !== ws.id))
      toast.success('Workspace deleted')
    } catch {
      toast.error('Failed to delete workspace')
    }
  }

  if (sessionLoading || loading) return <LoadingSpinner />
  if (sessionError && !session) return <SessionLoadError area="Team workspaces" />
  if (!session?.user) return null

  const userId = session.user.id

  return (
    <div className="min-h-screen bg-bg text-fg p-6 max-w-4xl mx-auto">
      {/* Header */}
      <div className="flex items-center justify-between mb-8">
        <div className="flex items-center gap-3">
          <Building2 className="h-6 w-6 text-accent-strong" />
          <h1 className="text-2xl font-semibold">Team Workspaces</h1>
        </div>
        <div className="flex items-center gap-2">
          <Link
            href="/admin/tenant"
            className="rounded-[var(--radius-md)] border border-line px-4 py-2 text-sm text-fg-2 transition hover:bg-surface-2 hover:text-fg"
          >
            Tenant administration
          </Link>
          {canCreate && <button
            onClick={() => setShowCreate(true)}
            className="flex items-center gap-2 px-4 py-2 bg-accent hover:brightness-110 text-accent-fg rounded-[var(--radius-md)] text-sm font-medium transition-colors"
          >
            <Plus className="h-4 w-4" />
            New Workspace
          </button>}
        </div>
      </div>

      {loadError && (
        <div role="alert" className="mb-6 rounded-[var(--radius-lg)] border border-err/20 bg-err/[0.07] p-5 text-center">
          <p className="text-sm font-semibold text-err">Team workspaces could not be loaded</p>
          <p className="mt-1 text-xs text-fg-2">{loadError}</p>
          <button
            type="button"
            onClick={() => setReloadNonce((value) => value + 1)}
            className="mt-4 rounded-[var(--radius-md)] border border-err/30 px-4 py-2 text-xs font-semibold text-err transition hover:bg-err/10"
          >
            Retry
          </button>
        </div>
      )}

      {/* Create form */}
      {canCreate && showCreate && (
        <div className="mb-6 p-4 bg-surface border border-line rounded-[var(--radius-lg)]">
          <p className="text-sm font-medium text-fg-2 mb-3">Workspace name</p>
          <div className="flex gap-3">
            <input
              autoFocus
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && handleCreate()}
              placeholder="e.g. Engineering Team"
              className="flex-1 bg-surface-2 border border-line-2 rounded-[var(--radius-md)] px-3 py-2 text-sm focus:outline-none focus:border-accent"
            />
            <button
              onClick={handleCreate}
              disabled={creating || !newName.trim()}
              className="px-4 py-2 bg-accent hover:brightness-110 text-accent-fg disabled:opacity-50 rounded-[var(--radius-md)] text-sm font-medium transition-colors"
            >
              {creating ? <Loader2 className="h-4 w-4 animate-spin" /> : 'Create'}
            </button>
            <button
              onClick={() => { setShowCreate(false); setNewName('') }}
              className="px-3 py-2 text-fg-2 hover:text-fg text-sm transition-colors"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Workspace grid */}
      {loadError && workspaces.length === 0 ? null : workspaces.length === 0 ? (
        <div className="text-center py-20 text-fg-3">
          <Building2 className="h-12 w-12 mx-auto mb-4 opacity-30" />
          <p className="text-lg mb-1">No workspaces yet</p>
          {canCreate && <p className="text-sm">Create a workspace to collaborate with your team.</p>}
        </div>
      ) : (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          {workspaces.map((ws) => (
            <div
              key={ws.id}
              className="group relative bg-surface border border-line hover:border-line-2 rounded-[var(--radius-lg)] p-5 transition-colors"
            >
              <Link href={`/workspaces/${ws.id}`} className="block">
                <div className="flex items-start justify-between mb-3">
                  <div className="flex items-center gap-3">
                    <div className="h-9 w-9 rounded-[var(--radius-md)] bg-accent-soft flex items-center justify-center">
                      <Building2 className="h-4 w-4 text-accent-strong" />
                    </div>
                    <div>
                      <p className="font-medium text-fg">{ws.name}</p>
                      <p className="text-xs text-fg-3 capitalize">{ws.plan_id} plan</p>
                    </div>
                  </div>
                </div>

                <div className="flex gap-4 text-sm text-fg-2">
                  <span className="flex items-center gap-1">
                    <Users className="h-3.5 w-3.5" />
                    {ws.member_count}/{ws.max_members} members
                  </span>
                  <span>{ws.resume_count} resumes</span>
                </div>
              </Link>

              {/* Delete button — only for owner */}
              {ws.owner_id === userId && (
                <button
                  onClick={(e) => { e.preventDefault(); handleDelete(ws) }}
                  className="absolute top-3 right-3 p-1.5 opacity-0 group-hover:opacity-100 text-fg-3 hover:text-err transition-all"
                  title="Delete workspace"
                >
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
