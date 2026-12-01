import { existsSync, readFileSync, readdirSync } from 'node:fs'
import { dirname, join, relative, sep } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

function read(relativePath: string) {
  return readFileSync(new URL(relativePath, import.meta.url), 'utf8')
}

const workspace = read('../app/workspace/page.tsx')
const admin = read('../app/admin/page.tsx')
const workspaces = read('../app/workspaces/page.tsx')
const apiClient = read('../lib/api-client.ts')

const APP_DIR = fileURLToPath(new URL('../app', import.meta.url))
const SRC_DIR = fileURLToPath(new URL('..', import.meta.url))
const COMPONENTS_DIR = join(SRC_DIR, 'components')

function walk(directory: string, predicate: (file: string) => boolean): string[] {
  return readdirSync(directory, { withFileTypes: true }).flatMap((entry) => {
    const file = join(directory, entry.name)
    if (entry.isDirectory()) return walk(file, predicate)
    return predicate(file) ? [file] : []
  })
}

function routePattern(pageFile: string): string {
  const segments = relative(APP_DIR, dirname(pageFile))
    .split(sep)
    .filter(Boolean)
    // Next.js route groups, e.g. (marketing), do not contribute a URL segment.
    .filter((segment) => !(segment.startsWith('(') && segment.endsWith(')')))
    .map((segment) => (segment.startsWith('[') && segment.endsWith(']') ? '*' : segment))
  return `/${segments.join('/')}`
}

function linkPatterns(text: string): string[] {
  const links: string[] = []
  for (const match of text.matchAll(/href="(\/[^"]*)"/g)) links.push(match[1])
  for (const match of text.matchAll(/href='(\/[^']*)'/g)) links.push(match[1])
  for (const match of text.matchAll(/href=\{`(\/[^`]*)`\}/g)) links.push(match[1])
  return links
}

function normalizeLink(link: string): string {
  const path = link.split('?')[0].split('#')[0].replace(/\$\{[^}]*\}/g, '*')
  return path === '' ? '/' : path
}

function linkMatchesRoute(link: string, route: string): boolean {
  const linkParts = link.split('/').filter(Boolean)
  const routeParts = route.split('/').filter(Boolean)
  return (
    linkParts.length === routeParts.length
    && routeParts.every((part, index) => part === '*' || part === linkParts[index])
  )
}

const routes = new Set(
  walk(APP_DIR, (file) => file.endsWith(`${sep}page.tsx`)).map(routePattern),
)
const shippedLinks = new Set(
  [...walk(APP_DIR, (file) => file.endsWith('.tsx')), ...walk(COMPONENTS_DIR, (file) => file.endsWith('.tsx'))]
    .flatMap((file) => linkPatterns(readFileSync(file, 'utf8')))
    .map(normalizeLink),
)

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

  it('links team workspaces from the workspace library', () => {
    expect(workspace).toContain('href="/workspaces"')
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

  it('never links a shipped surface to a missing app route', () => {
    const missing = [...shippedLinks].filter(
      (link) => ![...routes].some((route) => linkMatchesRoute(link, route)),
    )
    expect(missing).toEqual([])
  })

  it('gives every admin and workspace page an inbound link', () => {
    const orphans = [...routes].filter(
      (route) =>
        (route.startsWith('/admin') || route.startsWith('/workspace'))
        && ![...shippedLinks].some((link) => linkMatchesRoute(link, route)),
    )
    expect(orphans).toEqual([])
  })
})
