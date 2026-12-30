'use client'

import { useCallback, useEffect, useRef, useState } from 'react'
import { apiClient, type BuilderResumeResponse } from '@/lib/api-client'
import { downloadBlob } from '@/lib/download'
import { useEntitlements } from '@/contexts/EntitlementsContext'

type Options = {
  resumeId: string
  prepareResume: () => Promise<BuilderResumeResponse | null>
  isCurrent: () => boolean
}

/** Compile the exact saved builder revision, without opening the source editor. */
export function useBuilderPdf({ resumeId, prepareResume, isCurrent }: Options) {
  const { can } = useEntitlements()
  const canCompileRef = useRef(can('c05'))
  canCompileRef.current = can('c05')
  const [isGenerating, setIsGenerating] = useState(false)
  const [pdfUrl, setPdfUrl] = useState<string | null>(null)
  const [extractedText, setExtractedText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const controllerRef = useRef<AbortController | null>(null)
  const urlRef = useRef<string | null>(null)
  const mountedRef = useRef(true)
  const cachedRef = useRef<{ version: number | null | undefined; latex: string; settingsKey: string; blob: Blob; extractedText: string | null } | null>(null)

  const clearPreview = useCallback(() => {
    controllerRef.current?.abort()
    if (urlRef.current) URL.revokeObjectURL(urlRef.current)
    urlRef.current = null
    cachedRef.current = null
    setPdfUrl(null)
    setExtractedText(null)
  }, [])

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      controllerRef.current?.abort()
      if (urlRef.current) URL.revokeObjectURL(urlRef.current)
    }
  }, [])

  async function generate(download: boolean) {
    if (controllerRef.current) throw new Error('Your PDF is already being prepared.')
    const controller = new AbortController()
    controllerRef.current = controller
    const current = () => mountedRef.current && !controller.signal.aborted && isCurrent()
    const assertCurrent = () => {
      if (!current()) throw new Error('The resume or signed-in account changed. Please retry.')
    }
    setIsGenerating(true)
    setError(null)
    try {
      assertCurrent()
      const saved = await prepareResume()
      assertCurrent()
      if (!saved || saved.resume.id !== resumeId || !saved.resume.latex_content.trim()) {
        throw new Error('Save your resume before creating the PDF.')
      }
      const requestedCompiler = saved.resume.metadata?.compiler
      const compiler = requestedCompiler === 'pdflatex' || requestedCompiler === 'xelatex' ? requestedCompiler : 'lualatex'
      // Mirror the saved compile settings admitted by job_routes.submit_job.
      // Unrelated sharing/persona metadata must not invalidate the PDF cache.
      const settingsKey = JSON.stringify([compiler, ...[
        'main_file', 'extra_packages', 'latexmk_flags', 'texlive_version',
        'bibtex', 'halt_on_error', 'draft_mode', 'tagged_pdf',
      ].map(key => saved.resume.metadata?.[key] ?? null)])
      if (cachedRef.current && cachedRef.current.settingsKey === settingsKey && cachedRef.current.version === saved.resume.structured_version && cachedRef.current.latex === saved.resume.latex_content) {
        setExtractedText(cachedRef.current.extractedText)
        if (download) downloadBlob(cachedRef.current.blob, `${saved.resume.title || 'resume'}.pdf`)
        return
      }
      // Existing generated output can be reused from the local cache above.
      // Admit no new compilation when the compile capability is unavailable.
      if (!canCompileRef.current) throw new Error('Creating a new PDF is unavailable right now. Your saved source and existing PDF remain available.')
      const submission = await apiClient.compileLatex({
        latex_content: saved.resume.latex_content,
        resume_id: resumeId,
        compiler,
      })
      assertCurrent()
      if (!submission.success || !submission.job_id) throw new Error('PDF generation could not be started. Please retry.')
      // Paid compilation can use a four-minute server budget. Allow delivery
      // time as well so the UI does not abandon a valid job before the worker.
      const deadline = Date.now() + 300_000
      while (Date.now() < deadline) {
        assertCurrent()
        const state = await apiClient.getJobState(submission.job_id)
        assertCurrent()
        if (state.job_id && state.job_id !== submission.job_id) throw new Error('PDF job identity mismatch.')
        if (state.status === 'failed' || state.status === 'cancelled') {
          throw new Error('PDF generation did not finish. Your saved resume is safe; please retry.')
        }
        if (state.status === 'completed') {
          const result = await apiClient.getJobResult(submission.job_id)
          assertCurrent()
          if (!result.success || result.pdf_job_id !== submission.job_id) {
            throw new Error('The PDF output is unavailable. Please retry generation.')
          }
          const blob = await apiClient.downloadPdf(submission.job_id, controller.signal)
          assertCurrent()
          const nextExtractedText = typeof result.extracted_text === 'string' ? result.extracted_text : null
          if (urlRef.current) URL.revokeObjectURL(urlRef.current)
          urlRef.current = URL.createObjectURL(blob)
          setPdfUrl(urlRef.current)
          setExtractedText(nextExtractedText)
          cachedRef.current = { version: saved.resume.structured_version, latex: saved.resume.latex_content, settingsKey, blob, extractedText: nextExtractedText }
          if (download) downloadBlob(blob, `${saved.resume.title || 'resume'}.pdf`)
          return
        }
        await new Promise<void>((resolve) => {
          const done = () => {
            clearTimeout(timer)
            controller.signal.removeEventListener('abort', done)
            resolve()
          }
          const timer = setTimeout(done, 2000)
          controller.signal.addEventListener('abort', done, { once: true })
        })
      }
      throw new Error('Your PDF is taking longer than expected. Your resume is saved; please retry.')
    } catch (failure) {
      if (current()) setError(failure instanceof Error ? failure.message : 'PDF generation failed. Please retry.')
      throw failure
    } finally {
      if (controllerRef.current === controller) controllerRef.current = null
      if (mountedRef.current) setIsGenerating(false)
    }
  }

  return { previewPdf: () => generate(false), downloadPdf: () => generate(true), pdfUrl, extractedText, isGenerating, error, clearPreview }
}
