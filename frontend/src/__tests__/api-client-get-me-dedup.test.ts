import { afterEach, beforeEach, describe, expect, test, vi } from 'vitest'

/**
 * /me is fetched by several independent mount-time consumers (theme, account
 * role, spell-check, ...). Only concurrent reads for the same authenticated
 * session may share a request; results must never outlive the request, cross a
 * token/session change, or cache failures.
 */

const ME_A = {
  id: 'user-a',
  email: 'a@example.com',
  plan: 'free',
  role: 'user',
  preferences: { theme: 'dark' },
}

const ME_B = {
  id: 'user-b',
  email: 'b@example.com',
  plan: 'pro',
  role: 'admin',
  preferences: { theme: 'light' },
}

function jsonResponse(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { 'Content-Type': 'application/json' },
  })
}

function mockFetch() {
  const fetchMock = vi.fn()
  vi.stubGlobal('fetch', fetchMock)
  return fetchMock
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

async function flushMicrotasks(): Promise<void> {
  for (let i = 0; i < 10; i += 1) await Promise.resolve()
}

async function loadBrowserApiClient() {
  vi.resetModules()
  vi.stubGlobal('window', { location: { href: 'http://localhost/' } })
  vi.stubGlobal('document', { cookie: '' })
  const mod = await import('../lib/api-client')
  return mod.apiClient
}

beforeEach(() => {
  vi.useFakeTimers()
})

afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.resetModules()
})

