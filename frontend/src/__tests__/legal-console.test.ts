import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('legal counsel console', () => {
    const page = read('../app/legal/page.tsx')
    const consoleSource = read('../components/legal/LegalConsole.tsx')
    const header = read('../components/GlobalHeader.tsx')
    const apiClient = read('../lib/api-client.ts')
    const adminGdpr = read('../components/admin/AdminGdpr.tsx')

    it('is isolated to verified legal accounts and linked only for legal', () => {
        expect(page).toContain("if (role !== 'legal')")
        expect(page).toContain('require a verified account with the legal role')
        expect(page).toContain('Admin and support accounts cannot access this console.')
        expect(header).toContain("const canOpenLegal = accountRole === 'legal'")
        expect(header).toContain('href="/legal"')
        expect(header).not.toContain("accountRole === 'admin' || accountRole === 'legal'")
    })

    it('covers case creation/detail, scoped holds, release, exports, revoke and one-time download', () => {
        expect(consoleSource).toContain('createLegalCase')
        expect(consoleSource).toContain('getLegalCase')
        expect(consoleSource).toContain('placeLegalHold')
        expect(consoleSource).toContain('releaseLegalHold')
        expect(consoleSource).toContain('createLegalCaseExport')
        expect(consoleSource).toContain('revokeLegalCaseExport')
        expect(consoleSource).toContain('downloadLegalCaseExport')
        expect(consoleSource).toContain('Chain of custody')
        expect(consoleSource).toContain('One-time download token (shown once)')
        expect(consoleSource).toContain('Only a SHA-256 hash is stored')
        expect(consoleSource).toContain('X-Legal-Export-Token')
        expect(apiClient).toContain("headers: { 'X-Legal-Export-Token': token }")
        expect(apiClient).toContain('/legal/cases/')
        expect(apiClient).toContain('/legal/holds/')
        expect(apiClient).toContain('/legal/case-exports/')
        expect(apiClient).toContain('/revoke')
        expect(apiClient).toContain('/download')
    })

    it('removes legal hold controls and API calls from the admin GDPR panel', () => {
        expect(adminGdpr).not.toContain('getAdminGdprLegalHolds')
        expect(adminGdpr).not.toContain('placeAdminGdprLegalHold')
        expect(adminGdpr).not.toContain('releaseAdminGdprLegalHold')
        expect(adminGdpr).not.toContain('Place hold')
        expect(adminGdpr).not.toContain('/admin/gdpr/legal-holds')
        expect(apiClient).not.toContain('/admin/gdpr/legal-holds')
    })
})
