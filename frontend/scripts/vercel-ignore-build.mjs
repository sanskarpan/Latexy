#!/usr/bin/env node
/**
 * Vercel "Ignored Build Step" for the frontend project.
 *
 * The project root is `frontend`, but Vercel builds on every branch push by
 * default. Docs, audit evidence and GitHub Action changes cannot affect the
 * Next.js bundle, so skipping those previews removes most of the build-minute
 * bill without losing UI previews.
 *
 * Vercel convention: exit 0 skips the build, exit 1 runs it.
 */
import { execFileSync } from 'node:child_process'

const env = process.env.VERCEL_ENV || ''
const previousSha = process.env.VERCEL_GIT_PREVIOUS_SHA || ''
const currentSha = process.env.VERCEL_GIT_COMMIT_SHA || ''

// Production, manual deployments and first builds must always run.
if (env === 'production' || !previousSha || !currentSha) process.exit(1)

let changed = []
try {
  changed = execFileSync(
    'git',
    ['diff', '--name-only', '--no-renames', previousSha, currentSha],
    { encoding: 'utf8' },
  )
    .split('\n')
    .map((line) => line.trim())
    .filter(Boolean)
} catch {
  // If the comparison is unavailable, fail open and build.
  process.exit(1)
}

if (changed.length === 0) process.exit(0)

// Workspace files can change the frontend build even when no frontend/ file
// changed (pnpm workspace, lockfile, Turbo config).
const frontendInputs = [
  /^frontend\//,
  /^package\.json$/,
  /^pnpm-lock\.yaml$/,
  /^pnpm-workspace\.yaml$/,
  /^turbo\.json$/,
  /^\.npmrc$/,
]

process.exit(changed.some((file) => frontendInputs.some((rx) => rx.test(file))) ? 1 : 0)
