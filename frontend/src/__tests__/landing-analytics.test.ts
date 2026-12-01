import { afterEach, describe, expect, it, vi } from 'vitest'
import {
    isTrackablePath,
    landingPageKey,
    resolveDeviceClass,
    resolveLandingContext,
    trackFirstPartyPageview,
} from '@/lib/analytics/landing'

describe('landing page keys', () => {
    it('maps only known marketing paths to bounded keys', () => {
        expect(landingPageKey('/')).toBe('home')
        expect(landingPageKey('/try')).toBe('try')
        expect(landingPageKey('/pricing')).toBe('pricing')
        expect(landingPageKey('/templates/software-engineer')).toBe('templates')
        expect(landingPageKey('/resources')).toBe('resources')
        expect(landingPageKey('/platform/')).toBe('platform')
        expect(landingPageKey('/dashboard')).toBeNull()
    })

    it('excludes share, portfolio, workspace, and API surfaces', () => {
        expect(isTrackablePath('/r/secret-token')).toBe(false)
        expect(isTrackablePath('/u/sanskar')).toBe(false)
        expect(isTrackablePath('/share/token')).toBe(false)
        expect(isTrackablePath('/portfolio/person')).toBe(false)
        expect(isTrackablePath('/workspace/550e8400')).toBe(false)
        expect(isTrackablePath('/api/analytics')).toBe(false)
        expect(landingPageKey('/r/secret-token')).toBeNull()
    })
})

describe('landing device class', () => {
    it('compares mobile, tablet, and desktop from the viewport', () => {
        expect(resolveDeviceClass(390)).toBe('mobile')
        expect(resolveDeviceClass(820)).toBe('tablet')
        expect(resolveDeviceClass(1440)).toBe('desktop')
    })
})

describe('landing context', () => {
    it('leaves missing variant data missing instead of imputing a control group', () => {
        const context = resolveLandingContext('/', 390)
        expect(context.pageKey).toBe('home')
        expect(context.deviceClass).toBe('mobile')
        expect(context.experiment).toBeNull()
        expect(context.variant).toBeNull()
    })
})

describe('first-party page_view consent', () => {
    afterEach(() => {
        vi.unstubAllGlobals()
        vi.restoreAllMocks()
    })

    function stubWindow(consent: string | null) {
        const storage = new Map<string, string>()
        if (consent) storage.set('latexy-analytics-consent', consent)
        vi.stubGlobal('window', {
            innerWidth: 1440,
            localStorage: {
                getItem: (key: string) => storage.get(key) ?? null,
                setItem: (key: string, value: string) => storage.set(key, value),
                removeItem: (key: string) => storage.delete(key),
            },
            location: { search: '' },
        })
    }

    it('does not write a page_view before consent or after a denial', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)

        stubWindow(null)
        trackFirstPartyPageview({ page: 'landing', pathname: '/' })
        expect(fetchMock).not.toHaveBeenCalled()

        stubWindow('denied')
        trackFirstPartyPageview({ page: 'landing', pathname: '/' })
        expect(fetchMock).not.toHaveBeenCalled()
    })

    it('writes the canonical first-party page_view after a grant', () => {
        const fetchMock = vi.fn().mockResolvedValue({ ok: true })
        vi.stubGlobal('fetch', fetchMock)
        stubWindow('granted')

        trackFirstPartyPageview({ page: 'landing', pathname: '/' })

        expect(fetchMock).toHaveBeenCalledTimes(1)
        const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit]
        expect(url).toContain('/analytics/track/page-view?')
        expect(url).toContain('page=landing')
        expect(url).toContain('page_key=home')
        expect(init.method).toBe('POST')
        expect(init.credentials).toBe('include')
    })
})
