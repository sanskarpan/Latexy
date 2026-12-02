'use client'

import { useEffect, useRef, useState } from 'react'
import { apiClient, type AccountPreferenceRequestContext } from '@/lib/api-client'
import type { PdfImportReceipt } from '@/lib/pdf-import-types'
import { sha256Bytes } from '@/hooks/useArtifactPreview'
import PDFPreview from '@/components/PDFPreview'
import EngineCapabilityNotice from '@/components/EngineCapabilityNotice'
import { useEngineCapability } from '@/hooks/useEngineCapability'
import { useEntitlements } from '@/contexts/EntitlementsContext'
import {
  ACTION_TIMEOUTS,
  startActionTimeout,
  startElapsedTicker,
  stepState,
} from '@/lib/action-timeout'

type PdfImportWizardProps = {
  file: File; title: string; ownerId: string
  onCreated: (resumeId: string) => void; onCancel: () => void
}

type ImportStep = 'reading' | 'uploading' | 'verifying' | 'ready'
type ImportFailure = { kind: 'timeout' | 'request'; title: string; message: string }

const IMPORT_STEPS: { id: ImportStep; label: string }[] = [
  { id: 'reading', label: 'Reading the selected file' },
  { id: 'uploading', label: 'Preserving the PDF and extracting its text' },
  { id: 'verifying', label: 'Verifying the preserved copy' },
  { id: 'ready', label: 'Ready to review' },
]

export default function PdfImportWizard(props: PdfImportWizardProps) {
  const capability = useEngineCapability(props.ownerId)
  const { can } = useEntitlements()
  const uploadAllowed = can('b06') && can('b08')
  const createAllowed = uploadAllowed && can('b04') && can('b01') && can('c01')
  const admitted = useRef<{ ownerId: string; file: File } | null>(null)
  if (capability.status === 'supported' && uploadAllowed) admitted.current = { ownerId: props.ownerId, file: props.file }
  // A token refresh must not discard already-reviewed fields. Keep the admitted
  // wizard mounted for this owner while disabling its new-only mutation.
  return <>
    <EngineCapabilityNotice capability={capability} pdfImport />
    {admitted.current?.ownerId === props.ownerId && admitted.current.file === props.file
      ? <AvailablePdfImportWizard {...props} uploadEnabled={capability.status === 'supported' && uploadAllowed} enabled={capability.status === 'supported' && createAllowed} />
      : <section aria-label="Pending PDF import" className="space-y-3 py-3">
        <p className="text-sm text-fg-2">Selected file: {props.file.name}</p>
        <button type="button" onClick={props.onCancel} className="text-xs text-fg-2 underline">Choose another file</button>
      </section>}
    {!uploadAllowed && <p role="status" className="text-sm text-fg-2">PDF import is unavailable for your current plan or feature settings. An already imported PDF and reviewed fields remain available.</p>}
  </>
}

