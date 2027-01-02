import { createRequire } from 'node:module'

import { describe, expect, it } from 'vitest'

const require = createRequire(import.meta.url)
const nextConfig = require('../../next.config.js') as () => Promise<{
  webpack: (config: Record<string, unknown>, options: Record<string, unknown>) => {
    resolve: { alias: Record<string, string | boolean> }
  }
}>

describe('Monaco server bundle resolution', () => {
  it('pins bare Monaco runtime imports to the ESM editor API entry', async () => {
    const config = await nextConfig()
    const webpackConfig = {
      module: { rules: [] },
      resolve: { alias: {} },
      plugins: [],
      entry: async () => ({}),
    }
    const resolved = config.webpack(webpackConfig, {
      dev: false,
      isServer: true,
      dir: process.cwd(),
      buildId: 'test',
      config: { basePath: '', typescript: {}, pageExtensions: ['tsx'] },
      webpack: { DefinePlugin: class {} },
    })

    expect(resolved.resolve.alias['monaco-editor$']).toBe(
      require.resolve('monaco-editor/esm/vs/editor/editor.api.js'),
    )
  })
})
