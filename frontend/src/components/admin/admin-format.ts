import {
  currencyExponent,
  isSupportedCurrency,
  normalizeCurrencyCode,
} from '../../lib/currency'

export const numberFormatter = new Intl.NumberFormat('en-IN')

export function formatNumber(value: number | null | undefined): string {
  return numberFormatter.format(Number.isFinite(value ?? NaN) ? Number(value) : 0)
}

export function formatMoney(
  value: number | null | undefined,
  currency: string | null | undefined = 'INR',
  maximumFractionDigits?: number,
): string {
  // Provider rows created before multi-currency support may carry a null code.
  // Intl.NumberFormat throws on an invalid currency, which would blank the whole
  // admin panel; fall back to the ledger's primary currency instead.
  const normalized = normalizeCurrencyCode(currency)
  const code = isSupportedCurrency(normalized) ? normalized : 'INR'
  const digits = maximumFractionDigits ?? currencyExponent(code)
  return new Intl.NumberFormat('en-IN', {
    style: 'currency',
    currency: code,
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  }).format(Number.isFinite(value ?? NaN) ? Number(value) : 0)
}

/** Format an integer minor-unit amount using the currency's ISO exponent. */
export function formatMinorMoney(
  minor: number | null | undefined,
  currency: string | null | undefined,
): string {
  if (minor == null || !Number.isFinite(minor)) return '—'
  const normalized = normalizeCurrencyCode(currency)
  const code = isSupportedCurrency(normalized) ? normalized : 'INR'
  return formatMoney(minor / 10 ** currencyExponent(code), code)
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '—' : date.toLocaleString()
}

export function shortId(value: string | null | undefined, length = 10): string {
  if (!value) return '—'
  return value.length > length ? `${value.slice(0, length)}…` : value
}

export function summarize(value: unknown, maxLength = 160): string {
  if (value == null) return '—'
  let text: string
  try {
    text = typeof value === 'string' ? value : JSON.stringify(value)
  } catch {
    text = String(value)
  }
  return text.length > maxLength ? `${text.slice(0, maxLength)}…` : text
}

export function percentage(value: number, total: number): string {
  if (!Number.isFinite(value) || !Number.isFinite(total) || total <= 0) return '0.0%'
  return `${((value / total) * 100).toFixed(1)}%`
}
