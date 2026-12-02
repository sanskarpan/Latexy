import { expect, test, type Page } from '@playwright/test'
import { installMockWorkboxRegistration } from './helpers/mock-workbox-registration'

const backendOrigin = new URL(process.env.PLAYWRIGHT_API_URL ?? process.env.PLAYWRIGHT_BACKEND_URL ?? `http://127.0.0.1:${Number(process.env.PLAYWRIGHT_PORT ?? '5181') + 2000}`).origin
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import type { AdminEntitlementsState, EntitlementFeatureDef } from '../src/lib/api-client'
const ID = 'ffffffff-ffff-ffff-ffff-ffffffffffff'
const SOURCE = '\\documentclass{article}\n\\begin{document}\nKeep this source.\n\\end{document}'
const catalog = JSON.parse(readFileSync(resolve(__dirname, '../../backend/app/core/capability_catalog.json'), 'utf8')) as EntitlementFeatureDef[]
const children = JSON.parse(readFileSync(resolve(__dirname, '../../backend/app/core/capability_subfeature_catalog.json'), 'utf8')) as EntitlementFeatureDef[]
const parents = [...new Set(catalog.map((item) => item.parent_key).filter(Boolean))].map((key) => ({ key: key!, label: key!, category: 'Parents', gateable: true, control_kind: 'parent' as const }))
const registry = [...parents, ...catalog.map(feature => ({ ...feature, control_kind: 'product' as const, product_inventory_id: feature.inventory_id })), ...children]
const families = ['free', 'basic', 'pro', 'byok', 'team']
const keys = [...families, 'pro_annual', 'basic_annual', 'byok_annual', 'student', 'weekly', 'lifetime']
test.use({ serviceWorkers: 'block' })
async function fixture(page: Page) {
  await installMockWorkboxRegistration(page)
  let features = Object.fromEntries(registry.map((item) => [item.key, true]))
  let failed = false
  const writes: Array<Record<string, unknown>> = []
  const roles = ['anonymous', 'user', 'support', 'admin'] as const
  const state: AdminEntitlementsState = { roles: [...roles], role_matrix: Object.fromEntries(roles.map((role) => [role, Object.fromEntries(registry.map((item) => [item.key, true]))])), registry, plan_families: families, plan_keys: keys,
    plan_family_by_key: Object.fromEntries(keys.map((key) => [key, ['student', 'weekly', 'lifetime'].includes(key) ? 'pro' : key.split('_')[0]])),
    global_disabled: Object.fromEntries(registry.map((item) => [item.key, false])),
    matrix: Object.fromEntries(keys.map((key) => [key, Object.fromEntries(registry.map((item) => [item.key, true]))])),
  }
  await page.addInitScript(() => { localStorage.setItem('latexy_auto_compile', 'false'); localStorage.setItem('latexy_onboarding_completed', 'true') })
  await page.route('**/*', async (route) => {
    const url = new URL(route.request().url()); const path = url.pathname
    if (path === '/api/auth/get-session') return route.fulfill({ json: { session: { token: 'fixture-session' }, user: { id: 'owner', email: 'owner@example.test', name: 'Owner' } } })
    if (path.startsWith('/api/')) return route.fulfill({ json: {} })
    if (url.origin !== backendOrigin) return route.continue()
    if (path === '/public/engine/capabilities') return route.fulfill({ status: 404, json: { detail: 'Synthetic source-editor fallback' } })
    if (path === '/config/entitlements') return route.fulfill({ status: failed ? 503 : 200, json: failed ? { detail: 'Synthetic failure' } : { features } })
    if (path === '/config/feature-flags') return route.fulfill({ json: { billing: false } })
    if (path === '/admin/feature-flags') return route.fulfill({ json: [{ key: 'billing', label: 'Billing', enabled: false }] })
    if (path === '/admin/entitlements') return route.fulfill({ json: state })
    if (path.startsWith('/admin/entitlements/')) {
      const body = route.request().postDataJSON() as Record<string, unknown>
      const isKill = path.includes('/kill-switch/')
      const feature = isKill ? path.split('/').pop()! : String(body.feature_key)
      const cells = isKill ? state.global_disabled : path.endsWith('/roles') ? state.role_matrix![String(body.role)] : state.matrix[String(body.plan_family)]
      const expected = isKill ? body.expected_disabled : body.expected_enabled
      if (cells[feature] !== expected) return route.fulfill({ status: 409, json: { detail: 'Synthetic stale expected state' } })
      writes.push({ path, ...body, feature_key: feature })
      cells[feature] = isKill ? body.disabled === true : body.enabled === true
      return route.fulfill({ json: state })
    }
    if (path === '/me') return route.fulfill({ json: { id: 'owner', role: 'admin', preferences: {} } })
    if (path === `/resumes/${ID}`) return route.fulfill({ json: { id: ID, user_id: 'owner', title: 'Safe source', latex_content: SOURCE, access_role: 'owner', created_at: '2026-10-09T12:00:00Z', updated_at: '2026-10-09T12:00:00Z' } })
    if (path.includes('/checkpoints') || path.includes('/comments') || path.includes('/collaborators') || path.includes('/suggestions') || path === '/macros' || path === '/jobs') return route.fulfill({ json: [] })
    if (path.endsWith('/academic-cv-report')) return route.fulfill({ json: { is_academic_cv: false, detected_sections: [], estimated_pages: 1, confidence: 0 } })
    if (path.startsWith('/tenants/')) return route.fulfill({ json: { tenant: null } })
    if (path === '/subscription/current') return route.fulfill({ json: { userId: 'owner', planId: 'free', planName: 'Free', status: 'active', features: {} } })
    if (path === '/ats/quick-score') return route.fulfill({ json: { score: 70, grade: 'C', sections_found: [], missing_sections: [] } })
    if (path === '/ws/ticket') return route.fulfill({ status: 403, json: { detail: 'Synthetic socket disabled' } })
    if (path.startsWith('/analytics') || path.startsWith('/public/trial') || ['/trial/status', '/github/status', '/dropbox/status', '/telemetry/frontend'].includes(path)) return route.fulfill({ json: {} })
    return route.fulfill({ status: 403, json: { detail: `Unmocked fixture endpoint: ${path}` } })
  })
  await page.routeWebSocket('**/ws/**', (socket) => socket.close())
  return { state, writes, setFeatures: (next: Record<string, boolean>) => { features = next }, fail: () => { failed = true }, refresh: () => page.evaluate(() => window.dispatchEvent(new Event('latexy:entitlements-updated'))) }
}