describe('ApiClient getMe in-flight deduplication', () => {
  test('coalesces concurrent no-context getMe calls into one request', async () => {
    const pendingResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => pendingResponse.promise)
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    const first = client.getMe()
    const second = client.getMe()
    await flushMicrotasks()

    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock.mock.calls[0]?.[0]).toMatch(/\/me$/)
    const headers = fetchMock.mock.calls[0]?.[1].headers as Record<string, string>
    expect(headers.Authorization).toBe('Bearer token-a')

    pendingResponse.resolve(jsonResponse(ME_A))
    await expect(first).resolves.toEqual(ME_A)
    await expect(second).resolves.toEqual(ME_A)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  test('coalesces equivalent account-context reads with no-context reads under the same token', async () => {
    const pendingResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => pendingResponse.promise)
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    const withContext = client.getMe({
      authToken: 'token-a',
      isCurrent: () => true,
    })
    const withoutContext = client.getMe()
    await flushMicrotasks()

    expect(fetchMock).toHaveBeenCalledTimes(1)

    // A stale account context must still be rejected before dispatch, without
    // cancelling or joining the shared in-flight request.
    await expect(client.getMe({
      authToken: 'token-a',
      isCurrent: () => false,
    })).rejects.toThrow('Account request context changed before dispatch')
    expect(fetchMock).toHaveBeenCalledTimes(1)

    pendingResponse.resolve(jsonResponse(ME_A))
    await expect(withContext).resolves.toEqual(ME_A)
    await expect(withoutContext).resolves.toEqual(ME_A)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  test('a stale account context rejects only its caller when it initiated the shared request', async () => {
    const pendingResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => pendingResponse.promise)
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')
    let isCurrent = true

    const contextual = client.getMe({
      authToken: 'token-a',
      isCurrent: () => isCurrent,
    })
    const contextualRejected = expect(contextual).rejects.toThrow('Account request context changed before dispatch')
    const plain = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    isCurrent = false
    pendingResponse.resolve(jsonResponse(ME_A))
    await contextualRejected
    await expect(plain).resolves.toEqual(ME_A)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  test('a stale account context rejects only a joining caller without poisoning the shared request', async () => {
    const pendingResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => pendingResponse.promise)
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')
    let isCurrent = true

    const plain = client.getMe()
    const contextual = client.getMe({
      authToken: 'token-a',
      isCurrent: () => isCurrent,
    })
    const contextualRejected = expect(contextual).rejects.toThrow('Account request context changed before dispatch')
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    isCurrent = false
    pendingResponse.resolve(jsonResponse(ME_A))
    await contextualRejected
    await expect(plain).resolves.toEqual(ME_A)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  test('does not share an in-flight getMe request across a tenant change', async () => {
    const oldResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => oldResponse.promise)
    fetchMock.mockResolvedValueOnce(jsonResponse(ME_A))
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')
    client.setTenantSlug('tenant-a')

    const oldRead = client.getMe()
    const oldSettled = Promise.allSettled([oldRead])
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    client.setTenantSlug('tenant-b')
    const newRead = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    const newHeaders = fetchMock.mock.calls[1]?.[1].headers as Record<string, string>
    expect(newHeaders['X-Tenant-Slug']).toBe('tenant-b')
    await expect(newRead).resolves.toEqual(ME_A)

    oldResponse.resolve(jsonResponse(ME_A))
    const [oldResult] = await oldSettled
    expect(oldResult.status).toBe('rejected')
    if (oldResult.status === 'rejected') {
      expect((oldResult.reason as Error).message).toMatch(/Account request context changed/)
    }
  })

  test('reissues a fresh request after A→B→A and rejects the detached old A response', async () => {
    const firstAResponse = deferred<Response>()
    const responseB = deferred<Response>()
    const secondAResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock
      .mockImplementationOnce(() => firstAResponse.promise)
      .mockImplementationOnce(() => responseB.promise)
      .mockImplementationOnce(() => secondAResponse.promise)
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    const oldA = client.getMe()
    const oldASettled = Promise.allSettled([oldA])
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    client.setAuthToken('token-b')
    const readB = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(2)

    responseB.resolve(jsonResponse(ME_B))
    await expect(readB).resolves.toEqual(ME_B)

    client.setAuthToken('token-a')
    const freshA = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(3)

    secondAResponse.resolve(jsonResponse(ME_A))
    await expect(freshA).resolves.toEqual(ME_A)

    firstAResponse.resolve(jsonResponse(ME_A))
    const [oldResult] = await oldASettled
    expect(oldResult.status).toBe('rejected')
    if (oldResult.status === 'rejected') {
      expect((oldResult.reason as Error).message).toMatch(/Account request context changed/)
    }

    const authHeaders = fetchMock.mock.calls.map((call) => (
      (call[1].headers as Record<string, string>).Authorization
    ))
    expect(authHeaders).toEqual(['Bearer token-a', 'Bearer token-b', 'Bearer token-a'])
  })

  test('holds concurrent getMe calls behind the auth gate, then coalesces them', async () => {
    const fetchMock = mockFetch()
    fetchMock.mockResolvedValueOnce(jsonResponse(ME_A))
    const client = await loadBrowserApiClient()

    const first = client.getMe()
    const second = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).not.toHaveBeenCalled()

    client.setAuthToken('token-gated')
    await expect(Promise.all([first, second])).resolves.toEqual([ME_A, ME_A])

    expect(fetchMock).toHaveBeenCalledTimes(1)
    const headers = fetchMock.mock.calls[0]?.[1].headers as Record<string, string>
    expect(headers.Authorization).toBe('Bearer token-gated')
  })

  test('does not share an in-flight getMe request across an auth token change', async () => {
    const oldResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => oldResponse.promise)
    fetchMock.mockResolvedValueOnce(jsonResponse(ME_B))
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    const oldRead = client.getMe()
    const oldSettled = Promise.allSettled([oldRead])
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    client.setAuthToken('token-b')
    const newRead = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    const newHeaders = fetchMock.mock.calls[1]?.[1].headers as Record<string, string>
    expect(newHeaders.Authorization).toBe('Bearer token-b')
    await expect(newRead).resolves.toEqual(ME_B)

    oldResponse.resolve(jsonResponse(ME_A))
    const [oldResult] = await oldSettled
    expect(oldResult.status).toBe('rejected')
    if (oldResult.status === 'rejected') {
      expect(oldResult.reason).toBeInstanceOf(Error)
      expect((oldResult.reason as Error).message).toMatch(/Account request context changed/)
    }
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  test('does not reuse an in-flight authenticated getMe request after logout', async () => {
    const oldResponse = deferred<Response>()
    const fetchMock = mockFetch()
    fetchMock.mockImplementationOnce(() => oldResponse.promise)
    fetchMock.mockResolvedValueOnce(jsonResponse({ id: 'anonymous', preferences: {} }))
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    const oldRead = client.getMe()
    const oldSettled = Promise.allSettled([oldRead])
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(1)

    client.setAuthToken(null)
    const anonymousRead = client.getMe()
    await flushMicrotasks()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    const anonymousHeaders = fetchMock.mock.calls[1]?.[1].headers as Record<string, string>
    expect(anonymousHeaders.Authorization).toBeUndefined()
    await expect(anonymousRead).resolves.toEqual({ id: 'anonymous', preferences: {} })

    oldResponse.resolve(jsonResponse(ME_A))
    const [oldResult] = await oldSettled
    expect(oldResult.status).toBe('rejected')
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  test('clears a failed in-flight getMe request so callers reject identically and retries refetch', async () => {
    const fetchMock = mockFetch()
    fetchMock.mockRejectedValueOnce(new Error('network down'))
    fetchMock.mockResolvedValueOnce(jsonResponse(ME_A))
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    const results = await Promise.allSettled([client.getMe(), client.getMe()])
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(results[0].status).toBe('rejected')
    expect(results[1].status).toBe('rejected')
    if (results[0].status === 'rejected' && results[1].status === 'rejected') {
      expect(results[0].reason).toBe(results[1].reason)
      expect((results[0].reason as Error).message).toBe('network down')
    }
    await flushMicrotasks()

    await expect(client.getMe()).resolves.toEqual(ME_A)
    expect(fetchMock).toHaveBeenCalledTimes(2)
  })

  test('does not cache getMe after it settles', async () => {
    const updated = { ...ME_A, preferences: { theme: 'light' as const } }
    const fetchMock = mockFetch()
    fetchMock.mockResolvedValueOnce(jsonResponse(ME_A))
    fetchMock.mockResolvedValueOnce(jsonResponse(updated))
    const client = await loadBrowserApiClient()
    client.setAuthToken('token-a')

    await expect(client.getMe()).resolves.toEqual(ME_A)
    await expect(client.getMe()).resolves.toEqual(updated)

    expect(fetchMock).toHaveBeenCalledTimes(2)
  })
})
