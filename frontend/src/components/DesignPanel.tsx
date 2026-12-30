'use client'

import { useEffect, useRef, useState } from 'react'
import { RotateCcw, AlertTriangle } from 'lucide-react'
import {
  LATEX_FONTS,
  isHostedFontAvailable,
  extractFontFromPreamble,
  extractAccentColorFromPreamble,
  extractFontSizeFromPreamble,
  extractMarginsFromPreamble,
  setFontInPreamble,
  setAccentColorInPreamble,
  removeAccentColorFromPreamble,
  setFontSizeInPreamble,
  setMarginsInPreamble,
} from '@/lib/latex-preamble'

// ─── Preset accent colors ────────────────────────────────────────────────────

const PRESET_COLORS: { hex: string; label: string }[] = [
  { hex: '6B46C1', label: 'Violet' },
  { hex: '2563EB', label: 'Blue' },
  { hex: '0891B2', label: 'Cyan' },
  { hex: '059669', label: 'Emerald' },
  { hex: '65A30D', label: 'Lime' },
  { hex: 'CA8A04', label: 'Amber' },
  { hex: 'EA580C', label: 'Orange' },
  { hex: 'DC2626', label: 'Red' },
  { hex: 'DB2777', label: 'Pink' },
  { hex: '7C3AED', label: 'Purple' },
  { hex: '0F172A', label: 'Slate' },
  { hex: '374151', label: 'Gray' },
]

// ─── Props ───────────────────────────────────────────────────────────────────

interface DesignPanelProps {
  currentLatex: string
  onPreambleChange: (newLatex: string) => void
  onTriggerCompile?: () => void
}

// ─── Component ───────────────────────────────────────────────────────────────

