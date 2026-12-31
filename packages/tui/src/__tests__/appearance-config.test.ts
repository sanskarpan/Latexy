import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const ENV_KEYS = ['LATEXY_SESSION_TOKEN', 'LATEXY_API_URL', 'LATEXY_APP_URL'] as const
const SAVED_ENV: Record<string, string | undefined> = {}

let dir = ''

beforeEach(() => {
  for (const key of ENV_KEYS) {
    SAVED_ENV[key] = process.env[key]
    delete process.env[key]
  }
  dir = mkdtempSync(join(tmpdir(), 'latexy-appearance-'))
  process.env['XDG_CONFIG_HOME'] = dir
  vi.resetModules()
})

afterEach(() => {
  for (const key of ENV_KEYS) {
    const value = SAVED_ENV[key]
    if (value === undefined) delete process.env[key]
    else process.env[key] = value
  }
  delete process.env['XDG_CONFIG_HOME']
  rmSync(dir, { recursive: true, force: true })
})

function configFile(): string {
  return join(dir, 'latexy', 'config.toml')
}

describe('selectable layout/theme config', () => {
  it('defaults layout to workbench and theme to default when absent', async () => {
    const { readConfig } = await import('../lib/config.js')
    const cfg = await readConfig()
    expect(cfg.layout).toBe('workbench')
    expect(cfg.theme).toBe('default')
  })

  it('round-trips layout and theme through config.toml without losing tokens', async () => {
    const { readConfig, writeConfig } = await import('../lib/config.js')
    await writeConfig({ token: 'tok-1', email: 'a@b.com' })
    await writeConfig({ layout: 'cockpit', theme: 'amber' })
    await writeConfig({ layout: 'console' })

    const cfg = await readConfig()
    expect(cfg.token).toBe('tok-1')
    expect(cfg.email).toBe('a@b.com')
    expect(cfg.layout).toBe('console')
    expect(cfg.theme).toBe('amber')
    expect(readFileSync(configFile(), 'utf-8')).toMatch(/layout\s*=\s*"console"/)
  })

  it('validates direct writes: unknown layout/theme fall back to defaults', async () => {
    const { readConfig, writeConfig } = await import('../lib/config.js')
    await writeConfig({ layout: 'holodeck' as never, theme: 'neon' as never })
    const cfg = await readConfig()
    expect(cfg.layout).toBe('workbench')
    expect(cfg.theme).toBe('default')
  })

  it('falls back safely for unknown fields in a hand-edited config without rewriting the file on read', async () => {
    mkdirSync(join(dir, 'latexy'), { recursive: true })
    const raw = 'token = "hand-edited"\nlayout = "holodeck"\ntheme = 42\n'
    writeFileSync(configFile(), raw)

    const { readConfig } = await import('../lib/config.js')
    const cfg = await readConfig()
    expect(cfg.token).toBe('hand-edited')
    expect(cfg.layout).toBe('workbench')
    expect(cfg.theme).toBe('default')
    expect(readFileSync(configFile(), 'utf-8')).toBe(raw)

    // A later write normalises the invalid values rather than writing them back.
    const { writeConfig } = await import('../lib/config.js')
    await writeConfig({ email: 'x@y.com' })
    const after = await readConfig()
    expect(after.email).toBe('x@y.com')
    expect(after.layout).toBe('workbench')
    expect(after.theme).toBe('default')
  })

  it('preserves env override semantics while persisting layout changes', async () => {
    const { readConfig, writeConfig } = await import('../lib/config.js')
    await writeConfig({ backendUrl: 'http://localhost:8032', appUrl: 'http://localhost:9999' })
    process.env['LATEXY_API_URL'] = 'http://staging.example.com'
    process.env['LATEXY_APP_URL'] = 'http://staging-app.example.com'
    await writeConfig({ layout: 'cockpit' })

    const cfg = await readConfig()
    expect(cfg.backendUrl).toBe('http://staging.example.com')
    expect(cfg.appUrl).toBe('http://staging-app.example.com')
    expect(cfg.layout).toBe('cockpit')

    delete process.env['LATEXY_API_URL']
    delete process.env['LATEXY_APP_URL']
    const disk = await readConfig()
    expect(disk.backendUrl).toBe('http://localhost:8032')
    expect(disk.appUrl).toBe('http://localhost:9999')
  })

  it('clearConfig clears credentials but leaves layout/theme intact', async () => {
    const { readConfig, writeConfig, clearConfig } = await import('../lib/config.js')
    await writeConfig({ token: 'tok', email: 'a@b.com', layout: 'console', theme: 'ocean' })
    await clearConfig()
    const cfg = await readConfig()
    expect(cfg.token).toBeNull()
    expect(cfg.email).toBeNull()
    expect(cfg.layout).toBe('console')
    expect(cfg.theme).toBe('ocean')
  })

  it('serializes concurrent writes so no update or token is lost', async () => {
    const { readConfig, writeConfig } = await import('../lib/config.js')
    await writeConfig({ token: 'tok-keep', email: 'keep@example.com' })
    await Promise.all([
      writeConfig({ layout: 'console' }),
      writeConfig({ theme: 'ocean' }),
      writeConfig({ layout: 'cockpit' }),
    ])
    const cfg = await readConfig()
    expect(cfg.token).toBe('tok-keep')
    expect(cfg.email).toBe('keep@example.com')
    expect(cfg.layout).toBe('cockpit')
    expect(cfg.theme).toBe('ocean')
    const { readdirSync } = await import('node:fs')
    expect(readdirSync(join(dir, 'latexy')).filter((name) => name.includes('.tmp'))).toEqual([])
  })

  it('backs up a corrupt config file before writing a fresh one', async () => {
    mkdirSync(join(dir, 'latexy'), { recursive: true })
    const raw = 'not = valid [[[ toml'
    writeFileSync(configFile(), raw)

    const { readConfig, writeConfig } = await import('../lib/config.js')
    await writeConfig({ layout: 'cockpit' })
    const cfg = await readConfig()
    expect(cfg.layout).toBe('cockpit')
    const { readdirSync } = await import('node:fs')
    const backups = readdirSync(join(dir, 'latexy')).filter((name) => name.includes('.corrupt-'))
    expect(backups).toHaveLength(1)
    expect(readFileSync(join(dir, 'latexy', backups[0]!), 'utf-8')).toBe(raw)
  })
})
