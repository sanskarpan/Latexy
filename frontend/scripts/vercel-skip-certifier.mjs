#!/usr/bin/env node
// Verify and certify a Vercel skipped production build without pretending the
// requested SHA was deployed. The live frontend must be serving an older main
// SHA, every file changed between that served SHA and the requested SHA must be
// non-build-relevant under the shared policy, and Vercel's own commit status
// must identify the exact skip type.
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname } from 'node:path'
import { buildRelevantFiles } from './vercel-build-policy.mjs'

const SHA_PATTERN = /^[0-9a-f]{40}$/
const MAX_COMPARE_FILES = 300
const VERCEL_SKIP_DESCRIPTIONS = new Set([
    'Canceled by Ignored Build Step',
    'Skipped - Not affected',
])

function fail(message) {
    console.error(`verify-vercel-skip: ${message}`)
    process.exit(1)
}

function parseArgs(argv) {
    const options = {}
    for (let index = 0; index < argv.length; index++) {
        const argument = argv[index]
        if (!['--requested-sha', '--identity-body', '--identity-headers', '--status', '--compare', '--certificate'].includes(argument)) {
            fail(`unknown option: ${argument}`)
        }
        const value = argv[++index]
        if (!value || value.startsWith('--')) fail(`missing value for ${argument}`)
        options[argument] = value
    }
    for (const required of ['--requested-sha', '--identity-body', '--identity-headers', '--status', '--compare', '--certificate']) {
        if (!options[required]) fail(`missing ${required}`)
    }
    return options
}

function readText(path, label) {
    try {
        return readFileSync(path, 'utf8')
    } catch {
        fail(`${label} could not be read`)
    }
}

function readJson(path, label) {
    const text = readText(path, label)
    try {
        const parsed = JSON.parse(text)
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('not an object')
        return parsed
    } catch {
        fail(`${label} is not valid JSON`)
    }
}

function normalizeSha(value) {
    return typeof value === 'string' && SHA_PATTERN.test(value.toLowerCase()) ? value.toLowerCase() : null
}

function hasNoStoreCacheControl(headers) {
    const lines = headers.split(/\r?\n/)
    const values = lines
        .filter(line => /^cache-control:/i.test(line.trim()))
        .map(line => line.slice(line.indexOf(':') + 1).trim().toLowerCase())
    return values.some(value => /(?:^|,)\s*no-store(?:\s*,|$)/.test(value))
}

function normalizedFilename(value, label) {
    if (typeof value !== 'string' || value.length === 0 || /[\u0000-\u001f\u007f]/.test(value)) {
        fail(`GitHub compare contains a malformed ${label}`)
    }
    return value
}

function main() {
    const options = parseArgs(process.argv.slice(2))
    const requestedSha = normalizeSha(options['--requested-sha']) ?? fail('requested SHA must be a 40-character hex SHA')

    const headers = readText(options['--identity-headers'], 'deployment identity headers')
    if (!hasNoStoreCacheControl(headers)) fail('deployment identity response is missing Cache-Control: no-store')

    const identity = readJson(options['--identity-body'], 'deployment identity body')
    if (identity.source !== 'vercel') fail('live deployment identity is not from Vercel')
    const servedSha = normalizeSha(identity.commitSha) ?? fail('live deployment identity SHA is malformed')
    if (servedSha === requestedSha) fail('live deployment already serves the requested SHA; exact-deploy path must certify it')

    const statusPayload = readJson(options['--status'], 'Vercel status payload')
    if (!Array.isArray(statusPayload.statuses)) fail('Vercel status payload is malformed')
    const vercelStatuses = statusPayload.statuses.filter(entry => entry && entry.context === 'Vercel')
    if (vercelStatuses.length === 0) fail('Vercel commit status is missing')
    const status = vercelStatuses[0]
    if (status.state !== 'success' || !VERCEL_SKIP_DESCRIPTIONS.has(status.description)) {
        fail('Vercel commit status is not a certified skip')
    }

    const comparison = readJson(options['--compare'], 'GitHub compare payload')
    if (comparison.status !== 'ahead') fail('served SHA is not an ancestor of the requested main SHA')
    if (!Array.isArray(comparison.files)) fail('GitHub compare files are malformed')
    if (comparison.files.length >= MAX_COMPARE_FILES) {
        fail('GitHub compare returned 300 files; refusing to certify a possibly truncated file list')
    }
    const filenames = []
    const previousFilenames = []
    for (const entry of comparison.files) {
        if (!entry || typeof entry !== 'object') fail('GitHub compare file entry is malformed')
        filenames.push(normalizedFilename(entry.filename, 'filename'))
        if (entry.previous_filename !== undefined && entry.previous_filename !== null) {
            previousFilenames.push(normalizedFilename(entry.previous_filename, 'previous_filename'))
        }
    }
    const relevant = buildRelevantFiles([...filenames, ...previousFilenames])
    if (relevant.length > 0) {
        const lockfileHint = relevant.includes('pnpm-lock.yaml')
            ? '; workspace lockfile changes require an exact Vercel production build'
            : ''
        fail(`frontend build inputs changed (${relevant.length}), e.g. ${relevant[0]}${lockfileHint}`)
    }

    const certificate = {
        mode: 'source_equivalent_skip',
        requested_sha: requestedSha,
        served_sha: servedSha,
        vercel_status: `success|${status.description}`,
        changed_files: filenames.length,
        changed_file_names: filenames,
        previous_file_names: previousFilenames,
        build_relevant_files: [],
        classifier: 'frontend/scripts/vercel-build-policy.mjs',
        certified_at: new Date().toISOString(),
    }
    const certificatePath = options['--certificate']
    mkdirSync(dirname(certificatePath), { recursive: true })
    writeFileSync(certificatePath, `${JSON.stringify(certificate, null, 2)}\n`)
    console.log(`Certified source-equivalent Vercel skip: requested ${requestedSha} is served by ancestor ${servedSha} (${filenames.length} non-build file(s) changed)`)
}

try {
    main()
} catch (error) {
    console.error(`verify-vercel-skip: ${error instanceof Error ? error.message : String(error)}`)
    process.exit(1)
}
