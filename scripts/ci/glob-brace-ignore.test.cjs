'use strict'

const assert = require('node:assert/strict')
const { mkdtempSync, mkdirSync, rmSync, writeFileSync } = require('node:fs')
const { tmpdir } = require('node:os')
const path = require('node:path')

const frontendRoot = path.resolve(__dirname, '..', '..', 'frontend')

// Resolve through real consumer chains, one hop at a time. Never require
// 'glob' from the repo root: it is transitive, and walking the actual chain
// makes this test fail closed if the dependency graph changes shape.
function resolveThrough(names) {
  let dir = frontendRoot
  let entry
  for (const name of names) {
    entry = require.resolve(name, { paths: [dir] })
    dir = path.dirname(entry)
  }
  return entry
}

function packageOf(entry) {
  let dir = path.dirname(entry)
  for (;;) {
    try {
      const manifest = require(path.join(dir, 'package.json'))
      if (manifest && manifest.name === 'glob') return manifest
    } catch {}
    const parent = path.dirname(dir)
    assert.notEqual(parent, dir, `no glob package root above ${entry}`)
    dir = parent
  }
}

function lockedGlob(names) {
  const entry = resolveThrough([...names, 'glob'])
  const manifest = packageOf(entry)
  assert.equal(manifest.name, 'glob')
  return { glob: require(entry), manifest }
}

// GHSA-c6wh-w8c3-cv3g: the vulnerable Ignore class composes root/cwd into an
// absolute ignore glob and re-parses it, so braces in the path are expanded and
// the ignore rule stops matching. That class was introduced in glob 10; glob
// 7.2.3 matches ignore patterns against the reported path directly, so braces
// in cwd never enter the matcher.
const workbox = lockedGlob(['@ducanh2912/next-pwa', 'workbox-build'])
assert.equal(workbox.manifest.version, '7.2.3')
assert.equal(typeof workbox.glob.Ignore, 'undefined')
assert.equal(typeof workbox.glob.globSync, 'undefined')
assert.equal(typeof workbox.glob.sync, 'function')

// Second real consumer: eslint's flat-cache -> rimraf -> glob chain.
const rimraf = lockedGlob(['eslint', 'file-entry-cache', 'flat-cache', 'rimraf'])
assert.equal(rimraf.manifest.version, '7.2.3')
assert.equal(typeof rimraf.glob.Ignore, 'undefined')

const workspaces = mkdtempSync(path.join(tmpdir(), 'latexy-glob-brace-'))
try {
  for (const name of ['root', 'root{7,8}']) {
    const dir = path.join(workspaces, name)
    mkdirSync(dir)
    writeFileSync(path.join(dir, 'keep.txt'), 'x')
    writeFileSync(path.join(dir, 'skip.log'), 'x')
    // The advisory's trigger: braces in the working directory must not drop
    // an ignore rule. Control and brace paths must behave identically.
    assert.deepEqual(workbox.glob.sync('*', { cwd: dir, ignore: ['skip.log'] }), ['keep.txt'])
    assert.deepEqual(rimraf.glob.sync('*', { cwd: dir, ignore: ['skip.log'] }), ['keep.txt'])
  }
} finally {
  rmSync(workspaces, { recursive: true, force: true })
}
