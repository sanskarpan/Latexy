// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const mockState = vi.hoisted(() => {
    const state = {
        initCalls: [] as Array<{ key: string; config: Record<string, unknown> }>,
        captured: [] as Array<{ event: string; properties?: Record<string, unknown> }>,
    }
    const client: Record<string, unknown> = {
        init: (key: string, config: Record<string, unknown>) => {
            state.initCalls.push({ key, config })
            const loaded = config.loaded as ((ph: unknown) => void) | undefined
            loaded?.(client)
        },
        capture: (event: string, properties?: Record<string, unknown>) => {
            state.captured.push({ event, properties })
        },
        opt_in_capturing: () => undefined,
        opt_out_capturing: () => undefined,
        startSessionRecording: () => undefined,
        stopSessionRecording: () => undefined,
        startExceptionAutocapture: () => undefined,
        stopExceptionAutocapture: () => undefined,
        register: () => undefined,
        reset: () => undefined,
    }
    return { state, client }
})

vi.mock('posthog-js', () => ({ default: mockState.client }))

beforeEach(() => {
    vi.resetModules()
    vi.stubEnv('NEXT_PUBLIC_POSTHOG_KEY', 'phc_test_changelog_defer')
    vi.stubEnv('NEXT_PUBLIC_POSTHOG_HOST', 'https://posthog.invalid')
    localStorage.clear()
    mockState.state.initCalls.length = 0
    mockState.state.captured.length = 0
})

afterEach(() => {
    vi.unstubAllEnvs()
    localStorage.clear()
})

describe('captureAnalyticsEventWhenReady', () => {
    it('initializes the client and captures an early first-load event instead of dropping it', async () => {
        localStorage.setItem('latexy-analytics-consent', 'granted')
        const posthog = await import('@/lib/analytics/posthog')

        const captured = await posthog.captureAnalyticsEventWhenReady('changelog_viewed', {
            entry_id: 'ats-score-card-page-count',
            surface: 'updates',
        })

        expect(captured).toBe(true)
        expect(mockState.state.initCalls).toHaveLength(1)
        expect(mockState.state.captured).toEqual([
            {
                event: 'changelog_viewed',
                properties: {
                    entry_id: 'ats-score-card-page-count',
                    surface: 'updates',
                },
            },
        ])
    })

    it('does not initialize or capture without granted consent', async () => {
        localStorage.setItem('latexy-analytics-consent', 'denied')
        const posthog = await import('@/lib/analytics/posthog')

        const captured = await posthog.captureAnalyticsEventWhenReady('changelog_viewed', {
            entry_id: 'ats-score-card-page-count',
            surface: 'updates',
        })

        expect(captured).toBe(false)
        expect(mockState.state.initCalls).toHaveLength(0)
        expect(mockState.state.captured).toHaveLength(0)
    })
})
