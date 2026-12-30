import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (relativePath: string) =>
  readFileSync(new URL(relativePath, import.meta.url), 'utf8').replace(/\r\n/g, '\n')

const SHARE_PAGE = read('../app/r/[token]/page.tsx')
const PORTFOLIO_PAGE = read('../app/u/[username]/page.tsx')
const CONTACT_FORM = read('../app/u/[username]/ContactForm.tsx')
const PDF_PREVIEW = read('../components/PDFPreview.tsx')
const DESIGN_PANEL = read('../components/DesignPanel.tsx')
const BUILDER_PAGE = read('../app/workspace/builder/[resumeId]/page.tsx')
const EDIT_PAGE = read('../app/workspace/[resumeId]/edit/page.tsx')
const TRY_PAGE = read('../app/try/page.tsx')
const OPTIMIZE_PAGE = read('../app/workspace/[resumeId]/optimize/page.tsx')
const COVER_LETTER_PAGE = read('../app/workspace/[resumeId]/cover-letter/page.tsx')

describe('screen-reader-friendly share page', () => {
  it('announces loading without exposing the spinner', () => {
    expect(SHARE_PAGE).toContain('<div role="status" aria-live="polite" className="flex flex-col items-center gap-3">')
    expect(SHARE_PAGE).toContain('<Loader2 size={28} aria-hidden="true"')
  })

  it('uses one h1 in the header while the accessible text view keeps a labelled article', () => {
    expect(SHARE_PAGE).toContain('<h1 id="shared-resume-title"')
    expect(SHARE_PAGE).toContain('aria-labelledby="shared-resume-title"')
    expect(SHARE_PAGE).not.toContain('<h1 id="shared-resume-title" className="font-display')
    expect(SHARE_PAGE).toContain('<h2 className="font-display text-3xl font-semibold text-fg">')
  })

  it('exposes an accessible view toggle controlling the rendered panels', () => {
    expect(SHARE_PAGE).toContain('role="group" aria-label="Document view"')
    expect(SHARE_PAGE).toContain('aria-controls="shared-pdf-view"')
    expect(SHARE_PAGE).toContain('aria-controls="shared-text-view"')
    expect(SHARE_PAGE).toContain('id="shared-pdf-view"')
    expect(SHARE_PAGE).toContain('id="shared-text-view"')
    expect(SHARE_PAGE).toContain('aria-pressed={view === \'pdf\'}')
    expect(SHARE_PAGE).toContain('aria-pressed={view === \'text\'}')
  })

  it('gives both accessible text scroll regions focus and an accessible name', () => {
    expect(SHARE_PAGE.match(/role="region"/g)?.length).toBeGreaterThanOrEqual(2)
    expect(SHARE_PAGE).toContain('aria-label="Accessible redacted resume text"')
    expect(SHARE_PAGE).toContain('aria-label={`${data.resume_title} accessible text`}')
    expect(SHARE_PAGE.match(/tabIndex=\{0\}/g)?.length).toBeGreaterThanOrEqual(2)
  })

  it('keeps anonymous processing status on the message, not the button container', () => {
    expect(SHARE_PAGE).not.toContain('role="status" className="flex items-start gap-3"')
    expect(SHARE_PAGE).toContain('<p role="status" aria-live="polite" className="mt-1 text-sm text-fg-2">')
    expect(SHARE_PAGE).toContain('<RefreshCw size={14} aria-hidden="true" /> Check again')
  })

  it('marks error states as alerts while keeping action buttons outside the alert', () => {
    expect(SHARE_PAGE).toContain('<div role="alert">\n            <h1 className="text-lg font-semibold text-fg">Link unavailable</h1>')
    expect(SHARE_PAGE).toContain('<div role="alert">\n            <h1 className="text-center text-lg font-semibold text-fg">{copy.title}</h1>')
  })
})

