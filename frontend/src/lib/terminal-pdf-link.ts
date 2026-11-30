/**
 * Client-side handling for the additive, short-lived `pdf_url` emitted with a
 * terminal render result (#2368).
 *
 * The URL is an owner-scoped bearer capability. It is intentionally never
 * logged, attached to telemetry, or sent with API credentials. When it is
 * absent, malformed, expired, or unusable (for example the R2 bucket has no
 * CORS policy for browser fetches), callers fall back to the existing stable
 * `/download/{jobId}` route.
 */

import { apiClient } from './api-client'

export interface TerminalPdfLinkFields {
  pdf_url?: string | null
  pdf_url_expires_at?: number | null
  /** `JobStreamState` mirrors the same values in camelCase. */
  pdfUrl?: string | null
  pdfUrlExpiresAt?: number | null
}

/** Stop using a link shortly before the server's expiry to avoid a race. */
export const TERMINAL_PDF_EXPIRY_SKEW_SECONDS = 5

export interface TerminalPdfTransport {
  fetchPdfFromUrl: (url: string, signal?: AbortSignal) => Promise<Blob>
  downloadPdf: (jobId: string, signal?: AbortSignal) => Promise<Blob>
}

const defaultTransport: TerminalPdfTransport = {
  fetchPdfFromUrl: (url, signal) => apiClient.fetchPdfFromUrl(url, signal),
  downloadPdf: (jobId, signal) => apiClient.downloadPdf(jobId, signal),
}

/** Absolute http(s) URL with a host; rejects data:, blob:, javascript:, etc. */
function parseHttpUrl(value: string): URL | null {
  try {
    const parsed = new URL(value)
    if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return null
    if (!parsed.hostname) return null
    return parsed
  } catch {
    return null
  }
}

/**
 * Return a still-usable short-lived PDF URL, or null when the caller must use
 * the stable download route.
 */
export function selectTerminalPdfUrl(
  fields: TerminalPdfLinkFields | null | undefined,
  nowSeconds: number = Date.now() / 1000,
): string | null {
  const raw = typeof fields?.pdf_url === 'string' ? fields.pdf_url : fields?.pdfUrl
  if (typeof raw !== 'string') return null
  const url = raw.trim()
  if (!url || !parseHttpUrl(url)) return null

  const expiresAt = fields?.pdf_url_expires_at ?? fields?.pdfUrlExpiresAt
  if (expiresAt !== null && expiresAt !== undefined) {
    if (typeof expiresAt !== 'number' || !Number.isFinite(expiresAt) || expiresAt <= 0) return null
    if (expiresAt - TERMINAL_PDF_EXPIRY_SKEW_SECONDS <= nowSeconds) return null
  }
  return url
}

/** Pick the first usable link from event, state, then result payloads. */
export function selectTerminalPdfFields(
  sources: Array<TerminalPdfLinkFields | null | undefined>,
  nowSeconds: number = Date.now() / 1000,
): TerminalPdfLinkFields | null {
  for (const source of sources) {
    const url = selectTerminalPdfUrl(source, nowSeconds)
    if (!url) continue
    return {
      pdf_url: url,
      pdf_url_expires_at: source?.pdf_url_expires_at ?? source?.pdfUrlExpiresAt ?? null,
    }
  }
  return null
}

function isAbortError(error: unknown): boolean {
  return typeof error === 'object' && error !== null && (error as { name?: unknown }).name === 'AbortError'
}

export interface LoadTerminalPdfOptions extends Partial<TerminalPdfTransport> {
  signal?: AbortSignal
  nowSeconds?: number
}

/**
 * Fetch the terminal PDF, preferring a fresh short-lived link and falling back
 * to the stable authenticated download route on every failure mode.
 *
 * The fallback is deliberately silent: a CORS rejection, an expired signature,
 * a revoked object, or a malformed URL must all look like "load the stable
 * PDF", never like a broken viewer. Errors never contain the signed URL.
 */
export async function loadTerminalPdfBlob(
  jobId: string,
  sources: Array<TerminalPdfLinkFields | null | undefined>,
  options: LoadTerminalPdfOptions = {},
): Promise<Blob> {
  const link = selectTerminalPdfFields(sources, options.nowSeconds)
  if (link?.pdf_url) {
    try {
      return await (options.fetchPdfFromUrl ?? defaultTransport.fetchPdfFromUrl)(link.pdf_url, options.signal)
    } catch (error) {
      if (isAbortError(error)) throw error
      // Fall through to the authoritative stable route.
    }
  }
  return (options.downloadPdf ?? defaultTransport.downloadPdf)(jobId, options.signal)
}
