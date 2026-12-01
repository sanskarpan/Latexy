'use client'

import { useCallback, useEffect, useState } from 'react'
import { toast } from 'sonner'
import {
  apiClient,
  type AdminDlqEntry,
  type AdminDlqResponse,
} from '@/lib/api-client'

function formatAge(timestamp: number | null): string {
  if (timestamp == null || !Number.isFinite(timestamp)) return 'unknown'
  const seconds = Math.max(0, Math.round(Date.now() / 1000 - timestamp))
  if (seconds < 60) return `${seconds}s ago`
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes}m ago`
  const hours = Math.round(minutes / 60)
  if (hours < 48) return `${hours}h ago`
  return `${Math.round(hours / 24)}d ago`
}

function entryKey(entry: AdminDlqEntry): string {
  return `${entry.task_name}:${entry.task_id ?? 'unknown'}`
}

export default function AdminDeadLetters({ refreshKey = 0 }: { refreshKey?: number }) {
  const [data, setData] = useState<AdminDlqResponse | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [unavailable, setUnavailable] = useState(false)
  const [busyKey, setBusyKey] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    setUnavailable(false)
    try {
      setData(await apiClient.getAdminOperationsDlq({ limit: 100 }))
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      if (/^HTTP 404\b/.test(message)) {
        setUnavailable(true)
      } else {
        setError(message || 'Dead letters could not be loaded')
      }
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load, refreshKey])

  if (unavailable) return null

  const mutate = async (entry: AdminDlqEntry, action: 'retry' | 'resolve') => {
    const taskId = entry.task_id
    if (!taskId) return
    const verb = action === 'retry' ? 'Re-dispatch' : 'Resolve and remove'
    if (!window.confirm(`${verb} this dead-letter entry?\n\n${entry.task_name}`)) return
    setBusyKey(entryKey(entry))
    setError(null)
    try {
      if (action === 'retry') {
        await apiClient.retryAdminDlqEntry(entry.task_name, taskId)
        toast.success('Dead-letter retry dispatched')
      } else {
        await apiClient.resolveAdminDlqEntry(entry.task_name, taskId)
        toast.success('Dead-letter entry resolved')
      }
      await load()
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err)
      setError(message || `Dead-letter ${action} failed`)
      toast.error(`Dead-letter ${action} failed`)
    } finally {
      setBusyKey(null)
    }
  }

  const retryable = (data?.entries ?? []).filter((entry) => entry.retryable).length

  return (
    <section aria-labelledby="admin-dlq-heading" className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 id="admin-dlq-heading" className="text-sm font-semibold text-fg">
            Dead letters
          </h3>
          <p className="mt-1 text-xs text-fg-3">
            Sanitized task failures that exhausted retries. Content-bearing failures are resolve-only; identifier-only tasks can be re-dispatched.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2 text-[10px] font-semibold uppercase tracking-wider">
          <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-fg-3">
            {data ? `${data.total_entries} entries` : '—'}
          </span>
          <span className="rounded-full border border-line bg-surface-2 px-2.5 py-1 text-fg-3">
            {data ? `${retryable} retryable` : '—'}
          </span>
        </div>
      </div>

      {loading && !data && <p role="status" className="mt-4 text-xs text-fg-3">Loading dead letters…</p>}
      {error && (
        <div role="alert" className="mt-4 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-3 py-2 text-xs text-warn">
          {error}
          {data ? ' Showing the last successful data.' : ''}
        </div>
      )}
      {data && data.entries.length === 0 && !error && (
        <p className="mt-4 rounded-[var(--radius-md)] border border-line bg-surface-2/60 px-3 py-3 text-xs text-fg-3">
          No dead-letter entries. Failed tasks that exhaust retries will appear here for seven days.
        </p>
      )}
      {data && data.entries.length > 0 && (
        <div className="mt-4 overflow-x-auto">
          <table className="w-full min-w-[760px] border-collapse text-sm">
            <thead>
              <tr className="border-b border-line text-[10px] uppercase tracking-wider text-fg-3">
                <th className="px-3 py-2 text-left font-semibold">Task</th>
                <th className="px-3 py-2 text-left font-semibold">Job / task id</th>
                <th className="px-3 py-2 text-left font-semibold">Failure</th>
                <th className="px-3 py-2 text-left font-semibold">Age</th>
                <th className="px-3 py-2 text-right font-semibold">Action</th>
              </tr>
            </thead>
            <tbody>
              {data.entries.map((entry) => {
                const key = entryKey(entry)
                const busy = busyKey === key
                return (
                  <tr key={key} className="border-t border-line align-top">
                    <td className="px-3 py-3">
                      <span className="font-mono text-[11px] text-fg-2">{entry.task_name}</span>
                      <p className="mt-1 text-[10px] text-fg-3">
                        retries {entry.retries ?? '—'} / {entry.max_retries ?? '—'}
                      </p>
                    </td>
                    <td className="px-3 py-3">
                      <span className="block font-mono text-[11px] text-fg-2">{entry.job_id ?? 'no job id'}</span>
                      <span className="mt-1 block font-mono text-[10px] text-fg-3">{entry.task_id ?? 'unknown task id'}</span>
                    </td>
                    <td className="px-3 py-3">
                      <span className="text-[11px] text-fg-2">{entry.exception_type ?? 'task failure'}</span>
                      <p className="mt-1 text-[10px] text-fg-3">{entry.error}</p>
                    </td>
                    <td className="px-3 py-3 text-[11px] text-fg-3">{formatAge(entry.timestamp)}</td>
                    <td className="px-3 py-3">
                      <div className="flex justify-end gap-2">
                        <button
                          type="button"
                          disabled={busy || !entry.retryable || !entry.task_id}
                          title={entry.retryable ? 'Re-dispatch this allowlisted task' : 'Content-bearing entry; resolve only'}
                          onClick={() => void mutate(entry, 'retry')}
                          className="rounded-[var(--radius-md)] border border-line px-2.5 py-1.5 text-[11px] font-medium text-fg-2 hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-40"
                        >
                          {busy ? 'Working…' : 'Retry'}
                        </button>
                        <button
                          type="button"
                          disabled={busy || !entry.task_id}
                          onClick={() => void mutate(entry, 'resolve')}
                          className="rounded-[var(--radius-md)] border border-line px-2.5 py-1.5 text-[11px] font-medium text-fg-2 hover:bg-surface-2 disabled:cursor-not-allowed disabled:opacity-40"
                        >
                          Resolve
                        </button>
                      </div>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