function AvailablePdfImportWizard({ file, title, ownerId, onCreated, onCancel, uploadEnabled, enabled }: PdfImportWizardProps & { uploadEnabled: boolean; enabled: boolean }) {
  const { can } = useEntitlements()
  const canRef = useRef(can)
  canRef.current = can
  const enabledRef = useRef(enabled)
  enabledRef.current = enabled
  const uploadEnabledRef = useRef(uploadEnabled)
  uploadEnabledRef.current = uploadEnabled
  const createAllowed = ['b06', 'b08', 'b04', 'b01', 'c01'].every(can)
  const [receipt, setReceipt] = useState<PdfImportReceipt | null>(null)
  const [originalUrl, setOriginalUrl] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [importAttempt, setImportAttempt] = useState(0)
  const [importStep, setImportStep] = useState<ImportStep>('reading')
  const [importElapsed, setImportElapsed] = useState(0)
  const [importFailure, setImportFailure] = useState<ImportFailure | null>(null)
  const [templateId, setTemplateId] = useState('')
  const [edits, setEdits] = useState<Record<string, string>>({})
  const identity = useRef({ ownerId, file, generation: 0 })
  if (identity.current.ownerId !== ownerId || identity.current.file !== file) {
    identity.current = { ownerId, file, generation: identity.current.generation + 1 }
  }
  const mounted = useRef(false)
  const savingRef = useRef(false)
  const receiptIdentity = useRef<{ ownerId: string; file: File; generation: number } | null>(null)
  const receiptMatches = receiptIdentity.current?.ownerId === ownerId && receiptIdentity.current.file === file
    && receiptIdentity.current.generation === identity.current.generation
  const hasReviewedContent = receiptMatches && (receipt?.extraction.fields.some((field) => (edits[field.field_id] ?? field.text).trim()) ?? false)

  useEffect(() => {
    mounted.current = true
    const generation = identity.current.generation
    const controller = new AbortController()
    let url: string | null = null
    let abandoned = false
    let timedOut = false
    const isCurrent = () => !abandoned && mounted.current && identity.current.ownerId === ownerId
      && identity.current.file === file && identity.current.generation === generation
    const isActive = () => isCurrent() && !controller.signal.aborted
    const token = apiClient.getAuthToken()
    const startedAt = Date.now()
    setReceipt(null); setOriginalUrl(null); setEdits({}); setTemplateId(''); setError(null)
    setLoading(true); setImportStep('reading'); setImportElapsed(0); setImportFailure(null)
    const stopTicker = startElapsedTicker(setImportElapsed, startedAt)
    const cancelTimeout = startActionTimeout(() => {
      if (!isActive()) return
      timedOut = true
      controller.abort()
      const message = `PDF import timed out after ${ACTION_TIMEOUTS.pdfImportMs / 1_000} seconds. `
        + 'Your original file was not changed. Retry, or choose a smaller PDF.'
      setImportFailure({ kind: 'timeout', title: 'PDF import timed out', message })
      setError(message)
      setLoading(false)
    }, ACTION_TIMEOUTS.pdfImportMs)
    const context: AccountPreferenceRequestContext | null = token ? { authToken: token, isCurrent: isActive } : null
    void (async () => {
      try {
        if (!context) throw new Error('Your session is not ready. Sign in again to import this PDF.')
        if (!file.size || file.size > 10 * 1024 * 1024) throw new Error('Choose a PDF no larger than 10 MB.')
        setImportStep('reading')
        const selectedHash = await sha256Bytes(await file.arrayBuffer())
        if (!isActive()) return
        if (!uploadEnabledRef.current || !canRef.current('b06') || !canRef.current('b08')) {
          throw new Error('PDF import is unavailable for your current plan or feature settings.')
        }
        setImportStep('uploading')
        const uploaded = await apiClient.uploadPdfImport(file, {
          authToken: context.authToken,
          isCurrent: () => isActive() && uploadEnabledRef.current && canRef.current('b06') && canRef.current('b08'),
        }, controller.signal)
        if (!isActive()) return
        if (uploaded.original.size_bytes !== file.size || uploaded.original.sha256 !== selectedHash) {
          throw new Error('The preserved PDF does not match the file you selected. Choose the file again.')
        }
        receiptIdentity.current = { ownerId, file, generation }
        setReceipt(uploaded)
        setImportStep('verifying')
        const blob = await apiClient.downloadPdfImportOriginal(uploaded.import_id, context, controller.signal)
        if (blob.size !== uploaded.original.size_bytes
          || await sha256Bytes(await blob.arrayBuffer()) !== uploaded.original.sha256) {
          throw new Error('The original PDF could not be verified. Choose the file again.')
        }
        if (!isActive()) return
        url = URL.createObjectURL(blob)
        setOriginalUrl(url)
        setImportStep('ready')
      } catch (cause) {
        if (timedOut || !isCurrent()) return
        const message = cause instanceof Error ? cause.message : 'This PDF could not be imported.'
        setImportFailure({ kind: 'request', title: 'PDF import failed', message })
        setError(message)
      } finally {
        if (isCurrent()) setLoading(false)
        stopTicker()
        cancelTimeout()
      }
    })()
    return () => {
      abandoned = true
      mounted.current = false
      stopTicker()
      cancelTimeout()
      controller.abort()
      if (url) URL.revokeObjectURL(url)
    }
  }, [file, ownerId, importAttempt])

  async function createEditableResume() {
    if (!enabledRef.current || !['b06', 'b08', 'b04', 'b01', 'c01'].every(canRef.current) || !receipt || !receiptMatches || !originalUrl || savingRef.current || !templateId || !title.trim() || !hasReviewedContent) return
    const generation = identity.current.generation
    const controller = new AbortController()
    let timedOut = false
    const isCurrent = () => mounted.current && identity.current.ownerId === ownerId
      && identity.current.file === file && identity.current.generation === generation
    const token = apiClient.getAuthToken()
    if (!token || !isCurrent()) return
    savingRef.current = true; setSaving(true); setError(null); setImportFailure(null)
    const cancelTimeout = startActionTimeout(() => {
      if (!isCurrent() || !savingRef.current) return
      timedOut = true
      controller.abort()
      const message = `Creating your editable résumé timed out after ${ACTION_TIMEOUTS.pdfImportMs / 1_000} seconds. `
        + 'Your preserved PDF is still available. Check the workspace before retrying.'
      setImportFailure({ kind: 'timeout', title: 'Editable résumé creation timed out', message })
      setError(message)
    }, ACTION_TIMEOUTS.pdfImportMs)
    try {
      const result = await apiClient.adaptPdfImport(receipt.import_id, {
        title: title.trim(), template_id: templateId, expected_original_sha256: receipt.original.sha256,
        field_edits: receipt.extraction.fields.filter((field) => edits[field.field_id] !== undefined && edits[field.field_id] !== field.text)
          .map((field) => ({ node_id: field.field_id, expected_node_revision: field.node_revision, text: edits[field.field_id] })),
      }, { authToken: token, isCurrent: () => isCurrent() && enabledRef.current && ['b06', 'b08', 'b04', 'b01', 'c01'].every(canRef.current) }, controller.signal)
      if (isCurrent()) onCreated(result.resume_id)
    } catch (cause) {
      if (timedOut || !isCurrent()) return
      const message = cause instanceof Error ? cause.message : 'Your editable resume could not be created.'
      setImportFailure({ kind: 'request', title: 'Editable résumé creation failed', message })
      setError(message)
    } finally {
      cancelTimeout()
      savingRef.current = false
      if (isCurrent()) setSaving(false)
    }
  }

  return <section aria-label="Review PDF import" className="space-y-5">
    <div className="flex items-start justify-between gap-4">
      <div><h2 className="text-base font-semibold text-fg">Keep your original. Choose your editable layout.</h2>
        <p className="mt-1 text-sm text-fg-2">Your uploaded PDF stays unchanged. Review the extracted text, then choose a supported layout to create an editable resume.</p></div>
      <button type="button" disabled={saving} onClick={onCancel} className="shrink-0 text-xs text-fg-2 disabled:opacity-50">Choose another file</button>
    </div>
    {error && !importFailure && <p role="alert" className="rounded-lg bg-err/10 p-3 text-sm text-err">{error}</p>}
    {loading && <div role="status" aria-live="polite" className="rounded-lg border border-line bg-surface-2 p-4">
      <div className="flex items-center justify-between gap-3">
        <p className="text-sm text-fg-2">Preserving your PDF and extracting its text…</p>
        <span className="font-mono text-[10px] text-fg-3">{importElapsed}s / {ACTION_TIMEOUTS.pdfImportMs / 1_000}s</span>
      </div>
      <div className="mt-2 h-2 rounded-full bg-line" role="progressbar" aria-valuemin={0} aria-valuemax={100}
        aria-valuenow={IMPORT_STEPS.findIndex(step => step.id === importStep) * 25 + 12}>
        <div className="h-full rounded-full bg-accent transition-all"
          style={{ width: `${IMPORT_STEPS.findIndex(step => step.id === importStep) * 25 + 12}%` }} />
      </div>
      <ol className="mt-3 grid gap-1 text-xs text-fg-2 sm:grid-cols-2">
        {IMPORT_STEPS.map((step, index) => {
          const currentIndex = IMPORT_STEPS.findIndex(candidate => candidate.id === importStep)
          const state = stepState(index, currentIndex)
          return <li key={step.id} className={state === 'current' ? 'font-semibold text-fg' : state === 'done' ? 'text-ok' : 'text-fg-3'}>
            {index + 1}. {step.label}{state === 'done' ? ' — done' : state === 'current' ? ' — in progress' : ''}
          </li>
        })}
      </ol>
    </div>}
    {importFailure && <div role="alert" className="rounded-lg border border-err/30 bg-err/10 p-3">
      <div className="flex items-start justify-between gap-3">
        <p className="text-sm font-semibold text-err">{importFailure.title}</p>
        <span className="rounded border border-err/30 px-1.5 py-0.5 font-mono text-[9px] uppercase tracking-[0.1em] text-err">{importFailure.kind}</span>
      </div>
      <p className="mt-1 text-sm text-fg-2">{importFailure.message}</p>
      <div className="mt-3 flex flex-wrap gap-2">
        <button type="button" disabled={saving} onClick={() => { setError(null); setImportFailure(null); setImportAttempt(value => value + 1) }}
          className="rounded-lg bg-accent px-3 py-1.5 text-xs font-semibold text-white disabled:opacity-50">
          Retry import
        </button>
        <button type="button" disabled={saving} onClick={onCancel} className="rounded-lg border border-line-2 px-3 py-1.5 text-xs text-fg-2 disabled:opacity-50">
          Choose another file
        </button>
      </div>
    </div>}
    {receipt && receiptMatches && <div className="grid gap-5 lg:grid-cols-2">
      <div className="min-h-[420px] overflow-hidden rounded-lg border border-line">
        <PDFPreview pdfUrl={originalUrl} isLoading={loading} revisionLabel="Original upload · read-only" />
      </div>
      <div className="space-y-4">
        <h3 className="text-sm font-semibold text-fg">Review extracted fields</h3>
        <p className="text-xs text-fg-3">PDFs do not preserve every editable field. Check the text below; extraction confidence is unknown unless the parser can verify it.</p>
        {receipt.extraction.warnings.map((warning, index) => <p key={index} className="text-xs text-warn">{warning}</p>)}
        {receipt.extraction.status === 'unavailable' && <p role="status" className="text-sm text-fg-2">We could not extract editable fields safely. Your original PDF is preserved. Add your details below before choosing an editable layout, or choose another file.</p>}
        <div className="max-h-[480px] space-y-3 overflow-auto">
          {receipt.extraction.fields.slice(0, 100).map((field, index) => <div key={field.field_id}>
            <label htmlFor={`pdf-import-field-${index}`} className="block text-xs font-medium text-fg">{field.label}</label>
            <p className="mt-1 text-[11px] text-fg-3">Extraction confidence: {field.confidence}</p>
            <textarea id={`pdf-import-field-${index}`} rows={2} maxLength={4000} disabled={saving}
              value={edits[field.field_id] ?? field.text} onChange={(event) => setEdits((previous) => ({ ...previous, [field.field_id]: event.target.value }))}
              className="mt-1 w-full rounded-lg border border-line bg-surface px-3 py-2 text-sm text-fg" />
            {field.warnings.map((warning, warningIndex) => <p key={warningIndex} className="text-xs text-warn">{warning}</p>)}
          </div>)}
        </div>
        <label className="block text-xs font-medium text-fg" htmlFor="pdf-import-template">Editable layout</label>
        <select id="pdf-import-template" value={templateId} disabled={saving || loading} onChange={(event) => setTemplateId(event.target.value)}
          className="w-full rounded-lg border border-line bg-surface p-3 text-sm text-fg">
          <option value="">Choose a layout</option>
          {receipt.supported_templates.map((template) => <option key={template.template_id} value={template.template_id}>{template.name}</option>)}
        </select>
        <p className="text-xs text-fg-3">The editable version will use this layout. Your original PDF remains available separately.</p>
        {!title.trim() && <p className="text-xs text-fg-2">Enter a resume title above before creating the editable version.</p>}
        {createAllowed && <button type="button" onClick={createEditableResume}
          disabled={!enabled || saving || loading || !originalUrl || !templateId || !title.trim() || !hasReviewedContent}
          aria-busy={saving}
          className="rounded-lg bg-accent px-4 py-3 text-sm font-semibold text-white disabled:opacity-50">
          {saving ? 'Creating editable resume…' : 'Create editable resume'}
        </button>}
        {saving && <p role="status" className="text-xs text-fg-3">
          Step 3 of 3 · creating the editable copy · timeout {ACTION_TIMEOUTS.pdfImportMs / 1_000}s
        </p>}
      </div>
    </div>}
  </section>
}
