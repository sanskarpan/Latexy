import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiClient } from '../lib/api-client.js'

describe('ApiClient TUI surface hint', () => {
  let client: ApiClient

  beforeEach(() => {
    client = new ApiClient({ baseUrl: 'http://localhost:8030' })
    client.setToken('session-token')
    vi.stubGlobal('fetch', vi.fn())
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('sends X-Latexy-Client: tui on JSON requests', async () => {
    vi.mocked(fetch).mockResolvedValueOnce(
      new Response(JSON.stringify({ ok: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }),
    )
    await client.get('/me')
    const [, init] = vi.mocked(fetch).mock.calls[0]!
    const headers = new Headers(init?.headers as HeadersInit)
    expect(headers.get('X-Latexy-Client')).toBe('tui')
    expect(headers.get('Authorization')).toBe('Bearer session-token')
  })

  it('sends X-Latexy-Client: tui on binary downloads', async () => {
    vi.mocked(fetch).mockResolvedValueOnce(
      new Response(new Uint8Array([1, 2, 3]), {
        status: 200,
        headers: { 'Content-Type': 'application/pdf' },
      }),
    )
    const result = await client.getBinary('/download/job-1')
    expect(result).toEqual(Buffer.from([1, 2, 3]))
    const [, init] = vi.mocked(fetch).mock.calls[0]!
    const headers = new Headers(init?.headers as HeadersInit)
    expect(headers.get('X-Latexy-Client')).toBe('tui')
    expect(headers.get('Authorization')).toBe('Bearer session-token')
  })
})
