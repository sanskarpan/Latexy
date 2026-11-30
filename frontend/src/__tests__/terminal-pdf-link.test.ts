import { afterEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '../lib/api-client'
import {
  TERMINAL_PDF_EXPIRY_SKEW_SECONDS,
  loadTerminalPdfBlob,
  selectTerminalPdfFields,
  selectTerminalPdfUrl,
} from '../lib/terminal-pdf-link'

const NOW = 1_800_000_000
const FRESH_EXPIRY = NOW + 300
const EXPIRED_EXPIRY = NOW - 1

const EVENT_URL = 'https://r2.example.com/render/event.pdf?X-Amz-Signature=event-secret'
const STATE_URL = 'https://r2.example.com/render/state.pdf?X-Amz-Signature=state-secret'
const RESULT_URL = 'https://r2.example.com/render/result.pdf?X-Amz-Signature=result-secret'

function pdfBlob(): Blob {
  return new Blob([new TextEncoder().encode('%PDF-1.7\n% terminal pdf fixture\n')], { type: 'application/pdf' })
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('selectTerminalPdfUrl', () => {
  it('accepts a fresh absolute http(s) URL', () => {
    expect(selectTerminalPdfUrl({ pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY }, NOW)).toBe(EVENT_URL)
  })

  it('rejects an expired URL', () => {
    expect(selectTerminalPdfUrl({ pdf_url: EVENT_URL, pdf_url_expires_at: EXPIRED_EXPIRY }, NOW)).toBeNull()
  })

  it('stops using a URL inside the expiry skew window', () => {
    expect(selectTerminalPdfUrl(
      { pdf_url: EVENT_URL, pdf_url_expires_at: NOW + TERMINAL_PDF_EXPIRY_SKEW_SECONDS - 1 },
      NOW,
    )).toBeNull()
  })

  it.each([
    ['relative path', '/api/v1/jobs/job-1/pdf'],
    ['javascript scheme', 'javascript:alert(1)'],
    ['data scheme', 'data:application/pdf;base64,JVBERi0='],
    ['empty value', '   '],
    ['non-string value', 42],
  ])('rejects a malformed URL (%s)', (_label, pdfUrl) => {
    expect(selectTerminalPdfUrl({ pdf_url: pdfUrl as unknown as string, pdf_url_expires_at: FRESH_EXPIRY }, NOW)).toBeNull()
  })

  it('rejects a malformed expiry instead of guessing freshness', () => {
    expect(selectTerminalPdfUrl(
      { pdf_url: EVENT_URL, pdf_url_expires_at: 'soon' as unknown as number },
      NOW,
    )).toBeNull()
  })
})

describe('selectTerminalPdfFields', () => {
  it('prefers the terminal event URL over state and result', () => {
    const selected = selectTerminalPdfFields([
      { pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY },
      { pdf_url: STATE_URL, pdf_url_expires_at: FRESH_EXPIRY },
      { pdf_url: RESULT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], NOW)
    expect(selected).toEqual({ pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY })
  })

  it('uses the state URL when the event did not carry one', () => {
    const selected = selectTerminalPdfFields([
      { pdf_url: null, pdf_url_expires_at: null },
      { pdf_url: STATE_URL, pdf_url_expires_at: FRESH_EXPIRY },
      { pdf_url: RESULT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], NOW)
    expect(selected?.pdf_url).toBe(STATE_URL)
  })

  it('uses the result URL when only the REST result carried one', () => {
    const selected = selectTerminalPdfFields([
      undefined,
      { pdf_url: null },
      { pdf_url: RESULT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], NOW)
    expect(selected?.pdf_url).toBe(RESULT_URL)
  })

  it('skips an expired event URL and prefers a fresh state URL', () => {
    const selected = selectTerminalPdfFields([
      { pdf_url: EVENT_URL, pdf_url_expires_at: EXPIRED_EXPIRY },
      { pdf_url: STATE_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], NOW)
    expect(selected?.pdf_url).toBe(STATE_URL)
  })

  it('returns null when every source is missing, malformed, or expired', () => {
    expect(selectTerminalPdfFields([
      { pdf_url: EVENT_URL, pdf_url_expires_at: EXPIRED_EXPIRY },
      { pdf_url: '/download/job-1', pdf_url_expires_at: FRESH_EXPIRY },
      { pdf_url: STATE_URL, pdf_url_expires_at: 'later' as unknown as number },
      null,
    ], NOW)).toBeNull()
  })
})

describe('loadTerminalPdfBlob', () => {
  it('prefers the terminal event URL and never calls the stable download route', async () => {
    const fetchPdfFromUrl = vi.fn().mockResolvedValue(pdfBlob())
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    const blob = await loadTerminalPdfBlob('job-1', [
      { pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    expect(await blob.text()).toContain('%PDF-')
    expect(fetchPdfFromUrl).toHaveBeenCalledWith(EVENT_URL, undefined)
    expect(downloadPdf).not.toHaveBeenCalled()
  })

  it('prefers a state/result URL when the terminal event did not carry one', async () => {
    const fetchPdfFromUrl = vi.fn().mockResolvedValue(pdfBlob())
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    await loadTerminalPdfBlob('job-1', [
      { pdf_url: null, pdf_url_expires_at: null },
      { pdf_url: STATE_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    expect(fetchPdfFromUrl).toHaveBeenCalledWith(STATE_URL, undefined)
    expect(downloadPdf).not.toHaveBeenCalled()
  })

  it('falls back to the stable route for an expired URL', async () => {
    const fetchPdfFromUrl = vi.fn().mockResolvedValue(pdfBlob())
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    await loadTerminalPdfBlob('job-1', [
      { pdf_url: EVENT_URL, pdf_url_expires_at: EXPIRED_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    expect(fetchPdfFromUrl).not.toHaveBeenCalled()
    expect(downloadPdf).toHaveBeenCalledWith('job-1', undefined)
  })

  it('falls back to the stable route when the URL is missing', async () => {
    const fetchPdfFromUrl = vi.fn().mockResolvedValue(pdfBlob())
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    await loadTerminalPdfBlob('job-1', [
      { pdf_url: null, pdf_url_expires_at: null },
      undefined,
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    expect(fetchPdfFromUrl).not.toHaveBeenCalled()
    expect(downloadPdf).toHaveBeenCalledWith('job-1', undefined)
  })

  it('falls back to the stable route when the URL is malformed', async () => {
    const fetchPdfFromUrl = vi.fn().mockResolvedValue(pdfBlob())
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    await loadTerminalPdfBlob('job-1', [
      { pdf_url: 'not a URL', pdf_url_expires_at: FRESH_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    expect(fetchPdfFromUrl).not.toHaveBeenCalled()
    expect(downloadPdf).toHaveBeenCalledWith('job-1', undefined)
  })

  it('falls back transparently when the browser cannot fetch the signed URL (for example R2 CORS)', async () => {
    const fetchPdfFromUrl = vi.fn().mockRejectedValue(new TypeError('Failed to fetch'))
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    const blob = await loadTerminalPdfBlob('job-1', [
      { pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    expect(await blob.text()).toContain('%PDF-')
    expect(fetchPdfFromUrl).toHaveBeenCalled()
    expect(downloadPdf).toHaveBeenCalledWith('job-1', undefined)
  })

  it('propagates an abort instead of silently starting the stable download', async () => {
    const abortError = new DOMException('Aborted', 'AbortError')
    const fetchPdfFromUrl = vi.fn().mockRejectedValue(abortError)
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())
    const signal = new AbortController().signal

    await expect(loadTerminalPdfBlob('job-1', [
      { pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, signal, nowSeconds: NOW })).rejects.toThrow('Aborted')

    expect(downloadPdf).not.toHaveBeenCalled()
  })

  it('never logs or reports the signed URL on a fallback', async () => {
    const logs = ['log', 'info', 'warn', 'error', 'debug'] as const
    const spies = logs.map((method) => vi.spyOn(console, method).mockImplementation(() => {}))
    const fetchPdfFromUrl = vi.fn().mockRejectedValue(new Error('signed URL rejected'))
    const downloadPdf = vi.fn().mockResolvedValue(pdfBlob())

    await loadTerminalPdfBlob('job-1', [
      { pdf_url: EVENT_URL, pdf_url_expires_at: FRESH_EXPIRY },
    ], { fetchPdfFromUrl, downloadPdf, nowSeconds: NOW })

    for (const spy of spies) {
      for (const call of spy.mock.calls) {
        expect(JSON.stringify(call)).not.toContain(EVENT_URL)
        expect(JSON.stringify(call)).not.toContain('event-secret')
      }
    }
  })
})

describe('apiClient.fetchPdfFromUrl', () => {
  it('fetches without API credentials or trace headers and validates the PDF signature', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(pdfBlob(), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)

    const blob = await apiClient.fetchPdfFromUrl(EVENT_URL)

    expect(await blob.text()).toContain('%PDF-')
    expect(fetchMock).toHaveBeenCalledWith(EVENT_URL, expect.objectContaining({
      credentials: 'omit',
      cache: 'no-store',
      referrerPolicy: 'no-referrer',
    }))
    expect(fetchMock.mock.calls[0][1]).not.toHaveProperty('headers')
  })

  it('does not include the signed URL in an HTTP error', async () => {
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {})
    const consoleWarn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 403 })))

    let message = ''
    try {
      await apiClient.fetchPdfFromUrl(EVENT_URL)
    } catch (error) {
      message = error instanceof Error ? error.message : String(error)
    }

    expect(message).toContain('403')
    expect(message).not.toContain(EVENT_URL)
    expect(message).not.toContain('event-secret')
    expect(consoleError).not.toHaveBeenCalled()
    expect(consoleWarn).not.toHaveBeenCalled()
  })

  it('rejects a 200 response that is not a PDF', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('<html>not a pdf</html>', { status: 200 })))

    await expect(apiClient.fetchPdfFromUrl(EVENT_URL)).rejects.toThrow(/not a PDF/)
  })
})
