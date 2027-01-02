import { readFileSync } from 'node:fs'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

const settingsText = readFileSync(new URL('../app/settings/page.tsx', import.meta.url), 'utf8')
const settings = ts.createSourceFile('settings.tsx', settingsText, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)

function loadVisibilityPredicate() {
  let declaration = ''
  function visit(node: ts.Node) {
    if (ts.isFunctionDeclaration(node) && node.name?.text === 'shouldShowIntegrationCard') {
      declaration = node.getText(settings)
    }
    ts.forEachChild(node, visit)
  }
  visit(settings)
  expect(declaration).toBeTruthy()
  const compiled = ts.transpileModule(declaration, {
    compilerOptions: { target: ts.ScriptTarget.ES2022 },
  }).outputText
  return new Function(`${compiled}\nreturn shouldShowIntegrationCard`)() as (state: {
    canConnect: boolean
    isLoading: boolean
    isConnected: boolean
    hasRecoveryState: boolean
  }) => boolean
}

describe('Settings integration card admission', () => {
  const shouldShow = loadVisibilityPredicate()

  it('hides denied disconnected cards during loading when no owner state or recovery is known', () => {
    expect(shouldShow({ canConnect: false, isLoading: true, isConnected: false, hasRecoveryState: false })).toBe(false)
  })

  it.each([
    ['existing connection remains visible', { canConnect: false, isLoading: false, isConnected: true, hasRecoveryState: false }],
    ['an admitted success or error recovery remains visible', { canConnect: false, isLoading: false, isConnected: false, hasRecoveryState: true }],
    ['new connection admission remains visible', { canConnect: true, isLoading: false, isConnected: false, hasRecoveryState: false }],
  ] as const)('keeps a card visible when %s', (_label, state) => {
    expect(shouldShow(state)).toBe(true)
  })
})
