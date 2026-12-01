import { readFileSync } from 'node:fs'
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it, vi } from 'vitest'

vi.mock('next/link', () => ({ default: (props: React.ComponentProps<'a'>) => React.createElement('a', props) }))

import OptimizeLoadState from '@/components/optimize/OptimizeLoadState'
import ResumeFieldsEditor from '@/components/ResumeFieldsEditor'
import { createBootstrapDeadline, OPTIMIZE_LOAD_TIMEOUT_MS } from '@/lib/optimize-bootstrap'

const noop = () => {}

describe('optimize bootstrap deadline', () => {
  it('fires exactly at the eight second bound', () => {
    vi.useFakeTimers()
    try {
      const onTimeout = vi.fn()
      const deadline = createBootstrapDeadline(onTimeout)
      deadline.start()
      vi.advanceTimersByTime(OPTIMIZE_LOAD_TIMEOUT_MS - 1)
      expect(onTimeout).not.toHaveBeenCalled()
      vi.advanceTimersByTime(1)
      expect(onTimeout).toHaveBeenCalledOnce()
      expect(deadline.fired()).toBe(true)
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not fire after a successful load cancels it', () => {
    vi.useFakeTimers()
    try {
      const onTimeout = vi.fn()
      const deadline = createBootstrapDeadline(onTimeout)
      deadline.start()
      vi.advanceTimersByTime(4_000)
      deadline.cancel()
      vi.advanceTimersByTime(OPTIMIZE_LOAD_TIMEOUT_MS * 2)
      expect(onTimeout).not.toHaveBeenCalled()
      expect(deadline.fired()).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('gives Retry a fresh full window', () => {
    vi.useFakeTimers()
    try {
      const onTimeout = vi.fn()
      const deadline = createBootstrapDeadline(onTimeout)
      deadline.start()
      vi.advanceTimersByTime(7_000)
      deadline.start()
      vi.advanceTimersByTime(7_999)
      expect(onTimeout).not.toHaveBeenCalled()
      vi.advanceTimersByTime(1)
      expect(onTimeout).toHaveBeenCalledOnce()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('optimize shell timeout and retry state', () => {
  it('bounds the bootstrap window at eight seconds', () => {
    expect(OPTIMIZE_LOAD_TIMEOUT_MS).toBe(8_000)
  })

  it('renders a labelled, non-blocking skeleton immediately', () => {
    const markup = renderToStaticMarkup(React.createElement(OptimizeLoadState, { state: 'loading' }))
    expect(markup).toContain('role="status"')
    expect(markup).toContain('aria-busy="true"')
    expect(markup).toContain('Targeted Optimization')
    expect(markup).toContain('Loading your resume and preparing the editor')
    expect(markup).not.toContain('Checking feature availability')
  })

  it('offers Retry and Back when the bounded wait expires', () => {
    const markup = renderToStaticMarkup(React.createElement(OptimizeLoadState, {
      state: 'timeout', resumeId: 'resume/one', onRetry: noop,
    }))
    expect(markup).toContain('role="alert"')
    expect(markup).toContain('taking longer than expected')
    expect(markup).toContain('within 8 seconds')
    expect(markup).toContain('Retry')
    expect(markup).toContain('Back to editor')
    expect(markup).toContain('href="/workspace/resume%2Fone/edit"')
    expect(markup).toContain('href="/workspace"')
  })

  it('keeps a failed load actionable with its message and both exits', () => {
    const markup = renderToStaticMarkup(React.createElement(OptimizeLoadState, {
      state: 'error', resumeId: 'resume-1', message: 'Failed to load resume', onRetry: noop,
    }))
    expect(markup).toContain('Optimization workspace could not be loaded')
    expect(markup).toContain('Failed to load resume')
    expect(markup).toContain('Retry')
    expect(markup).toContain('Back to editor')
  })

  it('uses the shell for loading/error and never the old full-page spinner', () => {
    const page = readFileSync(new URL('../app/workspace/[resumeId]/optimize/page.tsx', import.meta.url), 'utf8')
    expect(page).toContain("import OptimizeLoadState from '@/components/optimize/OptimizeLoadState'")
    expect(page).toContain('createBootstrapDeadline(() => setLoadTimedOut(true))')
    expect(page).toContain("state={loadTimedOut ? 'timeout' : 'loading'}")
    expect(page).toContain('const retryLoad = useCallback')
    expect(page).toContain('onRetry={retryLoad}')
    expect(page).not.toContain('<LoadingSpinner />')
  })

  it('shows imported resumes the source-based optimize path', () => {
    const page = readFileSync(new URL('../app/workspace/[resumeId]/optimize/page.tsx', import.meta.url), 'utf8')
    expect(page).toContain('resolveResumeKind(resume)')
    expect(page).toContain("resumeKind === 'legacy'")
    expect(page).toContain('Imported LaTeX resume.')
    expect(page).toContain('Open source editor →')
  })
})

describe('unrepresentable layout CTA', () => {
  it('routes a field-less document to the LaTeX source', () => {
    const markup = renderToStaticMarkup(React.createElement(ResumeFieldsEditor, {
      document: {
        document_id: 'document-1', content_revision: 1, source_mode: 'managed',
        source_sha256: 'hash', structured_version: 1, template_id: null,
        nodes: [], opaque_blocks: [], containers: [],
      },
      currentSourceHash: 'hash', selectedNode: null,
      onSelect: noop, onSave: async () => {}, readOnly: false, error: null,
      onOpenSource: noop,
    }))
    expect(markup).toContain('cannot be edited safely through fields yet')
    expect(markup).toContain('Edit LaTeX source')
  })
})
