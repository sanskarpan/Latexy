import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin academic CV and publication funnel surface', () => {
    const page = read('../app/admin/page.tsx')
    const component = read('../components/admin/AdminAcademicFunnel.tsx')
    const apiClient = read('../lib/api-client.ts')
    const publicationsPanel = read('../components/PublicationsPanel.tsx')
    const referencesPanel = read('../components/ReferencesPanel.tsx')

    it('is wired into the product section from a dedicated component', () => {
        expect(page).toContain(
            "import AdminAcademicFunnel from '@/components/admin/AdminAcademicFunnel'"
        )
        expect(page).toContain('<AdminAcademicFunnel />')
        expect(component).toContain('Academic CV and publication adoption funnel')
        expect(component).toContain('getAdminAcademicFunnel')
        expect(apiClient).toContain('/admin/analytics/academic-funnel')
        expect(apiClient).toContain('AdminAcademicFunnelResponse')
    })

    it('renders all funnel stages, ORCID failures and post-conversion outcomes', () => {
        expect(component).toContain('Academic CV creates')
        expect(component).toContain('Detection hits')
        expect(component).toContain('conversions to industry')
        expect(component).toContain('Forced conversions')
        expect(component).toContain('ORCID imports')
        expect(component).toContain('Failed ORCID fetches')
        expect(component).toContain('Publication inserts')
        expect(component).toContain('Post-conversion outcomes')
        expect(component).toContain('Optimized')
        expect(component).toContain('Compiled')
        expect(apiClient).toContain('failed_fetches')
        expect(apiClient).toContain('forced_count')
        expect(apiClient).toContain('variants_optimized')
        expect(apiClient).toContain('template_category')
    })

    it('documents period filters, template/category breakdowns, suppression and privacy', () => {
        expect(component).toContain('Template category')
        expect(component).toContain('BreakdownTable')
        expect(component).toContain('Five-user')
        expect(component).toContain('complementary suppression')
        expect(component).toContain('suppressed_segments')
        expect(component).toContain('aggregate counts only')
        expect(component).toContain('publication titles')
        expect(component).toContain('ORCID iDs')
        expect(component).toContain('identities are never returned')
        expect(component).not.toContain('latex_content')
        expect(component).not.toContain('user_id')
        expect(component).not.toContain('resume_id')
        expect(component).not.toContain('orcid_id')
    })

    it('instruments publication inserts without sending publication content', () => {
        expect(publicationsPanel).toContain("apiClient.trackEvent('publication_inserted'")
        expect(publicationsPanel).toContain('publication_count: selected.length')
        expect(referencesPanel).toContain("apiClient.trackEvent('publication_inserted'")
        expect(referencesPanel).toContain("surface: 'references'")
        expect(publicationsPanel).not.toContain('orcid_id: orcidId')
        expect(publicationsPanel).not.toContain('title: pub.title')
    })
})
