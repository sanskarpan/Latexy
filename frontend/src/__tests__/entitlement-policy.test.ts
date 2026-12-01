import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'
import { BASELINE_FEATURES, isFeatureAllowed, parseEffectiveFeatures } from '@/lib/entitlement-policy'
import { capabilityForRoute, exportCapabilities } from '@/lib/capability-ui-policy'
import { entitlementBlocker, matchesFeatureSearch, patchEntitlementCell, createEntitlementWriteLock } from '@/lib/admin-entitlements'
import type { AdminEntitlementsState, EntitlementFeatureDef } from '@/lib/api-client'

const parent: EntitlementFeatureDef = { key: 'editor_ai', label: 'Editor AI', category: 'editor', gateable: true }
const child: EntitlementFeatureDef = { key: 'd06', label: 'Writing assistant', category: 'editor', gateable: true, parent_key: 'editor_ai', inventory_id: 'D06', description: 'Improve selected text' }
function state(): AdminEntitlementsState {
  return { registry: [parent, child], global_disabled: { editor_ai: false, d06: false }, matrix: { pro: { editor_ai: true, d06: true }, pro_annual: { editor_ai: true, d06: true } }, plan_families: ['pro'], plan_keys: ['pro', 'pro_annual'], plan_family_by_key: { pro: 'pro', pro_annual: 'pro' } }
}

describe('effective capability policy', () => {
  it('keeps the offline baseline exactly aligned with the server immutable catalog', () => {
    const catalog = JSON.parse(readFileSync(resolve(__dirname, '../../../backend/app/core/capability_catalog.json'), 'utf8')) as EntitlementFeatureDef[]
    const baseline = catalog.filter((entry) => !entry.gateable).map((entry) => entry.key)
    expect([...BASELINE_FEATURES].sort()).toEqual(baseline.sort())
  })
  it('fails closed for absent, unknown, inherited object properties and nonboolean values', () => {
    expect(isFeatureAllowed({}, 'd06')).toBe(false)
    expect(isFeatureAllowed({}, 'typo')).toBe(false)
    expect(isFeatureAllowed({}, 'toString')).toBe(false)
    expect(isFeatureAllowed(Object.create({ d06: true }), 'd06')).toBe(false)
    expect(isFeatureAllowed({ d06: false }, 'd06')).toBe(false)
    expect(isFeatureAllowed({ d06: true }, 'd06')).toBe(true)
  })
  it('preserves only explicitly immutable baseline access through failures', () => {
    for (const key of BASELINE_FEATURES) expect(isFeatureAllowed({}, key)).toBe(true)
    for (const key of ['compile', 'b01', 'c01', 'c05', 'f10', 'f11', 'i01']) {
      expect(isFeatureAllowed({}, key)).toBe(false)
      expect(isFeatureAllowed({ [key]: false }, key)).toBe(false)
      expect(isFeatureAllowed({ [key]: true }, key)).toBe(true)
    }
    for (const key of ['b08', 'b09', 'c22', 'd01', 'f01']) expect(isFeatureAllowed({}, key)).toBe(false)
    for (const key of ['c02', 'c03', 'c06', 'c10', 'c17', 'e13']) expect(isFeatureAllowed({}, key)).toBe(true)
  })
  it('validates responses rather than coercing malformed grants', () => {
    expect(parseEffectiveFeatures({ d06: true, c06: false })).toEqual({ d06: true, c06: false })
    for (const invalid of [undefined, null, [], 'all', { d06: 'false' }, { d06: 1 }]) expect(() => parseEffectiveFeatures(invalid)).toThrow()
  })
  it('guards optional direct routes while preserving owned source, history and security', () => {
    expect(capabilityForRoute('/workspace/builder/r1')).toBe('b08')
    expect(capabilityForRoute('/workspace/r1/optimize')).toBe('d01')
    expect(capabilityForRoute('/workspace/r1/batch-tailor')).toBe('d05')
    for (const path of ['/workspace/r1/edit', '/workspace/history', '/workspace', '/settings', '/byok', '/developer', '/billing', '/admin', '/reset-password']) expect(capabilityForRoute(path)).toBeNull()
  })
})

