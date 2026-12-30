// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { BuilderResumeResponse } from '@/lib/api-client'

const fixture = vi.hoisted(() => ({
  api: {
    compileLatex: vi.fn(),
    getJobState: vi.fn(),
    getJobResult: vi.fn(),
    downloadPdf: vi.fn(),
  },
  download: vi.fn(),
}))

vi.mock('@/contexts/EntitlementsContext', () => ({
  useEntitlements: () => ({ can: () => true }),
}))
vi.mock('@/lib/api-client', () => ({ apiClient: fixture.api }))
vi.mock('@/lib/download', () => ({ downloadBlob: fixture.download }))

import { useBuilderPdf } from '@/hooks/useBuilderPdf'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const saved = {
  resume: {
    id: 'resume-owned',
    title: 'Alex résumé',
    structured_version: 4,
    latex_content: 'saved source',
    metadata: { compiler: 'lualatex' },
  },
} as unknown as BuilderResumeResponse

type BuilderPdfHook = ReturnType<typeof useBuilderPdf>

function Probe({ onValue }: { onValue: (value: BuilderPdfHook) => void }) {
  const value = useBuilderPdf({
    resumeId: 'resume-owned',
    prepareResume: async () => saved,
    isCurrent: () => true,
  })
  onValue(value)
  return null
}

let container: HTMLDivElement
let root: Root
let latest: BuilderPdfHook

beforeEach(() => {
  fixture.api.compileLatex.mockResolvedValue({ success: true, job_id: 'job-owned' })
  fixture.api.getJobState.mockResolvedValue({ job_id: 'job-owned', status: 'completed' })
  fixture.api.getJobResult.mockResolvedValue({
    success: true,
    job_id: 'job-owned',
    pdf_job_id: 'job-owned',
    extracted_text: 'Jane Doe\nExperience\nEngineer',
  })
  fixture.api.downloadPdf.mockResolvedValue(new Blob(['%PDF-1.7'], { type: 'application/pdf' }))
  Object.defineProperty(URL, 'createObjectURL', {
    configurable: true,
    value: vi.fn(() => 'blob:owned-preview'),
  })
  Object.defineProperty(URL, 'revokeObjectURL', {
    configurable: true,
    value: vi.fn(),
  })
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.clearAllMocks()
})

describe('guided builder PDF extracted text', () => {
  it('retains extracted_text from the job result and reuses it from the preview cache', async () => {
    await act(async () => {
      root.render(createElement(Probe, { onValue: (value: BuilderPdfHook) => { latest = value } }))
    })
    expect(latest.extractedText).toBeNull()

    await act(async () => {
      await latest.previewPdf()
    })
    expect(latest.extractedText).toBe('Jane Doe\nExperience\nEngineer')

    await act(async () => {
      await latest.downloadPdf()
    })
    expect(fixture.api.compileLatex).toHaveBeenCalledTimes(1)
    expect(latest.extractedText).toBe('Jane Doe\nExperience\nEngineer')
    expect(fixture.download).toHaveBeenCalledTimes(1)
  })

  it('clears extracted text in clearPreview and picks up fresh text after recompiling', async () => {
    await act(async () => {
      root.render(createElement(Probe, { onValue: (value: BuilderPdfHook) => { latest = value } }))
    })
    await act(async () => {
      await latest.previewPdf()
    })
    expect(latest.extractedText).toBe('Jane Doe\nExperience\nEngineer')

    await act(async () => {
      latest.clearPreview()
    })
    expect(latest.extractedText).toBeNull()

    fixture.api.getJobResult.mockResolvedValue({
      success: true,
      job_id: 'job-owned',
      pdf_job_id: 'job-owned',
      extracted_text: 'Updated resume text',
    })
    await act(async () => {
      await latest.previewPdf()
    })
    expect(fixture.api.compileLatex).toHaveBeenCalledTimes(2)
    expect(latest.extractedText).toBe('Updated resume text')
  })

  it('exposes a null text state when the job result has no extracted text', async () => {
    fixture.api.getJobResult.mockResolvedValue({
      success: true,
      job_id: 'job-owned',
      pdf_job_id: 'job-owned',
      extracted_text: null,
    })
    await act(async () => {
      root.render(createElement(Probe, { onValue: (value: BuilderPdfHook) => { latest = value } }))
    })
    await act(async () => {
      await latest.previewPdf()
    })
    expect(latest.extractedText).toBeNull()
  })
})
