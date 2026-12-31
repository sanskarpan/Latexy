// Shared Vercel build-input policy for the frontend project.
//
// This module is imported by the Vercel "Ignored Build Step" script and by the
// post-CI source-equivalence verifier. Keeping one classifier avoids a skip
// being certified with different rules than the ones that skipped the build.

// Paths are relative to the repository root. A file is build-relevant when it
// is part of the frontend app (minus tests, reports and docs) or part of the
// pnpm workspace install.
const FRONTEND_NON_BUILD = [
    /^frontend\/(e2e|playwright-report|test-results|figma-plugin)\//,
    /^frontend\/playwright[^/]*\.config\.ts$/,
    /^frontend\/Dockerfile/,
    /^frontend\/\.dockerignore$/,
    /^frontend\/src\/(?:.*\/)?__tests__\//,
    /^frontend\/src\/__mocks__\//,
    /^frontend\/src\/test\//,
    /^frontend\/src\/.*\.(?:test|spec)\.(?:ts|tsx)$/,
    /^frontend\/src\/(?:setupTests|test-setup)\.(?:ts|tsx|js)$/,
    /^frontend\/vitest[^/]*\.config\.(?:ts|js|mjs)$/,
    /\.md$/i,
]

const WORKSPACE_INSTALL = [
    // Any workspace lockfile change is a frontend build input: it can alter
    // transitive resolution even when no frontend source file changed. Vercel
    // must run a real production build; a "Skipped - Not affected" status cannot
    // be certified as source-equivalent for lockfile changes.
    /^pnpm-lock\.yaml$/,
    /^pnpm-workspace\.yaml$/,
    /^turbo\.json$/,
    /^package\.json$/,
    /^\.npmrc$/,
    /^patches\//,
]

export function isBuildRelevant(file) {
    if (typeof file !== 'string' || file.length === 0) return true
    if (WORKSPACE_INSTALL.some(rx => rx.test(file))) return true
    if (!file.startsWith('frontend/')) return false
    // Public assets (including legal markdown rendered at build time) are
    // served by the frontend and must always trigger a build.
    if (file.startsWith('frontend/public/')) return true
    return !FRONTEND_NON_BUILD.some(rx => rx.test(file))
}

export function buildRelevantFiles(files) {
    return files.filter(isBuildRelevant)
}