describe('screen-reader-friendly public portfolio', () => {
  it('uses a semantic resume list with nested articles and h3 card titles', () => {
    expect(PORTFOLIO_PAGE).toContain('<ul className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">')
    expect(PORTFOLIO_PAGE).toContain('<li key={r.id}>')
    expect(PORTFOLIO_PAGE).toContain('<article')
    expect(PORTFOLIO_PAGE).toContain('<h3 id={`resume-${r.id}-title`} className="font-semibold">')
    expect(PORTFOLIO_PAGE).toContain('<h1 id="portfolio-name-heading"')
    expect(PORTFOLIO_PAGE).toContain('<h2 id="resumes-heading"')
  })

  it('labels navigation and makes the resume text scroll region focusable', () => {
    expect(PORTFOLIO_PAGE).toContain('<nav aria-label="Portfolio sections"')
    expect(PORTFOLIO_PAGE).not.toContain('<nav aria-label="Footer"')
    expect(PORTFOLIO_PAGE).toContain('Powered by')
    expect(PORTFOLIO_PAGE).toContain('tabIndex={0}')
    expect(PORTFOLIO_PAGE).toContain('role="region"')
    expect(PORTFOLIO_PAGE).toContain('aria-label={`${r.title} accessible resume text`}')
  })

  it('uses theme-aware muted text instead of hard-coded gray-500', () => {
    expect(PORTFOLIO_PAGE).not.toContain('text-gray-500')
    expect(PORTFOLIO_PAGE).toContain("theme === 'dark'\n      ? 'text-gray-300'")
    expect(PORTFOLIO_PAGE).toContain("'text-slate-600'")
  })

  it('gives the contact form themed labels, focus-visible rings, and readable status colors', () => {
    expect(CONTACT_FORM).toContain('theme?: string')
    expect(CONTACT_FORM).toContain('focus-visible:ring-2 focus-visible:ring-blue-500')
    expect(CONTACT_FORM).not.toContain('outline-none')
    expect(CONTACT_FORM).toContain('text-red-400')
    expect(CONTACT_FORM).toContain('text-green-400')
    expect(CONTACT_FORM).toContain("role={status.kind === 'error' ? 'alert' : 'status'}")
  })
})

describe('screen-reader-friendly PDF preview', () => {
  it('accepts extracted text and exposes a pressed-state view toggle', () => {
    expect(PDF_PREVIEW).toContain('accessibleText?: string | null')
    expect(PDF_PREVIEW).toContain('role="group"')
    expect(PDF_PREVIEW).toContain('aria-label="Preview format"')
    expect(PDF_PREVIEW).toContain('aria-pressed={view === \'pdf\'}')
    expect(PDF_PREVIEW).toContain('aria-pressed={view === \'text\'}')
    expect(PDF_PREVIEW).toContain('aria-controls={pdfPanelId}')
    expect(PDF_PREVIEW).toContain('aria-controls={textPanelId}')
  })

  it('provides a labelled focusable accessible text region and explicit fallback', () => {
    expect(PDF_PREVIEW).toContain('aria-label="Accessible resume text"')
    expect(PDF_PREVIEW).toContain('tabIndex={0}')
    expect(PDF_PREVIEW).toContain('Accessible text is not available for this preview.')
  })

  it('keeps the PDF page region labelled and focusable with stateful button semantics', () => {
    expect(PDF_PREVIEW).toContain('aria-label="PDF document pages"')
    expect(PDF_PREVIEW).toContain('aria-pressed={showHeatmap}')
    expect(PDF_PREVIEW).toContain('aria-pressed={darkPdf}')
    expect(PDF_PREVIEW).toContain('aria-pressed={printPreview}')
    expect(PDF_PREVIEW).toContain('<div role="status" aria-live="polite" className="flex h-full flex-col items-center justify-center gap-4 bg-surface-2 px-6">')
    expect(PDF_PREVIEW).toContain('<span aria-hidden="true" className="h-3 w-3 animate-spin')
  })

  it('is wired with extracted PDF text in each preview surface', () => {
    expect(EDIT_PAGE).toContain('accessibleText={extractedPdfText}')
    expect(TRY_PAGE).toContain('accessibleText={stream.extractedPdfText}')
    expect(OPTIMIZE_PAGE).toContain('accessibleText={stream.extractedPdfText}')
    expect(COVER_LETTER_PAGE).toContain('accessibleText={stream.extractedPdfText}')
    expect(BUILDER_PAGE).toContain('accessibleText={extractedText ?? null}')
  })
})

describe('design panel control accessibility', () => {
  it('labels each design group and exposes pressed state on option buttons', () => {
    expect(DESIGN_PANEL).toContain('role="group" aria-labelledby="design-font-family-label"')
    expect(DESIGN_PANEL).toContain('role="group" aria-labelledby="design-accent-color-label"')
    expect(DESIGN_PANEL).toContain('role="group" aria-labelledby="design-font-size-label"')
    expect(DESIGN_PANEL).toContain('role="group" aria-labelledby="design-margins-label"')
    expect(DESIGN_PANEL).toContain('aria-pressed={active}')
    expect(DESIGN_PANEL).toContain('aria-pressed={fontSize === s}')
    expect(DESIGN_PANEL).toContain('aria-pressed={margin === value}')
    expect(DESIGN_PANEL).toContain('aria-label={label}')
    expect(DESIGN_PANEL).not.toContain('focus:outline-none')
  })
})
