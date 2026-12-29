const API_BASE = process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8030'

export interface WebVitalMetric {
  id: string
  name: string
  value: number
  rating?: string
  navigationType?: string
}

type TelemetryPayload = {
  kind: 'web_vital' | 'business_event'
  name: string
  route: string
  value?: number
  unit?: string
  metadata?: Record<string, unknown>
}

function randomHex(bytes: number): string {
  const values = new Uint8Array(bytes)
  crypto.getRandomValues(values)
  return Array.from(values, (value) => value.toString(16).padStart(2, '0')).join('')
}

function createRequestUuid(): string {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      return crypto.randomUUID().toLowerCase()
    }
  } catch {
    // Fall through to a manual RFC 4122 UUID when randomUUID is unavailable.
  }
  const values = new Uint8Array(16)
  crypto.getRandomValues(values)
  values[6] = (values[6] & 0x0f) | 0x40
  values[8] = (values[8] & 0x3f) | 0x80
  const hex = Array.from(values, (value) => value.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

let fallbackTraceId: string | null = null

function getSessionTraceId(): string {
  if (typeof window === 'undefined') return '00000000000000000000000000000000'
  const key = 'latexy_trace_id'
  try {
    const existing = window.sessionStorage?.getItem(key)
    if (existing) return existing
    const traceId = randomHex(16)
    window.sessionStorage?.setItem(key, traceId)
    return traceId
  } catch {
    // Storage can be unavailable in hardened/private browser contexts. Keep a
    // stable in-memory trace ID so telemetry never blocks an application API call.
    fallbackTraceId ??= randomHex(16)
    return fallbackTraceId
  }
}

export function createTraceHeaders(): Record<string, string> {
  if (typeof window === 'undefined') return {}
  const traceId = getSessionTraceId()
  const spanId = randomHex(8)
  const requestId = createRequestUuid()
  return {
    traceparent: `00-${traceId}-${spanId}-01`,
    'X-Request-ID': requestId,
  }
}

async function sendTelemetry(payload: TelemetryPayload): Promise<void> {
  if (typeof window === 'undefined') return
  const body = JSON.stringify(payload)
  const url = `${API_BASE}/telemetry/frontend`
  const headers = {
    'Content-Type': 'application/json',
    ...createTraceHeaders(),
  }

  try {
    if (navigator.sendBeacon) {
      const blob = new Blob([body], { type: 'application/json' })
      const sent = navigator.sendBeacon(url, blob)
      if (sent) return
    }
  } catch {
    // Fallback to fetch below.
  }

  void fetch(url, {
    method: 'POST',
    headers,
    body,
    keepalive: true,
  }).catch(() => undefined)
}

export function normalizeRoute(route: string | null | undefined): string {
  if (!route) return '/unknown'
  return route.length > 128 ? route.slice(0, 128) : route
}

export function trackWebVital(metric: WebVitalMetric, route: string): void {
  void sendTelemetry({
    kind: 'web_vital',
    name: metric.name,
    route: normalizeRoute(route),
    value: metric.value,
    unit: 'ms',
    metadata: {
      id: metric.id,
      rating: metric.rating,
      navigationType: metric.navigationType,
    },
  })
}

export function trackBusinessEvent(
  name: string,
  route: string,
  metadata?: Record<string, unknown>,
): void {
  void sendTelemetry({
    kind: 'business_event',
    name,
    route: normalizeRoute(route),
    metadata,
  })
}
