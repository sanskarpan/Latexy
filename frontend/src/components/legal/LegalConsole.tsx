'use client'

import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  CircleAlert,
  Download,
  FileText,
  Gavel,
  KeyRound,
  Loader2,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
} from 'lucide-react'
import {
  apiClient,
  type LegalCase,
  type LegalCaseDetail,
  type LegalCaseExport,
  type LegalCaseExportIssueResponse,
  type LegalScopeType,
} from '@/lib/api-client'

function formatTimestamp(value: string | null): string {
  if (!value) return '—'
  const parsed = new Date(value)
  return Number.isNaN(parsed.getTime()) ? '—' : parsed.toLocaleString()
}

function shortId(value: string): string {
  return value.length > 12 ? `${value.slice(0, 8)}…${value.slice(-4)}` : value
}

function exportTone(status: LegalCaseExport['status']): string {
  if (status === 'ready') return 'bg-accent-soft text-accent-strong ring-accent/20'
  if (status === 'downloaded') return 'bg-ok/10 text-ok ring-ok/20'
  if (status === 'failed' || status === 'revoked' || status === 'expired') {
    return 'bg-err/10 text-err ring-err/20'
  }
  return 'bg-surface-2 text-fg-3 ring-line'
}

function CustodyTimeline({ detail }: { detail: LegalCaseDetail }) {
  const entries = useMemo(() => {
    const rows: Array<{ at: string | null; label: string; detail: string }> = []
    rows.push({ at: detail.created_at, label: 'Case created', detail: detail.case_number })
    for (const hold of detail.holds) {
      rows.push({
        at: hold.placed_at,
        label: `Hold placed (${hold.scope_type})`,
        detail: `${hold.scope_id} — ${hold.reason}`,
      })
      if (!hold.active && hold.released_at) {
        rows.push({
          at: hold.released_at,
          label: `Hold released (${hold.scope_type})`,
          detail: hold.release_reason || hold.scope_id,
        })
      }
    }
    for (const item of detail.exports) {
      rows.push({
        at: item.created_at,
        label: `Export issued (${item.status})`,
        detail: `${shortId(item.id)} — ${item.reason}`,
      })
      if (item.downloaded_at) {
        rows.push({
          at: item.downloaded_at,
          label: 'Export downloaded once',
          detail: `${shortId(item.id)} — bundle ${item.bundle_sha256?.slice(0, 12) ?? 'unrecorded'}…`,
        })
      }
      if (item.revoked_at) {
        rows.push({
          at: item.revoked_at,
          label: 'Export revoked',
          detail: item.revoke_reason || shortId(item.id),
        })
      }
    }
    return rows
      .filter((row) => row.at)
      .sort((a, b) => String(a.at).localeCompare(String(b.at)))
  }, [detail])

  if (entries.length === 0) {
    return <p className="text-xs text-fg-3">No custody events yet.</p>
  }
  return (
    <ol className="space-y-2">
      {entries.map((entry, index) => (
        <li
          key={`${entry.label}-${entry.at}-${index}`}
          className="rounded-[var(--radius-md)] border border-line bg-surface-2/50 px-3 py-2 text-xs"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="font-medium text-fg-2">{entry.label}</span>
            <span className="text-[10px] text-fg-3">{formatTimestamp(entry.at)}</span>
          </div>
          <p className="mt-0.5 break-all text-[11px] text-fg-3">{entry.detail}</p>
        </li>
      ))}
    </ol>
  )
}

