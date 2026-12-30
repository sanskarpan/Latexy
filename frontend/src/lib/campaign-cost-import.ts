/**
 * Bounded, dependency-free parser for the Growth admin campaign-cost import.
 *
 * Expected CSV columns (no header required; a header row is skipped):
 * campaign,source,period_start,period_end,spend_minor,currency,notes
 *
 * Values are validated with the same allowlist shape as the backend so a
 * pasted row cannot smuggle free text, an email/URL, or an unbounded batch.
 * Notes may contain commas when quoted with double quotes.
 */

import { isSupportedCurrency } from './currency'

export const MAX_CAMPAIGN_COST_IMPORT_ROWS = 100
export const CAMPAIGN_COST_LABEL_MAX_LENGTH = 64
export const CAMPAIGN_COST_LABEL_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._~+-]{0,63}$/
export const CAMPAIGN_COST_MAX_SPEND_MINOR = 1_000_000_000_000_000
export const CAMPAIGN_COST_CURRENCY_PATTERN = /^[A-Za-z]{3}$/
export const CAMPAIGN_COST_NOTES_MAX_LENGTH = 500

export interface CampaignCostImportRow {
  campaign: string
  source: string | null
  period_start: string
  period_end: string
  spend_minor: number
  currency: string
  notes: string | null
}

export interface CampaignCostCsvParseResult {
  rows: CampaignCostImportRow[]
  errors: string[]
}

function splitCsvLine(line: string): string[] {
  const cells: string[] = []
  let current = ''
  let quoted = false
  for (let index = 0; index < line.length; index += 1) {
    const character = line[index]
    if (character === '"') {
      if (quoted && line[index + 1] === '"') {
        current += '"'
        index += 1
      } else {
        quoted = !quoted
      }
      continue
    }
    if (character === ',' && !quoted) {
      cells.push(current.trim())
      current = ''
      continue
    }
    current += character
  }
  if (quoted) {
    throw new Error('unterminated quoted cell')
  }
  cells.push(current.trim())
  return cells
}

function isValidIsoDate(value: string): boolean {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  if (!match) return false
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const parsed = new Date(Date.UTC(year, month - 1, day))
  return (
    parsed.getUTCFullYear() === year &&
    parsed.getUTCMonth() === month - 1 &&
    parsed.getUTCDate() === day
  )
}

function normalizeLabel(
  value: string,
  field: string,
): { value: string; error?: string } {
  if (!CAMPAIGN_COST_LABEL_PATTERN.test(value) || value.length > CAMPAIGN_COST_LABEL_MAX_LENGTH) {
    return {
      value: '',
      error: `${field} must be 1-${CAMPAIGN_COST_LABEL_MAX_LENGTH} letters, digits, or ._~+-`,
    }
  }
  return { value: value.toLowerCase() }
}

export function parseCampaignCostCsv(text: string): CampaignCostCsvParseResult {
  const rows: CampaignCostImportRow[] = []
  const errors: string[] = []
  const lines = text.replace(/\r\n/g, '\n').split('\n')

  for (let lineIndex = 0; lineIndex < lines.length; lineIndex += 1) {
    const raw = lines[lineIndex].trim()
    if (!raw) continue
    if (
      rows.length === 0 &&
      errors.length === 0 &&
      raw.toLowerCase().startsWith('campaign,')
    ) {
      continue
    }
    if (rows.length >= MAX_CAMPAIGN_COST_IMPORT_ROWS) {
      errors.push(`Import is limited to ${MAX_CAMPAIGN_COST_IMPORT_ROWS} rows`)
      break
    }

    let cells: string[]
    try {
      cells = splitCsvLine(raw)
    } catch {
      errors.push(`row ${lineIndex + 1}: malformed CSV quoting`)
      continue
    }
    if (cells.length < 6 || cells.length > 7) {
      errors.push(`row ${lineIndex + 1}: expected 6-7 columns`)
      continue
    }

    const [campaignRaw, sourceRaw, periodStart, periodEnd, spendRaw, currencyRaw, notesRaw] =
      cells
    const campaign = normalizeLabel(campaignRaw, 'campaign')
    if (campaign.error) {
      errors.push(`row ${lineIndex + 1}: ${campaign.error}`)
      continue
    }
    if (sourceRaw) {
      const source = normalizeLabel(sourceRaw, 'source')
      if (source.error) {
        errors.push(`row ${lineIndex + 1}: ${source.error}`)
        continue
      }
    }
    if (!isValidIsoDate(periodStart) || !isValidIsoDate(periodEnd)) {
      errors.push(`row ${lineIndex + 1}: periods must be YYYY-MM-DD dates`)
      continue
    }
    if (periodEnd < periodStart) {
      errors.push(`row ${lineIndex + 1}: period_end must be on or after period_start`)
      continue
    }
    const periodDays =
      (Date.parse(`${periodEnd}T00:00:00Z`) - Date.parse(`${periodStart}T00:00:00Z`)) /
      86_400_000
    if (periodDays > 366) {
      errors.push(`row ${lineIndex + 1}: cost period cannot exceed 366 days`)
      continue
    }
    if (!/^[1-9]\d*$/.test(spendRaw)) {
      errors.push(`row ${lineIndex + 1}: spend_minor must be a positive integer`)
      continue
    }
    const spendMinor = Number(spendRaw)
    if (!Number.isSafeInteger(spendMinor) || spendMinor > CAMPAIGN_COST_MAX_SPEND_MINOR) {
      errors.push(`row ${lineIndex + 1}: spend_minor exceeds the supported maximum`)
      continue
    }
    const currency = (currencyRaw || 'INR').toUpperCase()
    if (
      !CAMPAIGN_COST_CURRENCY_PATTERN.test(currency) ||
      currency === 'XXX' ||
      !isSupportedCurrency(currency)
    ) {
      errors.push(
        `row ${lineIndex + 1}: currency must be a supported three-letter ISO-4217 code`,
      )
      continue
    }
    const notes = notesRaw ? notesRaw.replace(/\s+/g, ' ').trim() : ''
    if (notes.length > CAMPAIGN_COST_NOTES_MAX_LENGTH) {
      errors.push(`row ${lineIndex + 1}: notes cannot exceed ${CAMPAIGN_COST_NOTES_MAX_LENGTH} characters`)
      continue
    }
    const sourceNormalized = sourceRaw ? sourceRaw.toLowerCase() : null
    rows.push({
      campaign: campaign.value,
      source: sourceNormalized,
      period_start: periodStart,
      period_end: periodEnd,
      spend_minor: spendMinor,
      currency,
      notes: notes || null,
    })
  }

  if (rows.length === 0 && errors.length === 0) {
    errors.push('Paste at least one cost row')
  }
  return { rows, errors }
}
