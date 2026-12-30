#!/usr/bin/env node
// Vercel "Ignored Build Step" for the frontend project (Root Directory = frontend).
// Exit 0 = skip this build, exit 1 = run it. Fail-open: any doubt builds.
//
// - Production and preview builds are skipped when nothing that feeds the frontend build changed
//   (backend, docs, k8s, CI, tests, ... do not).
// - Preview builds are off (they were ~85% of build cost and are not used). Set the Vercel project env
//   var VERCEL_PREVIEW_BUILDS=all to restore them.
import { execFileSync } from 'node:child_process'
import { buildRelevantFiles } from './vercel-build-policy.mjs'

const env = process.env.VERCEL_ENV || ''
const previousSha = process.env.VERCEL_GIT_PREVIOUS_SHA || ''
const currentSha = process.env.VERCEL_GIT_COMMIT_SHA || ''

function decide(code, reason) {
    console.log(`vercel-ignore-build: ${code === 0 ? 'SKIP' : 'BUILD'} - ${reason}`)
    process.exit(code)
}

function git(args) {
    return execFileSync('git', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] })
}

function describe(error) {
    return String(error?.stderr || error?.message || error)
        .trim()
        .split('\n')[0]
}

// Manual (CLI) deployments always run.
if (!currentSha) decide(1, 'no commit SHA (manual deployment)')

if (env !== 'production' && process.env.VERCEL_PREVIEW_BUILDS !== 'all') {
    decide(0, 'preview builds are off (set VERCEL_PREVIEW_BUILDS=all to enable)')
}

// The first build of a branch has no previous SHA, and Vercel's clone has no `origin` remote to
// compare with main, so it simply builds.
if (!previousSha) decide(1, 'no previous SHA (first build of this branch)')

let changed = []
try {
    changed = git(['diff', '--name-only', '--no-renames', previousSha, currentSha])
        .split('\n')
        .map(line => line.trim())
        .filter(Boolean)
} catch (error) {
    decide(
        1,
        `cannot diff ${previousSha.slice(0, 8)}..${currentSha.slice(0, 8)} (${describe(error)})`
    )
}

if (changed.length === 0) decide(0, 'no changed files')

const relevant = buildRelevantFiles(changed)
if (relevant.length === 0) decide(0, `no frontend build input changed (${changed.length} files)`)
decide(1, `${relevant.length} build-relevant file(s) changed, e.g. ${relevant[0]}`)