export default function LegalConsole() {
  const [cases, setCases] = useState<LegalCase[]>([])
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<LegalCaseDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [detailLoading, setDetailLoading] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [caseNumber, setCaseNumber] = useState('')
  const [caseTitle, setCaseTitle] = useState('')
  const [caseDescription, setCaseDescription] = useState('')
  const [scopeType, setScopeType] = useState<LegalScopeType>('user')
  const [scopeId, setScopeId] = useState('')
  const [holdReason, setHoldReason] = useState('')
  const [releaseReasons, setReleaseReasons] = useState<Record<string, string>>({})
  const [exportReason, setExportReason] = useState('')
  const [issued, setIssued] = useState<
    (LegalCaseExportIssueResponse & { exportId: string }) | null
  >(null)
  const [downloadTokens, setDownloadTokens] = useState<Record<string, string>>({})
  const [revokeReasons, setRevokeReasons] = useState<Record<string, string>>({})
  const [downloadMeta, setDownloadMeta] = useState<
    Record<string, { payloadSha256: string | null; bundleSha256: string | null }>
  >({})

  const loadCases = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const data = await apiClient.listLegalCases({ limit: 100 })
      setCases(data.items)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load legal cases')
    } finally {
      setLoading(false)
    }
  }, [])

  const loadDetail = useCallback(async (caseId: string) => {
    setDetailLoading(true)
    setError(null)
    try {
      const data = await apiClient.getLegalCase(caseId)
      setDetail(data)
    } catch (err) {
      setDetail(null)
      setError(err instanceof Error ? err.message : 'Could not load the legal case')
    } finally {
      setDetailLoading(false)
    }
  }, [])

  useEffect(() => {
    void loadCases()
  }, [loadCases])

  useEffect(() => {
    if (selectedId) void loadDetail(selectedId)
  }, [selectedId, loadDetail])

  const runAction = async (action: string, fn: () => Promise<unknown>, success: string) => {
    setBusy(action)
    setError(null)
    setNotice(null)
    try {
      await fn()
      setNotice(success)
      if (selectedId) await loadDetail(selectedId)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Action failed')
    } finally {
      setBusy(null)
    }
  }

  const createCase = async () => {
    if (!caseNumber.trim() || !caseTitle.trim()) {
      setError('Case number and title are required')
      return
    }
    setBusy('create-case')
    setError(null)
    setNotice(null)
    try {
      const created = await apiClient.createLegalCase({
        case_number: caseNumber.trim(),
        title: caseTitle.trim(),
        description: caseDescription.trim() || null,
      })
      setCaseNumber('')
      setCaseTitle('')
      setCaseDescription('')
      setNotice(`Legal case ${created.case_number} created.`)
      await loadCases()
      setSelectedId(created.id)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not create the legal case')
    } finally {
      setBusy(null)
    }
  }

  const placeHold = async () => {
    if (!selectedId || !scopeId.trim() || holdReason.trim().length < 5) {
      setError('A scope id and a reason of at least 5 characters are required')
      return
    }
    await runAction(
      'place-hold',
      () =>
        apiClient.placeLegalHold(selectedId, {
          scope_type: scopeType,
          scope_id: scopeId.trim(),
          reason: holdReason.trim(),
        }),
      'Legal hold placed. Deletion, retention and self-service deletes are now blocked for the owner.',
    )
    setScopeId('')
    setHoldReason('')
  }

  const releaseHold = async (holdId: string) => {
    const reason = (releaseReasons[holdId] || '').trim()
    if (reason.length < 5) {
      setError('A release reason of at least 5 characters is required')
      return
    }
    await runAction(
      `release-hold:${holdId}`,
      () => apiClient.releaseLegalHold(holdId, reason),
      'Legal hold released. The released record is immutable and remains in custody history.',
    )
    setReleaseReasons((previous) => ({ ...previous, [holdId]: '' }))
  }

  const issueExport = async () => {
    if (!selectedId || exportReason.trim().length < 5) {
      setError('An export reason of at least 5 characters is required')
      return
    }
    setBusy('issue-export')
    setError(null)
    setNotice(null)
    try {
      const result = await apiClient.createLegalCaseExport(selectedId, exportReason.trim())
      setIssued({ ...result, exportId: result.export.id })
      setDownloadTokens((previous) => ({
        ...previous,
        [result.export.id]: result.download_token,
      }))
      setExportReason('')
      setNotice(
        `Export issued. Copy the one-time token now — it is shown once and only its hash is stored.`,
      )
      await loadDetail(selectedId)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not issue the export')
    } finally {
      setBusy(null)
    }
  }

  const revokeExport = async (exportId: string) => {
    const reason = (revokeReasons[exportId] || '').trim()
    if (reason.length < 5) {
      setError('A revocation reason of at least 5 characters is required')
      return
    }
    await runAction(
      `revoke:${exportId}`,
      () => apiClient.revokeLegalCaseExport(exportId, reason),
      'Export revoked. Its token can no longer be used.',
    )
    setDownloadTokens((previous) => ({ ...previous, [exportId]: '' }))
  }

  const downloadExport = async (exportId: string) => {
    const token = (downloadTokens[exportId] || '').trim()
    if (!token) {
      setError('Paste or keep the one-time export token to download')
      return
    }
    setBusy(`download:${exportId}`)
    setError(null)
    setNotice(null)
    try {
      const result = await apiClient.downloadLegalCaseExport(exportId, token)
      setDownloadMeta((previous) => ({
        ...previous,
        [exportId]: {
          payloadSha256: result.payloadSha256,
          bundleSha256: result.bundleSha256,
        },
      }))
      // The token is single-use; clear it from component state immediately.
      setDownloadTokens((previous) => ({ ...previous, [exportId]: '' }))
      setIssued((previous) => (previous?.exportId === exportId ? null : previous))
      const url = URL.createObjectURL(result.blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `legal-case-export-${exportId}.json`
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      URL.revokeObjectURL(url)
      setNotice('Export downloaded once. The token is now consumed and cannot be reused.')
      if (selectedId) await loadDetail(selectedId)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Export download failed')
    } finally {
      setBusy(null)
    }
  }

  const activeHolds = detail?.active_holds ?? []

  return (
    <div className="mx-auto max-w-6xl space-y-6 px-4 py-10">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Counsel console</p>
          <h1 className="mt-1 text-xl font-semibold text-fg">Legal cases, holds & exports</h1>
          <p className="mt-1 max-w-3xl text-xs leading-relaxed text-fg-3">
            Verified legal accounts only. Case metadata is immutable; holds freeze the subject
            owner across deletion, retention cleanup and self-service deletes. Exports are
            single-use, short-lived and built on demand; only token hashes and bundle hashes are
            stored, never raw tokens or bundle bytes.
          </p>
        </div>
        <button
          type="button"
          onClick={() => {
            void loadCases()
            if (selectedId) void loadDetail(selectedId)
          }}
          disabled={loading}
          className="inline-flex items-center gap-2 rounded-[var(--radius-md)] border border-line px-3 py-2 text-xs font-semibold text-fg-2 hover:bg-surface-2 disabled:opacity-60"
        >
          {loading ? <Loader2 size={13} className="animate-spin" /> : <RefreshCw size={13} />}
          Refresh
        </button>
      </div>

      {error && (
        <p
          role="alert"
          className="flex items-start gap-2 rounded-[var(--radius-md)] bg-err/10 px-3 py-2 text-xs text-err ring-1 ring-err/20"
        >
          <CircleAlert size={14} className="mt-0.5 shrink-0" />
          {error}
        </p>
      )}
      {notice && (
        <p className="rounded-[var(--radius-md)] bg-ok/10 px-3 py-2 text-xs text-ok ring-1 ring-ok/20">
          {notice}
        </p>
      )}

      <div className="grid gap-4 lg:grid-cols-[1fr_1.4fr]">
        <div className="space-y-4">
          <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
            <h2 className="text-sm font-semibold text-fg">Create case</h2>
            <p className="mt-1 text-xs text-fg-3">
              Case numbers are unique; created metadata cannot be edited or deleted.
            </p>
            <div className="mt-3 space-y-2">
              <input
                value={caseNumber}
                onChange={(event) => setCaseNumber(event.target.value)}
                placeholder="Case number (e.g. LIT-2026-014)"
                maxLength={64}
                className="w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-xs text-fg outline-none focus:border-accent"
              />
              <input
                value={caseTitle}
                onChange={(event) => setCaseTitle(event.target.value)}
                placeholder="Title"
                maxLength={200}
                className="w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-xs text-fg outline-none focus:border-accent"
              />
              <textarea
                value={caseDescription}
                onChange={(event) => setCaseDescription(event.target.value)}
                placeholder="Description (optional, counsel reference only)"
                rows={2}
                maxLength={4000}
                className="w-full rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-xs text-fg outline-none focus:border-accent"
              />
              <button
                type="button"
                onClick={() => void createCase()}
                disabled={busy !== null}
                className="inline-flex items-center gap-2 rounded-[var(--radius-md)] bg-accent px-3 py-2 text-xs font-semibold text-accent-fg disabled:opacity-60"
              >
                <FileText size={13} /> Create case
              </button>
            </div>
          </section>

          <section className="overflow-hidden rounded-[var(--radius-lg)] border border-line bg-surface">
            <div className="border-b border-line px-4 py-3">
              <h2 className="text-sm font-semibold text-fg">Cases</h2>
              <p className="text-[11px] text-fg-3">{cases.length} case(s)</p>
            </div>
            <ul className="max-h-[420px] divide-y divide-line overflow-auto">
              {cases.map((item) => (
                <li key={item.id}>
                  <button
                    type="button"
                    onClick={() => setSelectedId(item.id)}
                    className={`w-full px-4 py-3 text-left text-xs hover:bg-surface-2 ${
                      selectedId === item.id ? 'bg-surface-2' : ''
                    }`}
                  >
                    <p className="font-semibold text-fg">{item.case_number}</p>
                    <p className="text-fg-2">{item.title}</p>
                    <p className="mt-0.5 text-[10px] text-fg-3">
                      {shortId(item.id)} · {formatTimestamp(item.created_at)}
                    </p>
                  </button>
                </li>
              ))}
              {!cases.length && !loading && (
                <li className="px-4 py-6 text-center text-xs text-fg-3">No legal cases yet.</li>
              )}
            </ul>
          </section>
        </div>

        <div className="space-y-4">
          {!selectedId && (
            <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-6 text-xs text-fg-3">
              Select a case to manage scoped holds, issue single-use exports and review custody.
            </div>
          )}
          {selectedId && detailLoading && !detail && (
            <div className="rounded-[var(--radius-lg)] border border-line bg-surface p-6 text-xs text-fg-3">
              Loading case…
            </div>
          )}
          {detail && (
            <>
              <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <h2 className="text-base font-semibold text-fg">{detail.case_number}</h2>
                    <p className="text-sm text-fg-2">{detail.title}</p>
                    {detail.description && (
                      <p className="mt-1 text-xs text-fg-3">{detail.description}</p>
                    )}
                    <p className="mt-1 font-mono text-[10px] text-fg-3">
                      {detail.id} · created {formatTimestamp(detail.created_at)}
                    </p>
                  </div>
                  <span className="inline-flex items-center gap-1 rounded-full border border-line bg-surface-2 px-2 py-0.5 text-[10px] text-fg-3">
                    <ShieldCheck size={11} /> Immutable metadata
                  </span>
                </div>
              </section>

              <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                <div className="flex items-center gap-2">
                  <ShieldAlert size={14} className="text-err" />
                  <h3 className="text-sm font-semibold text-fg">Scoped holds</h3>
                </div>
                <p className="mt-1 text-xs text-fg-3">
                  One active hold per case/scope; multiple cases may hold the same scope. Holds
                  protect the resolved owner account until released.
                </p>
                <div className="mt-3 grid gap-2 sm:grid-cols-[120px_1fr]">
                  <select
                    value={scopeType}
                    onChange={(event) => setScopeType(event.target.value as LegalScopeType)}
                    aria-label="Hold scope type"
                    className="rounded-[var(--radius-md)] border border-line bg-bg px-2 py-2 text-xs text-fg"
                  >
                    <option value="user">User</option>
                    <option value="resume">Resume</option>
                    <option value="payment">Payment</option>
                  </select>
                  <input
                    value={scopeId}
                    onChange={(event) => setScopeId(event.target.value)}
                    placeholder="Scope UUID (user, resume or payment id)"
                    className="rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 font-mono text-xs text-fg outline-none focus:border-accent"
                  />
                </div>
                <div className="mt-2 flex flex-wrap gap-2">
                  <input
                    value={holdReason}
                    onChange={(event) => setHoldReason(event.target.value)}
                    placeholder="Hold reason (litigation, investigation…)"
                    className="min-w-[220px] flex-1 rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-xs text-fg outline-none focus:border-accent"
                  />
                  <button
                    type="button"
                    onClick={() => void placeHold()}
                    disabled={busy !== null}
                    className="rounded-[var(--radius-md)] bg-err px-3 py-2 text-xs font-semibold text-err-fg disabled:opacity-60"
                  >
                    Place hold
                  </button>
                </div>

                <div className="mt-4 space-y-2">
                  {detail.holds.length === 0 && (
                    <p className="text-xs text-fg-3">No holds on this case yet.</p>
                  )}
                  {detail.holds.map((hold) => (
                    <div
                      key={hold.id}
                      className="rounded-[var(--radius-md)] border border-line bg-surface-2/60 p-3 text-xs"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div className="min-w-0">
                          <p className="font-semibold text-fg">
                            {hold.scope_type} · {hold.scope_id}
                          </p>
                          <p className="text-fg-3">
                            owner {hold.user_email_masked || hold.user_id}
                          </p>
                          <p className="mt-1 text-fg-2">{hold.reason}</p>
                          <p className="text-[10px] text-fg-3">
                            placed {formatTimestamp(hold.placed_at)} by {hold.placed_email || hold.placed_by}
                            {!hold.active && hold.released_at
                              ? ` · released ${formatTimestamp(hold.released_at)} — ${hold.release_reason || ''}`
                              : ''}
                          </p>
                        </div>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ring-1 ${
                            hold.active
                              ? 'bg-err/10 text-err ring-err/20'
                              : 'bg-surface-2 text-fg-3 ring-line'
                          }`}
                        >
                          {hold.active ? 'ACTIVE' : 'RELEASED'}
                        </span>
                      </div>
                      {hold.active && (
                        <div className="mt-2 flex flex-wrap gap-2">
                          <input
                            value={releaseReasons[hold.id] || ''}
                            onChange={(event) =>
                              setReleaseReasons((previous) => ({
                                ...previous,
                                [hold.id]: event.target.value,
                              }))
                            }
                            placeholder="Release reason"
                            className="min-w-[180px] flex-1 rounded-[var(--radius-md)] border border-line bg-bg px-2 py-1 text-[11px] text-fg outline-none focus:border-accent"
                          />
                          <button
                            type="button"
                            onClick={() => void releaseHold(hold.id)}
                            disabled={busy !== null}
                            className="inline-flex items-center gap-1 rounded-[var(--radius-md)] border border-line px-2 py-1 text-[11px] font-semibold text-fg-2 hover:bg-surface disabled:opacity-60"
                          >
                            <Gavel size={12} /> Release
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </section>

              <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                <h3 className="text-sm font-semibold text-fg">Case exports</h3>
                <p className="mt-1 text-xs text-fg-3">
                  Requires at least one active hold. Exports are limited to 25 scopes, capped per
                  collection, expire after the configured TTL and download once with the token in
                  the <span className="font-mono">X-Legal-Export-Token</span> header.
                </p>
                <div className="mt-3 flex flex-wrap gap-2">
                  <input
                    value={exportReason}
                    onChange={(event) => setExportReason(event.target.value)}
                    placeholder="Export reason / legal basis"
                    className="min-w-[220px] flex-1 rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2 text-xs text-fg outline-none focus:border-accent"
                  />
                  <button
                    type="button"
                    onClick={() => void issueExport()}
                    disabled={busy !== null || activeHolds.length === 0}
                    className="inline-flex items-center gap-2 rounded-[var(--radius-md)] bg-accent px-3 py-2 text-xs font-semibold text-accent-fg disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <KeyRound size={13} /> Issue export
                  </button>
                </div>
                {activeHolds.length === 0 && (
                  <p className="mt-2 text-[11px] text-warn">
                    Place at least one active hold before issuing an export.
                  </p>
                )}

                {issued && (
                  <div className="mt-3 space-y-1 rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 p-3 text-xs text-warn">
                    <p className="font-semibold">One-time download token (shown once)</p>
                    <p className="break-all font-mono text-[11px]">{issued.download_token}</p>
                    <p className="text-[10px]">
                      Header: <span className="font-mono">{issued.download_token_header}</span> ·
                      expires {formatTimestamp(issued.expires_at)} · export {shortId(issued.exportId)}
                    </p>
                    <p className="text-[10px]">
                      Only a SHA-256 hash is stored. The bundle is assembled on demand and is not
                      stored at rest.
                    </p>
                  </div>
                )}

                <div className="mt-4 space-y-3">
                  {detail.exports.length === 0 && (
                    <p className="text-xs text-fg-3">No exports issued for this case.</p>
                  )}
                  {detail.exports.map((item) => (
                    <div
                      key={item.id}
                      className="rounded-[var(--radius-md)] border border-line bg-surface-2/60 p-3 text-xs"
                    >
                      <div className="flex flex-wrap items-start justify-between gap-2">
                        <div>
                          <p className="font-mono text-[10px] text-fg-3">{item.id}</p>
                          <p className="text-fg-2">{item.reason}</p>
                          <p className="text-[10px] text-fg-3">
                            issued {formatTimestamp(item.created_at)} · expires{' '}
                            {formatTimestamp(item.expires_at)} · scopes {item.scope_snapshot.length}
                          </p>
                          {item.payload_sha256 && (
                            <p className="mt-1 break-all font-mono text-[10px] text-fg-3">
                              payload {item.payload_sha256}
                            </p>
                          )}
                          {item.bundle_sha256 && (
                            <p className="break-all font-mono text-[10px] text-fg-3">
                              bundle {item.bundle_sha256}
                            </p>
                          )}
                          {downloadMeta[item.id] && (
                            <p className="mt-1 text-[10px] text-ok">
                              downloaded · payload {downloadMeta[item.id].payloadSha256?.slice(0, 16) ?? '—'}… ·
                              bundle {downloadMeta[item.id].bundleSha256?.slice(0, 16) ?? '—'}…
                            </p>
                          )}
                          {item.failure_code && (
                            <p className="mt-1 text-[10px] text-err">
                              failure: {item.failure_code}
                            </p>
                          )}
                        </div>
                        <span
                          className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ring-1 ${exportTone(item.status)}`}
                        >
                          {item.status}
                        </span>
                      </div>

                      {item.status === 'ready' && (
                        <div className="mt-2 flex flex-wrap gap-2">
                          <input
                            value={downloadTokens[item.id] || ''}
                            onChange={(event) =>
                              setDownloadTokens((previous) => ({
                                ...previous,
                                [item.id]: event.target.value,
                              }))
                            }
                            placeholder="X-Legal-Export-Token (one-time)"
                            aria-label={`Download token for export ${item.id}`}
                            className="min-w-[220px] flex-1 rounded-[var(--radius-md)] border border-line bg-bg px-2 py-1 font-mono text-[11px] text-fg outline-none focus:border-accent"
                          />
                          <button
                            type="button"
                            onClick={() => void downloadExport(item.id)}
                            disabled={busy !== null}
                            className="inline-flex items-center gap-1 rounded-[var(--radius-md)] bg-accent px-2 py-1 text-[11px] font-semibold text-accent-fg disabled:opacity-60"
                          >
                            <Download size={12} /> Download once
                          </button>
                          <input
                            value={revokeReasons[item.id] || ''}
                            onChange={(event) =>
                              setRevokeReasons((previous) => ({
                                ...previous,
                                [item.id]: event.target.value,
                              }))
                            }
                            placeholder="Revoke reason"
                            className="w-40 rounded-[var(--radius-md)] border border-line bg-bg px-2 py-1 text-[11px] text-fg outline-none focus:border-accent"
                          />
                          <button
                            type="button"
                            onClick={() => void revokeExport(item.id)}
                            disabled={busy !== null}
                            className="rounded-[var(--radius-md)] border border-err/40 px-2 py-1 text-[11px] font-semibold text-err disabled:opacity-60"
                          >
                            Revoke
                          </button>
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </section>

              <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-4">
                <h3 className="text-sm font-semibold text-fg">Chain of custody</h3>
                <p className="mt-1 text-xs text-fg-3">
                  Hold placements/releases and export issuance, download and revocation events.
                  The downloaded bundle also embeds the append-only legal audit trail.
                </p>
                <div className="mt-3">
                  <CustodyTimeline detail={detail} />
                </div>
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  )
}
