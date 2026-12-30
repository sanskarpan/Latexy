// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('next/dynamic', () => ({
  default: () => () => createElement('div', { 'data-pdf-renderer': true }),
}))
vi.mock('@/contexts/EntitlementsContext', () => ({
  useEntitlements: () => ({
    can: () => true,
    loading: false,
    error: null,
    refresh: vi.fn(),
  }),
}))
vi.mock('@/hooks/usePreloadPdfRenderer', () => ({
  usePreloadPdfRenderer: () => {},
}))

import PDFPreview from '@/components/PDFPreview'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

let container: HTMLDivElement
let root: Root

beforeAll(() => {
  ;(globalThis as unknown as { ResizeObserver: typeof ResizeObserverStub }).ResizeObserver = ResizeObserverStub
})

beforeEach(() => {
  localStorage.clear()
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

async function renderPreview(props: Parameters<typeof PDFPreview>[0]) {
  await act(async () => {
    root.render(createElement(PDFPreview, props))
  })
}

function buttonByText(text: string) {
  return Array.from(container.querySelectorAll('button')).find(
    (button) => button.textContent?.trim() === text,
  ) as HTMLButtonElement | undefined
}

describe('PDFPreview accessible text view', () => {
  it('defaults to the PDF view with stateful toggle and focusable labelled regions', async () => {
    await renderPreview({
      pdfUrl: 'blob:preview',
      isLoading: false,
      accessibleText: 'Jane Doe\nExperience\nEngineer',
    })

    const formatGroup = container.querySelector('[role="group"][aria-label="Preview format"]')
    expect(formatGroup).not.toBeNull()

    const pdfButton = buttonByText('PDF')
    const textButton = buttonByText('Accessible text')
    expect(pdfButton).toBeDefined()
    expect(textButton).toBeDefined()
    expect(pdfButton?.getAttribute('aria-pressed')).toBe('true')
    expect(textButton?.getAttribute('aria-pressed')).toBe('false')

    const pdfPanel = container.querySelector('[role="region"][aria-label="PDF document pages"]') as HTMLElement
    const textPanel = container.querySelector('[role="region"][aria-label="Accessible resume text"]') as HTMLElement
    expect(pdfPanel).not.toBeNull()
    expect(textPanel).not.toBeNull()
    expect(pdfPanel.tabIndex).toBe(0)
    expect(textPanel.tabIndex).toBe(0)
    expect(pdfPanel.hidden).toBe(false)
    expect(textPanel.hidden).toBe(true)
    expect(pdfButton?.getAttribute('aria-controls')).toBe(pdfPanel.id)
    expect(textButton?.getAttribute('aria-controls')).toBe(textPanel.id)
    expect(pdfPanel.querySelector('[data-pdf-renderer]')).not.toBeNull()

    await act(async () => {
      textButton?.click()
    })

    expect(pdfButton?.getAttribute('aria-pressed')).toBe('false')
    expect(textButton?.getAttribute('aria-pressed')).toBe('true')
    expect(pdfPanel.hidden).toBe(true)
    expect(textPanel.hidden).toBe(false)
    expect(textPanel.textContent).toContain('Jane Doe')
    expect(textPanel.textContent).toContain('Experience')
    // The PDF renderer stays mounted in the hidden PDF panel so switching back
    // does not reparse the document or detach IntersectionObserver page nodes.
    expect(pdfPanel.querySelector('[data-pdf-renderer]')).not.toBeNull()

    await act(async () => {
      pdfButton?.click()
    })
    expect(pdfPanel.hidden).toBe(false)
    expect(pdfPanel.querySelector('[data-pdf-renderer]')).not.toBeNull()
  })

  it('shows an explicit unavailable fallback when no extracted text exists', async () => {
    await renderPreview({ pdfUrl: 'blob:preview', isLoading: false, accessibleText: null })

    const textButton = buttonByText('Accessible text')
    await act(async () => {
      textButton?.click()
    })

    const textPanel = container.querySelector('[role="region"][aria-label="Accessible resume text"]') as HTMLElement
    expect(textPanel.hidden).toBe(false)
    expect(textPanel.textContent).toContain('Accessible text is not available for this preview.')
    expect(buttonByText('PDF')?.getAttribute('aria-pressed')).toBe('false')
  })

  it('leaves browser zoom shortcuts to the browser while viewing accessible text', async () => {
    await renderPreview({ pdfUrl: 'blob:preview', isLoading: false, accessibleText: 'Jane Doe' })

    const pdfShortcut = new KeyboardEvent('keydown', { key: '+', ctrlKey: true, cancelable: true, bubbles: true })
    await act(async () => {
      window.dispatchEvent(pdfShortcut)
    })
    expect(pdfShortcut.defaultPrevented).toBe(true)

    await act(async () => {
      buttonByText('Accessible text')?.click()
    })
    const textShortcut = new KeyboardEvent('keydown', { key: '+', ctrlKey: true, cancelable: true, bubbles: true })
    await act(async () => {
      window.dispatchEvent(textShortcut)
    })
    expect(textShortcut.defaultPrevented).toBe(false)
  })

  it('exposes aria-pressed on heatmap, dark, and print preview controls', async () => {
    await renderPreview({ pdfUrl: 'blob:preview', isLoading: false, accessibleText: 'text' })

    const heatmap = buttonByText('Heatmap')!
    const dark = container.querySelector('button[aria-label="Dark PDF preview"]') as HTMLButtonElement
    const print = container.querySelector('button[aria-label="B&W print preview"]') as HTMLButtonElement
    expect(heatmap.getAttribute('aria-pressed')).toBe('false')
    expect(dark.getAttribute('aria-pressed')).toBe('false')
    expect(print.getAttribute('aria-pressed')).toBe('false')

    await act(async () => {
      heatmap.click()
    })
    expect(heatmap.getAttribute('aria-pressed')).toBe('true')

    await act(async () => {
      dark.click()
    })
    expect(dark.getAttribute('aria-pressed')).toBe('true')
    expect(dark.getAttribute('aria-label')).toBe('Light PDF preview')

    await act(async () => {
      print.click()
    })
    expect(print.getAttribute('aria-pressed')).toBe('true')
  })

  it('announces compiling status with an aria-hidden spinner', async () => {
    await renderPreview({ pdfUrl: null, isLoading: true })

    const status = container.querySelector('[role="status"]')
    expect(status).not.toBeNull()
    expect(status?.textContent).toContain('Compiling')
    expect(status?.querySelector('[aria-hidden="true"].animate-spin')).not.toBeNull()
  })
})
