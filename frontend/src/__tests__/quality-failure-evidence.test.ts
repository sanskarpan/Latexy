import { afterEach, describe, expect, it, vi } from 'vitest'

afterEach(() => {
  vi.unstubAllEnvs()
  vi.resetModules()
})

describe('original quality failure evidence', () => {
  it.each([undefined, '1'])('retains failed traces independently of retry policy with CI=%s', async ci => {
    vi.stubEnv('CI', ci)
    vi.resetModules()
    // Loading a Playwright config does not start its server or browser.
    const { default: config } = await import('../../playwright.quality.config')

    expect(config.testDir).toBe('./e2e/quality')
    expect(config.use?.trace).toBe('retain-on-failure')
    expect(config.use?.screenshot).toBe('only-on-failure')
    expect(config.use?.serviceWorkers).toBe('block')
    expect(config.outputDir).toBe('test-results/quality')
    expect(config.projects?.map(project => project.name)).toEqual([
      'desktop-chromium', 'desktop-firefox', 'desktop-webkit',
      'mobile-chromium', 'mobile-webkit',
    ])
    for (const project of config.projects ?? []) {
      // Every required engine inherits the failed-run evidence policy.
      expect(project.use?.trace).toBeUndefined()
    }
  })
})