describe('admin effective permission explanations', () => {
  it('searches inventory IDs, descriptions and parent keys', () => {
    expect(matchesFeatureSearch(child, 'D06 selected')).toBe(true)
    expect(matchesFeatureSearch(child, 'editor_ai')).toBe(true)
    expect(matchesFeatureSearch(child, 'unrelated')).toBe(false)
  })
  it('explains global parent blocks even if child switches are on', () => {
    const data = state(); data.global_disabled.editor_ai = true
    expect(entitlementBlocker(data, child, 'pro_annual')).toBe('Editor AI: globally disabled')
  })
  it('combines family, SKU and ancestor restrictions', () => {
    const data = state(); data.matrix.pro.editor_ai = false
    expect(entitlementBlocker(data, child, 'pro_annual')).toBe('Editor AI: disabled for pro')
    data.matrix.pro.editor_ai = true; data.matrix.pro_annual.d06 = false
    expect(entitlementBlocker(data, child, 'pro_annual')).toBe('Writing assistant: disabled for pro_annual')
    expect(entitlementBlocker(data, child, 'pro')).toBeNull()
  })
  it('does not display immutable capabilities as disabled', () => {
    const data = state(); data.global_disabled.d06 = true
    expect(entitlementBlocker(data, { ...child, gateable: false }, 'pro')).toBeNull()
  })
  it('fails closed on invalid graph data', () => {
    const data = state(); data.registry[0] = { ...parent, parent_key: 'd06' }
    expect(entitlementBlocker(data, child)).toBe('Invalid parent configuration')
    expect(entitlementBlocker(state(), { ...child, parent_key: 'missing' })).toBe('Missing parent configuration')
  })
})


describe('admin writes and recovery exports', () => {
  it('merges out-of-order results for different cells without replaying stale whole snapshots', () => {
    let current = state()
    current = patchEntitlementCell(current, 'global', 'd06', false)!
    current = patchEntitlementCell(current, 'pro', 'editor_ai', false)!
    current = patchEntitlementCell(current, 'pro', 'editor_ai', false)!
    current = patchEntitlementCell(current, 'global', 'd06', false)!
    expect(current.global_disabled.d06).toBe(true)
    expect(current.matrix.pro.editor_ai).toBe(false)
    expect(current.matrix.pro_annual.editor_ai).toBe(true)
    // A failed first edit rolls back only its own cell.
    current = patchEntitlementCell(current, 'global', 'd06', true)!
    expect(current.matrix.pro.editor_ai).toBe(false)
  })
  it('synchronously locks repeated clicks while allowing independent cells', () => {
    const lock = createEntitlementWriteLock()
    expect(lock.acquire('pro:d06')).toBe(true)
    expect(lock.acquire('pro:d06')).toBe(false)
    expect(lock.acquire('basic:d06')).toBe(true)
    lock.release('pro:d06')
    expect(lock.acquire('pro:d06')).toBe(true)
  })
  it('keeps PDF and source accessible while independently restricting enhanced exports', () => {
    expect(exportCapabilities('pdf')).toEqual([])
    expect(exportCapabilities('tex')).toEqual([])
    expect(exportCapabilities('json')).toEqual(['h01', 'b07'])
    expect(exportCapabilities('svg')).toEqual(['h02'])
    expect(exportCapabilities('figma')).toEqual(['h03'])
    expect(exportCapabilities('email')).toEqual(['h05'])
    expect(exportCapabilities('google_drive')).toEqual(['g06'])
  })
})


describe('account role matrix', () => {
  it('intersects role ancestry with plan restrictions without any admin bypass', () => {
    const data = state()
    data.roles = ['anonymous', 'user', 'support', 'admin']
    data.role_matrix = Object.fromEntries(data.roles.map((role) => [role, { editor_ai: true, d06: true }]))
    for (const role of data.roles) {
      expect(entitlementBlocker(data, child, 'pro', role)).toBeNull()
      data.role_matrix[role].editor_ai = false
      expect(entitlementBlocker(data, child, 'pro', role)).toBe(`Editor AI: disabled for role ${role}`)
      data.role_matrix[role].editor_ai = true
    }
    data.matrix.pro.d06 = false
    expect(entitlementBlocker(data, child, 'pro', 'admin')).toBe('Writing assistant: disabled for pro')
    expect(entitlementBlocker(data, child, undefined, 'reader')).toBe('Writing assistant: disabled for role reader')
  })
  it('isolates role updates from global and plan updates in either response order', () => {
    let data = state()
    data = patchEntitlementCell(data, 'role:admin', 'd06', false)!
    data = patchEntitlementCell(data, 'pro', 'd06', false)!
    data = patchEntitlementCell(data, 'role:user', 'd06', true)!
    expect(data.role_matrix?.admin.d06).toBe(false)
    expect(data.role_matrix?.user.d06).toBe(true)
    expect(data.global_disabled.d06).toBe(false)
    expect(data.matrix.pro.d06).toBe(false)
    expect(data.matrix['role:admin']).toBeUndefined()
  })
})
