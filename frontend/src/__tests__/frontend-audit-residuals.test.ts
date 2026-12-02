import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8').replace(/\r\n/g, '\n')

const DASHBOARD = read('../app/dashboard/page.tsx')
const SHARE = read('../app/r/[token]/page.tsx')
const COVER_LETTER = read('../app/workspace/[resumeId]/cover-letter/page.tsx')
const BUILDER_NEW = read('../app/workspace/builder/new/page.tsx')
const TEMPLATES = read('../app/templates/page.tsx')
const TEMPLATE_MODAL = read('../components/TemplatePreviewModal.tsx')
const PDF_IMPORT = read('../components/PdfImportWizard.tsx')
const SHARE_STATE = read('../lib/share-link-state.ts')
const SHARE_E2E = read('../../e2e/share-links.spec.ts')

describe('frontend audit residual regressions', () => {
  it('labels dashboard engine time and defines both KPI denominators', () => {
    expect(DASHBOARD).toContain('Avg pdflatex Time')
    expect(DASHBOARD).toContain('Average pdflatex engine time for completed compilations')
    expect(DASHBOARD).toContain('Failed and cancelled jobs stay in the denominator')
    expect(DASHBOARD).toContain('compiles succeeded')
    expect(DASHBOARD).toContain('title={item.definition}')
    expect(DASHBOARD).toContain('aria-label={`${item.label} definition: ${item.definition}`}')
  })

  it('separates a valid no-artifact share link from a revoked token', () => {
    expect(SHARE).toContain('classifyShareLinkError')
    expect(SHARE).toContain("SHARE_LINK_ERROR_COPY['no-artifact']")
    expect(SHARE_STATE).toContain('No accepted PDF yet')
    expect(SHARE).toContain('Open workspace')
    expect(SHARE).toContain('Check again')
    expect(SHARE).toContain('src={data.pdf_url}')
    expect(SHARE).toContain('data.anonymous_processing')
    expect(SHARE_E2E).toContain("getByRole('heading', { name: 'No accepted PDF yet' })")
    expect(SHARE_E2E).toContain("getByRole('link', { name: 'Open workspace' })")
  })

  it('gives cover-letter generation a job state, streamed progress, a typed failure and retry', () => {
    expect(COVER_LETTER).toContain('ACTION_TIMEOUTS.coverLetterGenerationMs')
    expect(COVER_LETTER).toContain('Generation timed out')
    expect(COVER_LETTER).toContain('Retry generation')
    expect(COVER_LETTER).toContain('progressLogLines')
    expect(COVER_LETTER).toContain("Job ${activeJobId.slice(0, 8)} · ${state}")
    expect(COVER_LETTER).toContain("stream.status === 'idle'")
    expect(COVER_LETTER).toContain('Generating… ${Math.max(0, Math.round(stream.percent))}%')
    expect(COVER_LETTER).not.toContain("'Generating...'")
  })

  it('shows guided-builder creation steps, a 10s timeout and a duplicate guard', () => {
    expect(BUILDER_NEW).toContain('ACTION_TIMEOUTS.builderCreationMs')
    expect(BUILDER_NEW).toContain('creatingRef')
    expect(BUILDER_NEW).toContain('if (creatingRef.current || uploading) return')
    expect(BUILDER_NEW).toContain('2. Creating résumé — in progress')
    expect(BUILDER_NEW).toContain('3. Opening editor')
    expect(BUILDER_NEW).toContain('Retry creation')
    expect(BUILDER_NEW).toContain('startActionTimeout')
  })

  it('never flashes a 0-template count and bounds template use with a visible step', () => {
    expect(TEMPLATES).toContain("'Loading templates…'")
    expect(TEMPLATES).toContain('loading && availableTemplates.length === 0')
    expect(TEMPLATES).toContain('Step 2 of 3')
    expect(TEMPLATES).toContain('ACTION_TIMEOUTS.templateUseMs')
    expect(TEMPLATES).toContain('Template creation timed out')
    expect(TEMPLATES).toContain('Retry template')
    expect(TEMPLATE_MODAL).toContain('Creating document… {usingElapsed}s')
  })

  it('bounds PDF preservation/extraction with steps, a typed timeout and retry', () => {
    expect(PDF_IMPORT).toContain('ACTION_TIMEOUTS.pdfImportMs')
    expect(PDF_IMPORT).toContain('Preserving your PDF and extracting its text…')
    expect(PDF_IMPORT).toContain('PDF import timed out')
    expect(PDF_IMPORT).toContain('Retry import')
    expect(PDF_IMPORT).toContain('IMPORT_STEPS')
    expect(PDF_IMPORT).toContain('stepState')
  })
})
