#!/usr/bin/env node
// Vercel "Ignored Build Step" for the frontend project (Root Directory = frontend).
// Exit 0 = skip this build, exit 1 = run it. Fail-open: any doubt builds.
//
// - Production and preview builds are skipped when nothing that feeds the frontend build changed
//   (backend, docs, k8s, CI, tests, ... do not).
// - Preview builds are also opt-in, because they were ~85% of build cost. A preview builds only when
//   the branch starts with `preview/`, the commit message contains `[preview]`, or the Vercel
//   project env var VERCEL_PREVIEW_BUILDS=all is set (kill switch: restores the old behaviour).
import { execFileSync } from 'node:child_process'

const env = process.env.VERCEL_ENV || ''
const previousSha = process.env.VERCEL_GIT_PREVIOUS_SHA || ''
const currentSha = process.env.VERCEL_GIT_COMMIT_SHA || ''
const branch = process.env.VERCEL_GIT_COMMIT_REF || ''
const message = process.env.VERCEL_GIT_COMMIT_MESSAGE || ''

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

if (env !== 'production') {
    const optedIn =
        process.env.VERCEL_PREVIEW_BUILDS === 'all' ||
        branch.startsWith('preview/') ||
        /\[(vercel )?preview\]/i.test(message)
    if (!optedIn) {
        decide(
            0,
            `preview builds are opt-in (branch "${branch}"; add [preview] to the commit message)`
        )
    }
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

// Paths are relative to the repository root. A file is build-relevant when it is part of the
// frontend app (minus tests, reports and docs) or part of the pnpm workspace install.
const frontendNonBuild = [
    /^frontend\/(e2e|playwright-report|test-results|figma-plugin)\//,
    /^frontend\/playwright[^/]*\.config\.ts$/,
    /^frontend\/Dockerfile/,
    /^frontend\/\.dockerignore$/,
    /\.md$/i,
]
const workspaceInstall = [
    /^pnpm-lock\.yaml$/,
    /^pnpm-workspace\.yaml$/,
  /^turbo\.json$/,
    /^package\.json$/,
    /^\.npmrc$/,
    /^patches\//,
]

function isBuildRelevant(file) {
    if (workspaceInstall.some(rx => rx.test(file))) return true
    if (!file.startsWith('frontend/')) return false
    return !frontendNonBuild.some(rx => rx.test(file))
}

const relevant = changed.filter(isBuildRelevant)
if (relevant.length === 0) decide(0, `no frontend build input changed (${changed.length} files)`)
decide(1, `${relevant.length} build-relevant file(s) changed, e.g. ${relevant[0]}`)
