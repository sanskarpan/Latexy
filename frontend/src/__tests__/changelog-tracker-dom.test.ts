// @vitest-environment jsdom
import { createElement } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { act } from 'react-dom/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ChangelogTracker from '@/components/analytics/ChangelogTracker'
import { ANALYTICS_CONSENT_EVENT } from '@/lib/analytics/posthog'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

class FakeIntersectionObserver {
    static instances: FakeIntersectionObserver[] = []
    callback: IntersectionObserverCallback
    observe = vi.fn()
    unobserve = vi.fn()
    disconnect = vi.fn()

    constructor(callback: IntersectionObserverCallback) {
        this.callback = callback
        FakeIntersectionObserver.instances.push(this)
    }

    trigger(entryIds: string[]) {
        const entries = entryIds.map(entryId => {
            const target = document.querySelector<HTMLElement>(
                `[data-changelog-entry-id="${entryId}"]`,
            )
            if (!target) throw new Error(`missing entry ${entryId}`)
            return {
                isIntersecting: true,
                target,
            } as unknown as IntersectionObserverEntry
        })
        this.callback(entries, this as unknown as IntersectionObserver)
    }
}

let container: HTMLDivElement
let root: Root
let fetchMock: ReturnType<typeof vi.fn>

const ENTRY_ONE = 'ats-score-card-page-count'
const ENTRY_TWO = 'overleaf-style-studio-rebuild'

beforeEach(() => {
    localStorage.clear()
    document.body.innerHTML = `
        <article data-changelog-entry-id="${ENTRY_ONE}">
            <a href="/try" data-changelog-entry-link>Open entry one</a>
        </article>
        <article data-changelog-entry-id="${ENTRY_TWO}">
            <a href="/try" data-changelog-entry-link>Open entry two</a>
        </article>
    `
    FakeIntersectionObserver.instances = []
    vi.stubGlobal('IntersectionObserver', FakeIntersectionObserver)
    fetchMock = vi.fn().mockResolvedValue({ ok: true })
    vi.stubGlobal('fetch', fetchMock)
    container = document.createElement('div')
    document.body.appendChild(container)
    root = createRoot(container)
})

afterEach(async () => {
    await act(async () => {
        root.unmount()
    })
    container.remove()
    document.body.innerHTML = ''
    localStorage.clear()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
})

function clickFirstEntryLink() {
    const link = document.querySelector<HTMLAnchorElement>('a[data-changelog-entry-link]')
    if (!link) throw new Error('missing changelog link')
    link.addEventListener('click', event => event.preventDefault(), { once: true })
    link.click()
}

async function renderTracker() {
    await act(async () => {
        root.render(createElement(ChangelogTracker))
    })
    expect(FakeIntersectionObserver.instances).toHaveLength(1)
    return FakeIntersectionObserver.instances[0]
}

describe('ChangelogTracker consent and fingerprint behavior', () => {
    it('does not create a device fingerprint or send anything with missing consent', async () => {
        const observer = await renderTracker()

        await act(async () => {
            observer.trigger([ENTRY_ONE])
            clickFirstEntryLink()
        })

        expect(fetchMock).not.toHaveBeenCalled()
        expect(localStorage.getItem('latexy_device_fp')).toBeNull()
        expect(localStorage.length).toBe(0)
    })

    it('does not create a device fingerprint or send anything after denied consent', async () => {
        localStorage.setItem('latexy-analytics-consent', 'denied')
        const observer = await renderTracker()

        await act(async () => {
            observer.trigger([ENTRY_ONE])
            clickFirstEntryLink()
        })

        expect(fetchMock).not.toHaveBeenCalled()
        expect(localStorage.getItem('latexy_device_fp')).toBeNull()
        expect(localStorage.getItem('latexy-analytics-consent')).toBe('denied')
    })

    it('creates the fingerprint and posts body-only payloads only after granted consent', async () => {
        localStorage.setItem('latexy-analytics-consent', 'granted')
        const observer = await renderTracker()

        await act(async () => {
            observer.trigger([ENTRY_ONE])
        })

        expect(fetchMock).toHaveBeenCalledTimes(1)
        const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
        expect(url).toMatch(/\/analytics\/track\/changelog$/)
        expect(url).not.toContain('?')
        const body = JSON.parse(String(init.body)) as Record<string, string>
        expect(body.event).toBe('view')
        expect(body.entry_id).toBe(ENTRY_ONE)
        const fingerprint = localStorage.getItem('latexy_device_fp')
        expect(fingerprint).toMatch(/^fp_/)
        expect(body.device_fingerprint).toBe(fingerprint)

        await act(async () => {
            clickFirstEntryLink()
        })
        expect(fetchMock).toHaveBeenCalledTimes(2)
        const [clickUrl, clickInit] = fetchMock.mock.calls[1] as [string, RequestInit]
        expect(clickUrl).not.toContain('?')
        expect(JSON.parse(String(clickInit.body))).toEqual({
            event: 'click',
            entry_id: ENTRY_ONE,
            device_fingerprint: fingerprint,
        })
    })

    it('tracks already-visible entries after consent is granted later on the same page', async () => {
        const observer = await renderTracker()

        await act(async () => {
            observer.trigger([ENTRY_ONE])
        })
        expect(fetchMock).not.toHaveBeenCalled()
        expect(localStorage.getItem('latexy_device_fp')).toBeNull()

        await act(async () => {
            localStorage.setItem('latexy-analytics-consent', 'granted')
            window.dispatchEvent(
                new CustomEvent(ANALYTICS_CONSENT_EVENT, { detail: 'granted' }),
            )
        })

        expect(fetchMock).toHaveBeenCalledTimes(1)
        const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
        expect(url).not.toContain('?')
        const body = JSON.parse(String(init.body)) as Record<string, string>
        expect(body).toEqual({
            event: 'view',
            entry_id: ENTRY_ONE,
            device_fingerprint: localStorage.getItem('latexy_device_fp'),
        })
    })
})
