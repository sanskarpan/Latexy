import { existsSync, readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

function read(relative: string) {
  return readFileSync(new URL(relative, import.meta.url), 'utf8')
}

const workspace = read('../app/workspace/page.tsx')
const admin = read('../app/admin/page.tsx')
const workspaces = read('../app/workspaces/page.tsx')
const apiClient = read('../lib/api-client.ts')

describe('previously orphaned app pages have an inbound navigation path (#2320/#2323)', () => {
  it('links the cover-letter library from the workspace', () => {
    expect(workspace).toContain('href="/workspace/cover-letters"')
  })

  it('links batch tailor from the resume card menu', () => {
    expect(workspace).toContain('/batch-tailor`')
    expect(workspace).toContain('CapabilityGate feature="d05"')
  })

  it('links tenant administration from both the admin and team workspace surfaces', () => {
    expect(admin).toContain('href="/admin/tenant"')
    expect(workspaces).toContain('href="/admin/tenant"')
  })
})

describe('dead surfaces are removed instead of shipped as 404 links', () => {
  it('removes the unmounted HelpCenter that linked to missing pages', () => {
    expect(existsSync(new URL('../components/help/HelpCenter.tsx', import.meta.url))).toBe(false)
  })

  it('does not call the missing artifact-manifest route or unused provider-status helpers', () => {
    expect(apiClient).not.toContain('/preview/manifest')
    expect(apiClient).not.toContain('getArtifactManifest')
    expect(apiClient).not.toContain('getResumeGitHubStatus')
    expect(apiClient).not.toContain('getResumeDropboxStatus')
  })
})
