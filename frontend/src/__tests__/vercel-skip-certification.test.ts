import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { spawnSync } from 'node:child_process'
import { afterEach, describe, expect, it } from 'vitest'

const script = resolve(__dirname, '../../scripts/vercel-skip-certifier.mjs')
const REQUESTED = 'b'.repeat(40)
const SERVED = 'a'.repeat(40)

const validIdentity = {
    commitSha: SERVED,
    source: 'vercel',
}
const validHeaders = [
    'HTTP/2 200',
    'content-type: application/json',
    'cache-control: no-store, max-age=0',
    '',
].join('\n')
const validStatus = {
    statuses: [
        {
            context: 'Vercel',
            state: 'success',
            description: 'Canceled by Ignored Build Step',
        },
    ],
}
const validCompare = {
    status: 'ahead',
    ahead_by: 3,
    behind_by: 0,
    files: [
        { filename: 'docs/guide.md' },
        { filename: 'packages/tui/src/cli.ts' },
        { filename: 'backend/app/api/routes.py' },
        { filename: 'frontend/src/__tests__/example.test.ts' },
    ],
}

let root = ''

afterEach(() => {
    if (root) {
        rmSync(root, { recursive: true, force: true })
        root = ''
    }
})

function certify(overrides: {
    requested?: string
    identity?: unknown
    headers?: string
    status?: unknown
    compare?: unknown
} = {}) {
    root = mkdtempSync(join(tmpdir(), 'vercel-skip-'))
    const write = (name: string, value: unknown) => {
        const path = join(root, name)
        writeFileSync(path, typeof value === 'string' ? value : JSON.stringify(value))
        return path
    }
    const certificate = join(root, 'certificate.json')
    const result = spawnSync(
        process.execPath,
        [
            script,
            '--requested-sha',
            overrides.requested ?? REQUESTED,
            '--identity-body',
            write('identity.json', overrides.identity ?? validIdentity),
            '--identity-headers',
            write('headers.txt', overrides.headers ?? validHeaders),
            '--status',
            write('status.json', overrides.status ?? validStatus),
            '--compare',
            write('compare.json', overrides.compare ?? validCompare),
            '--certificate',
            certificate,
        ],
        { encoding: 'utf8' },
    )
    let parsed: Record<string, unknown> | null = null
    try {
        parsed = JSON.parse(readFileSync(certificate, 'utf8')) as Record<string, unknown>
    } catch {
        parsed = null
    }
    return { ...result, certificate: parsed }
}

describe('Vercel source-equivalent skip certification', () => {
    it('certifies a skipped main commit when only non-build files changed since the served ancestor', () => {
        const result = certify()
        expect(result.status).toBe(0)
        expect(result.certificate).toMatchObject({
            mode: 'source_equivalent_skip',
            requested_sha: REQUESTED,
            served_sha: SERVED,
            vercel_status: 'success|Canceled by Ignored Build Step',
            changed_files: 4,
            changed_file_names: validCompare.files.map(file => file.filename),
            previous_file_names: [],
            build_relevant_files: [],
            classifier: 'frontend/scripts/vercel-build-policy.mjs',
        })
    })

    it('accepts the Vercel Not affected skip status', () => {
        const result = certify({
            status: {
                statuses: [
                    {
                        context: 'Vercel',
                        state: 'success',
                        description: 'Skipped - Not affected',
                    },
                ],
            },
        })
        expect(result.status).toBe(0)
        expect(result.certificate).toMatchObject({
            vercel_status: 'success|Skipped - Not affected',
        })
    })

    it('certifies an empty net diff between served and requested main', () => {
        const result = certify({
            compare: { status: 'ahead', ahead_by: 1, behind_by: 0, files: [] },
        })
        expect(result.status).toBe(0)
        expect(result.certificate).toMatchObject({ changed_files: 0, changed_file_names: [] })
    })

    it('rejects a skip when a frontend or workspace build input changed', () => {
        for (const filename of [
            'frontend/src/app/page.tsx',
            'frontend/scripts/vercel-ignore-build.mjs',
            'frontend/public/legal/privacy-policy.md',
            'frontend/public/legal/terms-of-service.md',
            'package.json',
            'pnpm-lock.yaml',
            'patches/x.patch',
        ]) {
            const result = certify({
                compare: {
                    status: 'ahead',
                    files: [{ filename }],
                },
            })
            expect(result.status, filename).toBe(1)
            expect(result.stderr).toContain('frontend build inputs changed')
            expect(result.certificate).toBeNull()
        }
    })

    it('explains that a lockfile-only skip needs an exact production build', () => {
        const result = certify({
            compare: {
                status: 'ahead',
                files: [{ filename: 'pnpm-lock.yaml' }],
            },
        })
        expect(result.status).toBe(1)
        expect(result.stderr).toContain('workspace lockfile changes require an exact Vercel production build')
        expect(result.certificate).toBeNull()
    })

    it('rejects a rename that moved a build input out of the frontend tree', () => {
        const result = certify({
            compare: {
                status: 'ahead',
                files: [
                    {
                        filename: 'docs/x.ts',
                        previous_filename: 'frontend/src/lib/x.ts',
                        status: 'renamed',
                    },
                ],
            },
        })
        expect(result.status).toBe(1)
        expect(result.stderr).toContain('frontend build inputs changed')
        expect(result.certificate).toBeNull()
    })

    it.each([
        ['non-Vercel identity', { identity: { ...validIdentity, source: 'build' } }],
        ['malformed identity SHA', { identity: { ...validIdentity, commitSha: 'not-a-sha' } }],
        ['requested SHA already served', { identity: { ...validIdentity, commitSha: REQUESTED } }],
        ['missing no-store header', { headers: 'HTTP/2 200\ncache-control: public, max-age=60\n' }],
        ['failed Vercel status', { status: { statuses: [{ ...validStatus.statuses[0], state: 'failure' }] } }],
        ['different Vercel cancellation', { status: { statuses: [{ ...validStatus.statuses[0], description: 'Canceled' }] } }],
        ['missing Vercel context', { status: { statuses: [{ context: 'other', state: 'success', description: 'Canceled by Ignored Build Step' }] } }],
        ['non-ancestor compare', { compare: { ...validCompare, status: 'diverged' } }],
        ['behind compare', { compare: { ...validCompare, status: 'behind' } }],
        ['identical compare', { compare: { status: 'identical', files: [] } }],
        ['truncated compare', { compare: { status: 'ahead', files: Array.from({ length: 300 }, (_, index) => ({ filename: `docs/${index}.md` })) } }],
        ['malformed compare files', { compare: { status: 'ahead' } }],
        ['malformed file entry', { compare: { status: 'ahead', files: [null] } }],
        ['malformed filename', { compare: { status: 'ahead', files: [{ filename: 'docs/\u0000.md' }] } }],
        ['malformed previous filename', { compare: { status: 'ahead', files: [{ filename: 'docs/x.ts', previous_filename: '' }] } }],
    ])('fails closed on %s', (_label, overrides) => {
        const result = certify(overrides)
        expect(result.status).toBe(1)
        expect(result.stderr).toContain('verify-vercel-skip:')
        expect(result.certificate).toBeNull()
    })

    it('rejects a malformed requested SHA', () => {
        const result = certify({ requested: 'not-a-sha' })
        expect(result.status).toBe(1)
        expect(result.certificate).toBeNull()
    })
})
