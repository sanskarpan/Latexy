import { execFileSync, spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { afterAll, beforeAll, describe, expect, it } from 'vitest'

// Vercel convention: exit 0 skips the build, exit 1 runs it.
const script = resolve(__dirname, '../../scripts/vercel-ignore-build.mjs')

let root = ''
let work = ''
const sha: Record<string, string> = {}

function git(cwd: string, ...args: string[]) {
    return execFileSync('git', args, { cwd, encoding: 'utf8' }).trim()
}

function commit(name: string, files: Record<string, string>) {
    for (const [file, content] of Object.entries(files)) {
        mkdirSync(dirname(join(work, file)), { recursive: true })
        writeFileSync(join(work, file), content)
    }
    git(work, 'add', '-A')
    git(work, 'commit', '-q', '-m', name)
    sha[name] = git(work, 'rev-parse', 'HEAD')
}

function run(env: Record<string, string>) {
    return spawnSync('node', [script], {
        cwd: work,
        env: {
            ...process.env,
            VERCEL_ENV: 'preview',
            VERCEL_GIT_PREVIOUS_SHA: '',
            VERCEL_GIT_COMMIT_SHA: '',
            VERCEL_GIT_COMMIT_REF: '',
            VERCEL_GIT_COMMIT_MESSAGE: '',
            VERCEL_PREVIEW_BUILDS: 'all',
            ...env,
        },
    }).status
}

function between(from: string, to: string, extra: Record<string, string> = {}) {
    return run({ VERCEL_GIT_PREVIOUS_SHA: sha[from], VERCEL_GIT_COMMIT_SHA: sha[to], ...extra })
}

beforeAll(() => {
    root = mkdtempSync(join(tmpdir(), 'vercel-ignore-'))
    work = join(root, 'work')
    mkdirSync(work)
    git(work, 'init', '-q', '-b', 'main')
    git(work, 'config', 'user.email', 't@example.com')
    git(work, 'config', 'user.name', 't')
    commit('base', { 'frontend/src/app.ts': 'a', 'README.md': 'r' })
    commit('backend', { 'backend/app/main.py': 'x', 'docs/a.md': 'x', '.github/c.yml': 'z' })
    commit('tests', { 'frontend/e2e/a.spec.ts': 'x', 'frontend/playwright.config.ts': 'x' })
    commit('unit-tests', {
        'frontend/src/__tests__/x.test.ts': 'x',
        'frontend/src/__tests__/helper.ts': 'h',
        'frontend/src/lib/y.test.ts': 'y',
        'frontend/src/components/z.test.tsx': 'z',
        'frontend/vitest.config.ts': 'v',
    })
    commit('frontend', { 'frontend/src/app.ts': 'b' })
    commit('lock', { 'pnpm-lock.yaml': 'l' })
    commit('patch', { 'patches/x.patch': 'p' })
    commit('public-legal', {
        'frontend/public/legal/privacy-policy.md': 'privacy',
        'frontend/public/legal/terms-of-service.md': 'terms',
    })
})

afterAll(() => rmSync(root, { recursive: true, force: true }))

describe('frontend vercel-ignore-build', () => {
    it('skips backend, docs, CI and frontend test-only changes', () => {
        expect(between('base', 'backend')).toBe(0)
        expect(between('backend', 'tests')).toBe(0)
        expect(between('base', 'tests')).toBe(0)
    })

    it('skips frontend unit-test files, helpers and test config', () => {
        expect(between('tests', 'unit-tests')).toBe(0)
        expect(between('base', 'unit-tests')).toBe(0)
    })

    it('builds when a frontend source file changed anywhere in the range', () => {
        expect(between('tests', 'frontend')).toBe(1)
        expect(between('base', 'frontend')).toBe(1)
    })

    it('builds when workspace install inputs changed', () => {
        expect(between('frontend', 'lock')).toBe(1)
        expect(between('lock', 'patch')).toBe(1)
    })

    it('builds when build-time public assets including legal markdown change', () => {
        expect(between('patch', 'public-legal')).toBe(1)
    })

    it('applies the path rule to production too', () => {
        expect(between('base', 'backend', { VERCEL_ENV: 'production' })).toBe(0)
        expect(between('base', 'frontend', { VERCEL_ENV: 'production' })).toBe(1)
    })

    it('skips every preview unless VERCEL_PREVIEW_BUILDS=all', () => {
        const env = { VERCEL_PREVIEW_BUILDS: '' }
        expect(between('base', 'frontend', env)).toBe(0)
        expect(between('base', 'frontend', { ...env, VERCEL_GIT_COMMIT_REF: 'preview/x' })).toBe(0)
        expect(
            between('base', 'frontend', { ...env, VERCEL_GIT_COMMIT_MESSAGE: 'x [preview]' })
        ).toBe(0)
        expect(between('base', 'frontend', { VERCEL_PREVIEW_BUILDS: 'all' })).toBe(1)
    })

    it('builds manual deployments, first builds and unknown SHAs', () => {
        expect(run({})).toBe(1)
        expect(run({ VERCEL_GIT_COMMIT_SHA: sha.backend })).toBe(1)
        expect(
            run({ VERCEL_GIT_PREVIOUS_SHA: '0'.repeat(40), VERCEL_GIT_COMMIT_SHA: sha.backend })
        ).toBe(1)
        expect(run({ VERCEL_ENV: 'production', VERCEL_GIT_COMMIT_SHA: sha.backend })).toBe(1)
    })

    it('skips an empty diff', () => {
        expect(between('frontend', 'frontend')).toBe(0)
    })
})