test('admin searches all audited features and explains immutable and individual-plan controls', async ({ page }, testInfo) => {
  await fixture(page)
  await page.goto('/admin')
  await expect(page.getByRole('heading', { name: 'Capability inventory' })).toBeVisible()
  await expect(page.getByText('129 audited products', { exact: false })).toBeVisible()
  await page.getByRole('searchbox', { name: 'Search capabilities' }).fill('a02')
  await expect(page.getByText('Authentication, account verification and recovery are security baselines.')).toBeVisible()
  await expect(page.getByRole('switch')).toHaveCount(0)
  await page.getByRole('searchbox', { name: 'Search capabilities' }).fill('b03')
  await expect(page.getByRole('switch', { name: 'Cross-document search global kill-switch' })).toBeVisible()
  await page.getByRole('button', { name: 'Individual plans' }).click()
  await expect(page.getByRole('columnheader', { name: 'pro annual', exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Account roles', exact: true }).click()
  for (const role of ['anonymous', 'user', 'support', 'admin']) await expect(page.getByRole('switch', { name: `Cross-document search for role ${role}`, exact: true })).toBeVisible()
  await expect(page.getByText('Admins do not bypass product permissions.', { exact: false })).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('capability-admin.png'), fullPage: true })
})

test('admin child controls preserve inventory counts and use independent global, role, family and exact-SKU writes', async ({ page }) => {
  const f = await fixture(page)
  await page.goto('/admin')
  await expect(page.getByText('129 audited products', { exact: false })).toBeVisible()
  await page.getByLabel('Reason for permission changes').fill('Synthetic capability test change')
  await expect(page.getByText('5 child operations', { exact: false })).toBeVisible()
  await page.getByRole('combobox', { name: 'Capability control type' }).selectOption('subfeatures')
  for (const child of children) await expect(page.getByRole('switch', { name: `${child.label} global kill-switch`, exact: true })).toBeVisible()
  const structure = children[0]
  page.once('dialog', (dialog) => dialog.accept())
  await page.getByRole('switch', { name: `${structure.label} global kill-switch`, exact: true }).click()
  await expect(page.getByRole('switch', { name: `${structure.label} global kill-switch`, exact: true })).toHaveAttribute('aria-checked', 'false')
  expect(f.state.global_disabled[children[1].key]).toBe(false)
  await page.getByRole('button', { name: 'Account roles', exact: true }).click()
  await page.getByRole('switch', { name: `${children[2].label} for role support`, exact: true }).click()
  await expect(page.getByRole('switch', { name: `${children[2].label} for role support`, exact: true })).toHaveAttribute('aria-checked', 'false')
  expect(f.state.role_matrix!.support[children[1].key]).toBe(true)
  await page.getByRole('button', { name: 'Family defaults', exact: true }).click()
  await page.getByRole('switch', { name: `${children[3].label} for pro`, exact: true }).click()
  await expect(page.getByRole('switch', { name: `${children[3].label} for pro`, exact: true })).toHaveAttribute('aria-checked', 'false')
  await page.getByRole('button', { name: 'Individual plans', exact: true }).click()
  await page.getByRole('switch', { name: `${children[4].label} for pro_annual`, exact: true }).click()
  await expect(page.getByRole('switch', { name: `${children[4].label} for pro_annual`, exact: true })).toHaveAttribute('aria-checked', 'false')
  expect(f.state.matrix.pro[children[4].key]).toBe(true)
  expect(f.writes).toHaveLength(4)
  for (const write of f.writes) {
    if (String(write.path).includes('/kill-switch/')) expect(write).toMatchObject({ disabled: true, expected_disabled: false })
    else expect(write).toMatchObject({ enabled: false, expected_enabled: true })
  }
  expect(f.writes.every(write => write.reason === 'Synthetic capability test change')).toBe(true)
  const row = page.getByRole('row').filter({ hasText: children[1].label })
  await expect(row).toContainText(`Requires: ${catalog.find(feature => feature.key === 'd14')!.label} → ai_writing`)
})

test('editor keeps local keyboard and toolbar features always on while preserving source and manual compile', async ({ page }, testInfo) => {
  const core = { c01: true, c05: true, compile: true }
  const f = await fixture(page); f.setFeatures(core)
  await page.goto(`/workspace/${ID}/edit`)
  await expect.poll(() => page.evaluate(() => (window as any).__latexyMonacoEditor?.getValue()), { timeout: 60_000 }).toBe(SOURCE)
  await expect(page.getByRole('button', { name: 'Compile', exact: true })).toBeEnabled()
  // c03/c04/c06 are local editor state and are reviewed as always-on
  // baselines; omitting them from the entitlement payload must not hide them.
  await expect(page.getByRole('button', { name: 'Auto-compile on change', exact: true })).toBeVisible()
  await expect(page.getByRole('combobox', { name: 'Editor keybindings' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'LaTeX search presets' })).toBeVisible()
  await page.evaluate(() => (window as any).__latexyMonacoEditor.focus()); await page.keyboard.press('Control+f')
  await expect(page.locator('.find-widget.visible')).toBeVisible(); await page.keyboard.press('Escape')
  // A stale or malformed payload that explicitly revokes a non-gateable
  // baseline cannot remove the local controls either.
  f.setFeatures({ ...core, c03: false, c04: false, c06: false }); await f.refresh()
  await expect(page.getByRole('button', { name: 'LaTeX search presets' })).toBeVisible()
  await expect(page.getByRole('combobox', { name: 'Editor keybindings' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Auto-compile on change', exact: true })).toBeVisible()
  await page.evaluate(() => (window as any).__latexyMonacoEditor.focus()); await page.keyboard.press('Control+f')
  await expect(page.locator('.find-widget.visible')).toBeVisible(); await page.keyboard.press('Escape')
  // A failed entitlements fetch still fails closed for gateable compile
  // admission while preserving the source and the always-on local controls.
  f.fail(); await f.refresh()
  await expect(page.getByRole('button', { name: 'Auto-compile on change', exact: true })).toHaveCount(0)
  expect(await page.evaluate(() => (window as any).__latexyMonacoEditor.getValue())).toBe(SOURCE)
  await expect(page.getByRole('button', { name: 'Compile', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Save', exact: true })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'LaTeX search presets' })).toBeVisible()
  await expect(page.getByRole('combobox', { name: 'Editor keybindings' })).toBeVisible()
  await page.screenshot({ path: testInfo.outputPath('capability-editor.png'), fullPage: true })
})

test('suggestion rejection stays reachable after F07 and C01 are disabled', async ({ page }, testInfo) => {
  const f = await fixture(page)
  f.setFeatures({ f07: true, c01: true })
  let decided = 0
  await page.route((url) => url.pathname === `/resumes/${ID}/suggestion-decisions`, async (route) => {
    const body = route.request().postDataJSON()
    expect(body.status).toBe('rejected')
    expect(body.expected_content).toBe(SOURCE)
    decided++
    await route.fulfill({ json: { suggestion_id: body.suggestion_id, status: 'rejected',
      decided_by_role: 'owner', decided_at: '2026-10-13T12:00:00Z', latex_content: '', replayed: false } })
  })
  await page.goto(`/workspace/${ID}/edit`)
  await expect.poll(() => page.evaluate(() => (window as any).__latexyMonacoEditor?.getValue()), { timeout: 60_000 }).toBe(SOURCE)
  await page.getByRole('button', { name: 'More', exact: true }).click()
  await page.getByRole('menuitem', { name: 'Suggestions', exact: true }).click()
  await page.getByRole('button', { name: 'Turn on', exact: true }).click()
  await page.getByLabel('Existing text').fill('Keep this source.')
  await page.getByLabel('Suggested replacement').fill('Proposed replacement.')
  await page.getByRole('button', { name: 'Create suggestion', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Accept', exact: true })).toBeEnabled()

  f.setFeatures({ f07: false, c01: false }); await f.refresh()
  await expect(page.getByRole('button', { name: 'Accept', exact: true })).toBeDisabled()
  await expect(page.getByRole('button', { name: 'Reject', exact: true })).toBeEnabled()
  await expect(page.getByText('New suggestions and acceptance are disabled.', { exact: false })).toBeVisible()
  await expect(page.getByLabel('Existing text')).toHaveCount(0)
  // Recovery is reachable again after leaving the panel, not merely kept open.
  await page.getByRole('button', { name: 'Preview', exact: true }).click()
  await page.getByRole('button', { name: 'More', exact: true }).click()
  // The pending-count badge is part of this menu item's accessible name.
  await page.getByRole('menuitem', { name: 'Suggestions 1', exact: true }).click()
  await expect(page.getByRole('region', { name: 'Suggestions', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Reject', exact: true })).toBeEnabled()
  await page.screenshot({ path: testInfo.outputPath('suggestion-recovery-off.png'), fullPage: true })
  await page.getByRole('button', { name: 'Reject', exact: true }).click()
  await expect(page.getByText('No pending suggestions', { exact: true })).toBeVisible()
  expect(decided).toBe(1)
  expect(await page.evaluate(() => (window as any).__latexyMonacoEditor.getValue())).toBe(SOURCE)
})