export default function DesignPanel({
  currentLatex,
  onPreambleChange,
  onTriggerCompile,
}: DesignPanelProps) {
  // Always have a ref to the latest latex so event handlers don't go stale
  const latexRef = useRef(currentLatex)
  useEffect(() => {
    latexRef.current = currentLatex
  }, [currentLatex])

  // Local UI state — initialized once from parsed preamble
  const [selectedFont, setSelectedFont] = useState(() =>
    extractFontFromPreamble(currentLatex)
  )
  const [accentColor, setAccentColor] = useState(
    () => extractAccentColorFromPreamble(currentLatex) ?? '6B46C1'
  )
  const [hasAccentDefined, setHasAccentDefined] = useState(
    () => extractAccentColorFromPreamble(currentLatex) !== null
  )
  const [fontSize, setFontSize] = useState(() =>
    extractFontSizeFromPreamble(currentLatex)
  )
  const [margin, setMargin] = useState(() =>
    extractMarginsFromPreamble(currentLatex)
  )
  const [showResetConfirm, setShowResetConfirm] = useState(false)

  // ── Handlers ─────────────────────────────────────────────────────────────

  function applyAndCompile(newLatex: string) {
    latexRef.current = newLatex
    onPreambleChange(newLatex)
    onTriggerCompile?.()
  }

  function handleFontChange(fontName: string) {
    const font = LATEX_FONTS.find((f) => f.name === fontName)
    if (!font || !isHostedFontAvailable(font)) return
    setSelectedFont(fontName)
    const newLatex = setFontInPreamble(
      latexRef.current,
      font?.package ?? null,
      font?.command ?? null
    )
    applyAndCompile(newLatex)
  }

  function handleAccentColorChange(hex: string) {
    setAccentColor(hex)
    const newLatex = setAccentColorInPreamble(latexRef.current, hex)
    setHasAccentDefined(true)
    applyAndCompile(newLatex)
  }

  function handleFontSizeChange(size: '10pt' | '11pt' | '12pt') {
    setFontSize(size)
    const newLatex = setFontSizeInPreamble(latexRef.current, size)
    applyAndCompile(newLatex)
  }

  function handleMarginChange(m: string) {
    setMargin(m)
    const newLatex = setMarginsInPreamble(latexRef.current, m)
    applyAndCompile(newLatex)
  }

  function handleReset() {
    setShowResetConfirm(false)
    let newLatex = latexRef.current
    // Reset font → Computer Modern
    newLatex = setFontInPreamble(newLatex, null, null)
    setSelectedFont('Computer Modern')
    // Reset font size → 11pt
    newLatex = setFontSizeInPreamble(newLatex, '11pt')
    setFontSize('11pt')
    // Reset margins → 0.75in
    newLatex = setMarginsInPreamble(newLatex, '0.75in')
    setMargin('0.75in')
    // Remove accent color if present
    if (extractAccentColorFromPreamble(newLatex)) {
      newLatex = removeAccentColorFromPreamble(newLatex)
      setHasAccentDefined(false)
      setAccentColor('6B46C1')
    }
    applyAndCompile(newLatex)
  }

  // ── Section header ────────────────────────────────────────────────────────

  function SectionLabel({ label, id }: { label: string; id?: string }) {
    return (
      <p id={id} className="text-[10px] font-semibold uppercase tracking-[0.14em] text-fg-3">
        {label}
      </p>
    )
  }

  // ─── Render ─────────────────────────────────────────────────────────────

  return (
    <div className="flex h-full flex-col overflow-y-auto scrollbar-subtle">
      <div className="space-y-6 p-4">

        {/* ── Font Family ────────────────────────────────────────────── */}
        <div role="group" aria-labelledby="design-font-family-label" className="space-y-2">
          <SectionLabel label="Font Family" id="design-font-family-label" />
          <div
            className="max-h-[200px] overflow-y-auto rounded-[var(--radius-lg)] border border-line bg-surface-2"
          >
            {/* Serif group */}
            <div role="group" aria-label="Serif fonts" className="px-2 pt-2 pb-1">
              <p aria-hidden="true" className="text-[9px] font-semibold uppercase tracking-[0.16em] text-fg-3 px-1 mb-1">
                Serif
              </p>
              {LATEX_FONTS.filter((f) => f.category === 'serif').map((font) => (
                <FontRow
                  key={font.name}
                  font={font}
                  active={selectedFont === font.name}
                  onClick={() => handleFontChange(font.name)}
                  available={isHostedFontAvailable(font)}
                />
              ))}
            </div>

            {/* Sans-serif group */}
            <div role="group" aria-label="Sans-Serif fonts" className="border-t border-line px-2 pt-2 pb-1">
              <p aria-hidden="true" className="text-[9px] font-semibold uppercase tracking-[0.16em] text-fg-3 px-1 mb-1">
                Sans-Serif
              </p>
              {LATEX_FONTS.filter((f) => f.category === 'sans-serif').map((font) => (
                <FontRow
                  key={font.name}
                  font={font}
                  active={selectedFont === font.name}
                  onClick={() => handleFontChange(font.name)}
                  available={isHostedFontAvailable(font)}
                />
              ))}
            </div>

            {/* Monospace group */}
            <div role="group" aria-label="Monospace fonts" className="border-t border-line px-2 pt-2 pb-2">
              <p aria-hidden="true" className="text-[9px] font-semibold uppercase tracking-[0.16em] text-fg-3 px-1 mb-1">
                Monospace
              </p>
              {LATEX_FONTS.filter((f) => f.category === 'monospace').map((font) => (
                <FontRow
                  key={font.name}
                  font={font}
                  active={selectedFont === font.name}
                  onClick={() => handleFontChange(font.name)}
                  available={isHostedFontAvailable(font)}
                />
              ))}
            </div>
          </div>
          {!isHostedFontAvailable(
            LATEX_FONTS.find((font) => font.name === selectedFont) ?? LATEX_FONTS[0]
          ) && (
            <div role="status" className="rounded-[var(--radius-md)] border border-warn/30 bg-warn/10 px-2.5 py-2 text-[10px] leading-4 text-warn">
              This document uses a legacy font that is unavailable in the hosted compiler. Choose
              an enabled font to replace it before compiling.
            </div>
          )}
        </div>

        {/* ── Accent Color ───────────────────────────────────────────── */}
        <div role="group" aria-labelledby="design-accent-color-label" className="space-y-2">
          <SectionLabel label="Accent Color" id="design-accent-color-label" />
          <div role="group" aria-label="Accent color swatches" className="flex flex-wrap gap-1.5">
            {PRESET_COLORS.map(({ hex, label }) => (
              <button
                key={hex}
                type="button"
                title={label}
                aria-label={label}
                aria-pressed={accentColor.toUpperCase() === hex}
                onClick={() => handleAccentColorChange(hex)}
                className="relative h-6 w-6 rounded-full transition-transform hover:scale-110 focus-visible:ring-2 focus-visible:ring-accent focus-visible:ring-offset-2 focus-visible:ring-offset-bg"
                style={{ backgroundColor: `#${hex}` }}
              >
                {accentColor.toUpperCase() === hex && (
                  <span aria-hidden="true" className="absolute inset-0 rounded-full ring-2 ring-fg ring-offset-1 ring-offset-bg" />
                )}
              </button>
            ))}

            {/* Custom color picker */}
            <label
              title="Custom color"
              className="relative flex h-6 w-6 cursor-pointer items-center justify-center rounded-full border border-line bg-surface-2 transition hover:brightness-110 focus-within:ring-2 focus-within:ring-accent focus-within:ring-offset-2 focus-within:ring-offset-bg"
            >
              <span aria-hidden="true" className="text-[10px] text-fg-3">+</span>
              <input
                type="color"
                aria-label="Custom accent color"
                value={`#${accentColor}`}
                onChange={(e) => {
                  const hex = e.target.value.replace('#', '')
                  handleAccentColorChange(hex)
                }}
                className="absolute inset-0 h-full w-full cursor-pointer rounded-full opacity-0"
              />
            </label>
          </div>

          {!hasAccentDefined && (
            <div className="flex items-start gap-1.5 rounded-[var(--radius-md)] bg-warn/10 px-2.5 py-2 text-[10px] text-warn ring-1 ring-warn/20">
              <AlertTriangle size={11} aria-hidden="true" className="mt-px shrink-0" />
              <span>
                No <code className="opacity-70">\definecolor&#123;accent&#125;</code> found. Applying will
                add it — it only affects templates that use this color.
              </span>
            </div>
          )}
        </div>

        {/* ── Font Size ──────────────────────────────────────────────── */}
        <div role="group" aria-labelledby="design-font-size-label" className="space-y-2">
          <SectionLabel label="Base Font Size" id="design-font-size-label" />
          <div className="grid grid-cols-3 gap-1 rounded-[var(--radius-lg)] border border-line bg-surface-2 p-1">
            {(['10pt', '11pt', '12pt'] as const).map((s) => (
              <button
                key={s}
                type="button"
                aria-pressed={fontSize === s}
                onClick={() => handleFontSizeChange(s)}
                className={`rounded-[var(--radius-md)] py-2 text-[11px] font-medium transition ${
                  fontSize === s
                    ? 'bg-accent-soft text-accent-strong ring-1 ring-accent'
                    : 'text-fg-3 hover:text-fg-2'
                }`}
              >
                {s}
              </button>
            ))}
          </div>
        </div>

        {/* ── Margins ────────────────────────────────────────────────── */}
        <div role="group" aria-labelledby="design-margins-label" className="space-y-2">
          <SectionLabel label="Margins" id="design-margins-label" />
          <div className="grid grid-cols-3 gap-1 rounded-[var(--radius-lg)] border border-line bg-surface-2 p-1">
            {([
              { label: 'Tight', value: '0.5in' },
              { label: 'Normal', value: '0.75in' },
              { label: 'Spacious', value: '1in' },
            ] as const).map(({ label, value }) => (
              <button
                key={value}
                type="button"
                aria-pressed={margin === value}
                onClick={() => handleMarginChange(value)}
                className={`rounded-[var(--radius-md)] py-2 text-[11px] font-medium transition ${
                  margin === value
                    ? 'bg-accent-soft text-accent-strong ring-1 ring-accent'
                    : 'text-fg-3 hover:text-fg-2'
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          <p className="text-[10px] text-fg-3">
            {margin === '0.5in'
              ? '0.5 in — compact, maximizes content area'
              : margin === '0.75in'
              ? '0.75 in — standard resume margin'
              : '1 in — spacious, suits shorter resumes'}
          </p>
        </div>

        {/* ── Reset ──────────────────────────────────────────────────── */}
        <div className="border-t border-line pt-4">
          {showResetConfirm ? (
            <div className="rounded-[var(--radius-lg)] border border-err/20 bg-err/5 p-3 space-y-2">
              <p className="text-[11px] text-err">
                Reset to Computer Modern, 11pt, 0.75in margins, and remove accent color?
              </p>
              <div className="flex gap-2">
                <button
                  type="button"
                  onClick={handleReset}
                  className="rounded-[var(--radius-md)] bg-err/20 px-3 py-1.5 text-[11px] font-semibold text-err ring-1 ring-err/30 transition hover:bg-err/30"
                >
                  Reset
                </button>
                <button
                  type="button"
                  onClick={() => setShowResetConfirm(false)}
                  className="rounded-[var(--radius-md)] px-3 py-1.5 text-[11px] text-fg-3 transition hover:text-fg-2"
                >
                  Cancel
                </button>
              </div>
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setShowResetConfirm(true)}
              className="flex items-center gap-1.5 text-[11px] text-fg-3 transition hover:text-fg-2"
            >
              <RotateCcw size={11} aria-hidden="true" />
              Reset to defaults
            </button>
          )}
        </div>
      </div>
    </div>
  )
}

// ─── FontRow ─────────────────────────────────────────────────────────────────

function FontRow({
  font,
  active,
  onClick,
  available,
}: {
  font: (typeof LATEX_FONTS)[number]
  active: boolean
  onClick: () => void
  available: boolean
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      disabled={!available}
      title={available ? undefined : 'Unavailable in the hosted compiler'}
      className={`flex w-full items-center gap-2 rounded-[var(--radius-md)] px-2 py-1.5 text-left transition ${
        active
          ? 'bg-accent-soft text-accent-strong'
          : available
            ? 'text-fg-3 hover:bg-surface-2 hover:text-fg'
            : 'cursor-not-allowed text-fg-disabled line-through'
      }`}
    >
      <span
        className="min-w-0 flex-1 truncate text-[12px]"
        style={{ fontFamily: font.webPreview }}
      >
        {font.name}
      </span>
      {active && (
        <span aria-hidden="true" className="h-1.5 w-1.5 shrink-0 rounded-full bg-accent" />
      )}
      {!available && <span className="shrink-0 text-[9px] no-underline">Unavailable</span>}
    </button>
  )
}
