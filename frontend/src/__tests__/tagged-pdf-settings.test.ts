// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const fixture = vi.hoisted(() => ({
  health: vi.fn(),
  updateResumeSettings: vi.fn(),
}))

vi.mock('@/lib/api-client', () => ({
  apiClient: {
    health: fixture.health,
    updateResumeSettings: fixture.updateResumeSettings,
  },
  ALLOWED_LATEXMK_FLAGS: [
    '--synctex=1',
    '--file-line-error',
    '--interaction=nonstopmode',
    '--halt-on-error',
  ],
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import CompileSettingsModal from '@/components/CompileSettingsModal'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let container: HTMLDivElement
let root: Root

function taggingCheckbox(): HTMLInputElement {
  const label = Array.from(container.querySelectorAll('label')).find(item =>
    item.textContent?.includes('Tagged PDF'),
  )
  if (!label) throw new Error('tagged PDF option not rendered')
  const input = label.querySelector('input[type="checkbox"]')
  if (!input) throw new Error('tagged PDF checkbox not rendered')
  return input as HTMLInputElement
}

function buttonWithText(text: string): HTMLButtonElement {
  const button = Array.from(container.querySelectorAll('button')).find(item =>
    item.textContent?.includes(text),
  )
  if (!button) throw new Error(`button not found: ${text}`)
  return button
}

async function flush() {
  await act(async () => {
    await Promise.resolve()
  })
}

beforeEach(() => {
  fixture.health.mockReset()
  fixture.updateResumeSettings.mockReset()
  fixture.health.mockResolvedValue({ status: 'healthy', version: '1', latex_available: true, tagged_pdf_available: true })
  fixture.updateResumeSettings.mockResolvedValue({})
  container = document.createElement('div')
  document.body.appendChild(container)
  root = createRoot(container)
})

afterEach(async () => {
  await act(async () => {
    root.unmount()
  })
  container.remove()
  vi.restoreAllMocks()
})

async function mount(compiler: 'pdflatex' | 'lualatex', tagged = false) {
  await act(async () => {
    root.render(
      createElement(CompileSettingsModal, {
        open: true,
        resumeId: 'resume-1',
        initial: { compiler, tagged_pdf: tagged },
        onClose: vi.fn(),
        onSaved: vi.fn(),
      }),
    )
  })
  await flush()
}

describe('tagged PDF compile setting', () => {
  it('leaves the option disabled for non-LuaLaTeX compilers even when the server supports it', async () => {
    await mount('pdflatex', true)
    const checkbox = taggingCheckbox()
    expect(checkbox.disabled).toBe(true)
    expect(checkbox.checked).toBe(false)
    expect(container.textContent).toContain('Select LuaLaTeX to enable.')
    expect(container.textContent).toContain('not an ATS optimization')
    expect(container.textContent).toContain('does not improve ATS parsing')
    expect(container.textContent).toContain('falls back to an untagged PDF')
    expect(container.textContent).toContain('no PDF/UA compliance is guaranteed')
  })

  it('stays disabled when the server capability is off', async () => {
    fixture.health.mockResolvedValue({
      status: 'healthy',
      version: '1',
      latex_available: true,
      tagged_pdf_available: false,
    })
    await mount('lualatex')
    expect(taggingCheckbox().disabled).toBe(true)
    expect(container.textContent).toContain('Unavailable on this server.')
  })

  it('enables only for LuaLaTeX with server capability, saves and resets false', async () => {
    await mount('lualatex')
    let checkbox = taggingCheckbox()
    expect(checkbox.disabled).toBe(false)
    expect(checkbox.checked).toBe(false)

    await act(async () => {
      checkbox.click()
    })
    checkbox = taggingCheckbox()
    expect(checkbox.checked).toBe(true)

    await act(async () => {
      buttonWithText('Save Settings').click()
    })
    await flush()
    expect(fixture.updateResumeSettings).toHaveBeenCalledWith(
      'resume-1',
      expect.objectContaining({ compiler: 'lualatex', tagged_pdf: true }),
    )

    await act(async () => {
      buttonWithText('Reset to Defaults').click()
    })
    checkbox = taggingCheckbox()
    expect(checkbox.checked).toBe(false)

    fixture.updateResumeSettings.mockClear()
    await act(async () => {
      buttonWithText('Save Settings').click()
    })
    await flush()
    expect(fixture.updateResumeSettings).toHaveBeenCalledWith(
      'resume-1',
      expect.objectContaining({ tagged_pdf: false }),
    )
  })
})
