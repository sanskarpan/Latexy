import { createElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { changelog } from '@/data/changelog'
import UpdatesContent from '@/app/updates/UpdatesContent'
import {
    CHANGELOG_CLICK_EVENT,
    CHANGELOG_VIEW_EVENT,
    isAllowedChangelogEntryId,
    trackChangelogEvent,
} from '@/lib/analytics/changelog'

function stubWindow(consent: string | null) {
    const storage = new Map<string, string>()
    if (consent) storage.set('latexy-analytics-consent', consent)
    vi.stubGlobal('window', {
        localStorage: {
            getItem: (key: string) => storage.get(key) ?? null,
            setItem: (key: string, value: string) => storage.set(key, value),
            removeItem: (key: string) => storage.delete(key),
        },
    })
    return storage
}

describe('changelog stable entry ids', () => {
    const ids = changelog.map(entry => entry.id)

    it('gives every entry a unique stable slug matching the server allowlist', () => {
        expect(new Set(ids).size).toBe(ids.length)
        for (const id of ids) {
            expect(id).toMatch(/^[a-z0-9][a-z0-9-]{0,63}$/)
            expect(isAllowedChangelogEntryId(id)).toBe(true)
        }
        expect(isAllowedChangelogEntryId('not-a-changelog-entry')).toBe(false)
        expect(isAllowedChangelogEntryId(null)).toBe(false)
    })
})

describe('changelog analytics helper', () => {
    afterEach(() => {
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('emits nothing before consent or after denial and never resolves the fingerprint early', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)
        const getFingerprint = vi.fn(() => {
            window.localStorage.setItem('latexy_device_fp', 'fp_must_not_exist')
            return 'fp_must_not_exist'
        })

        const missingStorage = stubWindow(null)
        expect(
            trackChangelogEvent({
                event: 'view',
                entryId: 'ats-score-card-page-count',
                getFingerprint,
            }),
        ).toBe(false)
        expect(fetchMock).not.toHaveBeenCalled()
        expect(getFingerprint).not.toHaveBeenCalled()
        expect(missingStorage.has('latexy_device_fp')).toBe(false)

        const deniedStorage = stubWindow('denied')
        expect(
            trackChangelogEvent({
                event: 'click',
                entryId: 'overleaf-style-studio-rebuild',
                getFingerprint,
            }),
        ).toBe(false)
        expect(fetchMock).not.toHaveBeenCalled()
        expect(getFingerprint).not.toHaveBeenCalled()
        expect(deniedStorage.has('latexy_device_fp')).toBe(false)
    })

    it('posts only the action, allowlisted entry id and device fingerprint in the body after consent', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)
        stubWindow('granted')

        expect(
            trackChangelogEvent({
                event: 'view',
                entryId: 'ats-score-card-page-count',
                fingerprint: 'fp_test_2161',
            }),
        ).toBe(true)

        expect(fetchMock).toHaveBeenCalledTimes(1)
        const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
        expect(url).toMatch(/\/analytics\/track\/changelog$/)
        expect(url).not.toContain('?')
        expect(url).not.toContain('event=')
        expect(url).not.toContain('entry_id=')
        expect(url).not.toContain('device_fingerprint=')
        expect(init.method).toBe('POST')
        expect(init.credentials).toBe('include')
        expect(init.keepalive).toBe(true)
        const body = JSON.parse(String(init.body)) as Record<string, unknown>
        expect(body).toEqual({
            event: 'view',
            entry_id: 'ats-score-card-page-count',
            device_fingerprint: 'fp_test_2161',
        })
        expect(Object.keys(body).sort()).toEqual([
            'device_fingerprint',
            'entry_id',
            'event',
        ])
        const serialized = JSON.stringify(body).toLowerCase()
        for (const forbidden of ['email', 'title', 'content', 'prompt', 'points', 'user_agent', 'ip']) {
            expect(serialized).not.toContain(forbidden)
        }
        expect(CHANGELOG_VIEW_EVENT).toBe('changelog_viewed')
    })

    it('resolves the lazy fingerprint only after consent and keeps it out of the URL', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)
        const storage = stubWindow('granted')
        const getFingerprint = vi.fn(() => {
            storage.set('latexy_device_fp', 'fp_lazy_2161')
            return 'fp_lazy_2161'
        })

        expect(
            trackChangelogEvent({
                event: 'click',
                entryId: 'overleaf-style-studio-rebuild',
                getFingerprint,
            }),
        ).toBe(true)
        expect(getFingerprint).toHaveBeenCalledTimes(1)
        expect(storage.get('latexy_device_fp')).toBe('fp_lazy_2161')
        const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
        expect(url).toMatch(/\/analytics\/track\/changelog$/)
        expect(url).not.toContain('fp_lazy_2161')
        expect(JSON.parse(String(init.body))).toEqual({
            event: 'click',
            entry_id: 'overleaf-style-studio-rebuild',
            device_fingerprint: 'fp_lazy_2161',
        })
    })

    it('rejects unknown entry ids and non-allowlisted events', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)
        stubWindow('granted')

        expect(
            trackChangelogEvent({ event: 'click', entryId: 'attacker-entry' }),
        ).toBe(false)
        expect(
            trackChangelogEvent({
                event: 'purchase' as 'click',
                entryId: 'ats-score-card-page-count',
            }),
        ).toBe(false)
        expect(fetchMock).not.toHaveBeenCalled()
        expect(CHANGELOG_CLICK_EVENT).toBe('changelog_item_clicked')
    })
})

describe('updates page remains server/static with a thin client tracker', () => {
    it('renders every changelog entry and link server-side with analytics disabled', () => {
        const raw = renderToStaticMarkup(createElement(UpdatesContent, { staticFallback: true }))
        const html = raw.replace(/&amp;/g, '&')
        for (const entry of changelog) {
            expect(html).toContain(entry.title)
            expect(html).toContain(`data-changelog-entry-id="${entry.id}"`)
            expect(html).toContain(entry.date)
        }
        expect(html).toContain('data-changelog-entry-link')
        expect(html).toContain('href="/try"')
        expect(html).toContain('href="/byok"')
        expect(raw).not.toContain('device_fingerprint')
    })
})
