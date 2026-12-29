import { readFileSync } from 'node:fs'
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

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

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
}

describe('changelog stable entry ids', () => {
    const ids = changelog.map(entry => entry.id)

    it('gives every entry a unique stable slug matching the server allowlist', () => {
        expect(ids).toEqual([
            'ats-score-card-page-count',
            'onboarding-workspace-redesign',
            'overleaf-style-studio-rebuild',
            'guided-optimization-project-import',
            'admin-control-plane',
            'production-readiness-layer',
            'premium-frontend-system',
            'expanded-job-event-streaming',
            'byok-provider-enhancements',
        ])
        expect(new Set(ids).size).toBe(ids.length)
        for (const id of ids) {
            expect(id).toMatch(/^[a-z0-9][a-z0-9-]{0,63}$/)
            expect(isAllowedChangelogEntryId(id)).toBe(true)
        }
        expect(isAllowedChangelogEntryId('not-a-changelog-entry')).toBe(false)
        expect(isAllowedChangelogEntryId(null)).toBe(false)
    })

    it('only links entries to real marketing routes', () => {
        const allowedRoutes = new Set(['/', '/try', '/byok'])
        for (const entry of changelog) {
            if (entry.href) expect(allowedRoutes.has(entry.href)).toBe(true)
        }
        expect(changelog.find(entry => entry.id === 'overleaf-style-studio-rebuild')?.href).toBe('/try')
        expect(changelog.find(entry => entry.id === 'byok-provider-enhancements')?.href).toBe('/byok')
        // Entries without a real destination stay unlinked rather than fabricating clicks.
        expect(changelog.find(entry => entry.id === 'admin-control-plane')?.href).toBeUndefined()
    })
})

describe('changelog analytics helper', () => {
    afterEach(() => {
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    it('emits nothing before consent or after denial', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)

        stubWindow(null)
        expect(
            trackChangelogEvent({ event: 'view', entryId: 'ats-score-card-page-count' }),
        ).toBe(false)
        expect(fetchMock).not.toHaveBeenCalled()

        stubWindow('denied')
        expect(
            trackChangelogEvent({ event: 'click', entryId: 'overleaf-style-studio-rebuild' }),
        ).toBe(false)
        expect(fetchMock).not.toHaveBeenCalled()
    })

    it('posts only the action, allowlisted entry id and device fingerprint after consent', () => {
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
        expect(url).toContain('/analytics/track/changelog?')
        expect(url).toContain('event=view')
        expect(url).toContain('entry_id=ats-score-card-page-count')
        expect(url).toContain('device_fingerprint=fp_test_2161')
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
    const updates = read('../app/updates/UpdatesContent.tsx')
    const page = read('../app/updates/page.tsx')
    const loading = read('../app/updates/loading.tsx')
    const tracker = read('../components/analytics/ChangelogTracker.tsx')

    it('keeps UpdatesContent server-compatible and mounted by page and loading fallback', () => {
        expect(updates.slice(0, 80)).not.toContain("'use client'")
        expect(updates).not.toContain('useEffect')
        expect(updates).not.toContain('useState')
        expect(page).toContain("import UpdatesContent from './UpdatesContent'")
        expect(loading).toContain('<UpdatesContent staticFallback />')
        expect(updates).toContain('<ChangelogTracker />')
        expect(updates).toContain('data-changelog-entry-id={item.id}')
        expect(updates).toContain('data-changelog-entry-link')
        expect(updates).toContain('item.href ?')
    })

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

    it('uses a consent-gated client tracker with one-shot view and delegated click tracking', () => {
        expect(tracker.slice(0, 40)).toContain("'use client'")
        expect(tracker).toContain('[data-changelog-entry-id]')
        expect(tracker).toContain('IntersectionObserver')
        expect(tracker).toContain('document.addEventListener(\'click\', onClick)')
        expect(tracker).toContain('a[data-changelog-entry-link]')
        expect(tracker).toContain("event: 'view'")
        expect(tracker).toContain("event: 'click'")
        expect(tracker).toContain('sentViews.has(entryId)')
        expect(tracker).toContain('sentClicks.has(entryId)')
        expect(tracker).toContain('ANALYTICS_CONSENT_EVENT')
        expect(tracker).toContain('readAnalyticsConsent()')
        expect(tracker).not.toContain('dangerouslySetInnerHTML')
    })
})

describe('admin changelog adoption surface', () => {
    const adminPage = read('../app/admin/page.tsx')
    const component = read('../components/admin/AdminChangelogAdoption.tsx')
    const apiClient = read('../lib/api-client.ts')

    it('is mounted in the admin Analytics tab only', () => {
        expect(adminPage).toContain(
            "import AdminChangelogAdoption from '@/components/admin/AdminChangelogAdoption'",
        )
        const analyticsTab = adminPage.slice(
            adminPage.indexOf("tab === 'analytics'"),
            adminPage.indexOf("tab === 'operations'"),
        )
        expect(analyticsTab).toContain('<AdminChangelogAdoption />')
        const supportTabs = adminPage.slice(
            adminPage.indexOf('const SUPPORT_TABS'),
            adminPage.indexOf('const ADMIN_TABS'),
        )
        expect(supportTabs).not.toContain("id: 'analytics'")
        expect(apiClient).toContain('getAdminChangelogAdoption')
        expect(apiClient).toContain('/admin/analytics/changelog${suffix}')
        expect(apiClient).toContain('AdminChangelogAdoptionResponse')
    })

    it('shows per-entry views, unique visitors, click-through, date range and feature adoption', () => {
        expect(component).toContain('Changelog adoption')
        expect(component).toContain('Views')
        expect(component).toContain('Unique visitors')
        expect(component).toContain('Clicks')
        expect(component).toContain('Click-through')
        expect(component).toContain('Feature adoption')
        expect(component).toContain('getAdminChangelogAdoption')
        expect(component).toContain('start_date: from || undefined')
        expect(component).toContain('end_date: to || undefined')
        expect(component).toContain('include_internal: includeInternal')
        expect(component).toContain('Suppressed (<5 viewers)')
        expect(component).toContain('Not instrumented')
        expect(component).toContain('Not mapped to a feature')
    })

    it('documents the aggregate/privacy boundary and never renders identifiers', () => {
        expect(component).toContain('Consent-gated views')
        expect(component).toContain('Entries with one to four')
        expect(component).toContain('unique visitors are suppressed')
        expect(component).toContain('no user id, device fingerprint, email, IP address, user agent')
        expect(component).toContain('same-window')
        expect(component).not.toContain('row.user_id')
        expect(component).not.toContain('row.device_fingerprint')
        expect(component).not.toContain('row.email')
        expect(component).not.toContain('dangerouslySetInnerHTML')
    })
})
