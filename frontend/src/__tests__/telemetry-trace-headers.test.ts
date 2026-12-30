// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { createTraceHeaders } from '../lib/telemetry'

describe('telemetry request correlation headers', () => {
  it('sends a canonical UUID request id that backend middleware can retain', () => {
    const headers = createTraceHeaders()
    expect(headers['X-Request-ID']).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/,
    )
    expect(headers.traceparent).toMatch(/^00-[0-9a-f]{32}-[0-9a-f]{16}-01$/)
  })
})
