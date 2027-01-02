import { readFileSync } from 'node:fs'
import ts from 'typescript'
import { describe, expect, it, vi } from 'vitest'

const tracker = ts.createSourceFile('tracker.tsx', readFileSync(new URL('../app/tracker/page.tsx', import.meta.url), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)
const addModal = ts.createSourceFile('add.tsx', readFileSync(new URL('../components/AddApplicationModal.tsx', import.meta.url), 'utf8'), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX)

function component(source: ts.SourceFile, name: string) {
  const node = source.statements.find((item): item is ts.FunctionDeclaration => ts.isFunctionDeclaration(item) && item.name?.text === name)
  if (!node?.body) throw new Error(`Missing component ${name}`)
  return node.body
}

function handler(source: ts.SourceFile, owner: string, name: string, context: Record<string, unknown> = {}) {
  let expression: ts.Expression | undefined
  function visit(node: ts.Node) {
    if (ts.isVariableDeclaration(node) && node.name.getText(source) === name) expression = node.initializer
    ts.forEachChild(node, visit)
  }
  visit(component(source, owner))
  if (!expression) throw new Error(`Missing handler ${owner}.${name}`)
  const deniedCan = vi.fn(() => false)
  const dependencies = { can: deniedCan, canRef: { current: deniedCan }, useCallback: (callback: unknown) => callback, rawEmail: '', boardData: {}, findColumn: vi.fn(), ...context }
  const output = ts.transpileModule(`const action = ${expression.getText(source)}`, { compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS } }).outputText
  return new Function(...Object.keys(dependencies), `${output}\nreturn action`)(...Object.values(dependencies)) as (...args: unknown[]) => Promise<void> | void
}

describe('tracker effective-capability controls', () => {
  it.each([
    ['SavedJobsPanel', 'save'], ['SavedJobsPanel', 'startEdit'], ['SavedJobsPanel', 'track'],
    ['AlertsPanel', 'save'], ['AlertsPanel', 'startEdit'],
    ['ContactsPanel', 'saveContact'], ['ContactsPanel', 'saveCompany'], ['ContactsPanel', 'editContact'], ['ContactsPanel', 'editCompany'],
    ['ApplicationWorkflowPanel', 'saveReminder'], ['ApplicationWorkflowPanel', 'saveInterview'], ['ApplicationWorkflowPanel', 'editReminder'], ['ApplicationWorkflowPanel', 'editInterview'],
    ['OutreachDraftPanel', 'generateDraft'], ['EmailStatusReviewPanel', 'parseEmail'],
    ['TrackerPage', 'handleDragStart'], ['TrackerPage', 'handleStatusChange'], ['EditApplicationModal', 'handleSubmit'],
  ])('blocks %s.%s before state changes or network calls when unavailable', async (owner, name) => {
    const action = handler(tracker, owner, name)
    await action({ preventDefault: vi.fn() })
  })

  it('blocks application submission from an already-open add modal', async () => {
    await handler(addModal, 'AddApplicationModal', 'handleSubmit')({ preventDefault: vi.fn() })
  })

  it.each(['handleDragOver', 'handleDragEnd'])('restores an optimistic drag if access is revoked before %s', async (name) => {
    const restoreCancelledDrag = vi.fn()
    await handler(tracker, 'TrackerPage', name, { restoreCancelledDrag })({})
    expect(restoreCancelledDrag).toHaveBeenCalledOnce()
  })

  it('reads the current capability when invoking an existing status callback', async () => {
    const canRef = { current: vi.fn(() => true) }
    const findColumn = vi.fn()
    const action = handler(tracker, 'TrackerPage', 'handleStatusChange', { canRef, findColumn })
    canRef.current = vi.fn(() => false)
    await action('app-id', 'offer')
    expect(canRef.current).toHaveBeenCalledWith('e05')
    expect(findColumn).not.toHaveBeenCalled()
  })

  it('requires both application and saved-job access to track a saved role', async () => {
    for (const denied of ['e05', 'e06']) {
      await handler(tracker, 'SavedJobsPanel', 'track', { can: (key: string) => key !== denied })({ id: 'saved' })
    }
  })

  it('allows pausing an existing alert while denying resume', async () => {
    const updateAlert = vi.fn().mockResolvedValue({ id: 'alert', active: false })
    const setAlerts = vi.fn()
    const action = handler(tracker, 'AlertsPanel', 'toggle', { apiClient: { updateAlert }, setAlerts })
    await action({ id: 'alert', active: false })
    expect(updateAlert).not.toHaveBeenCalled()
    await action({ id: 'alert', active: true })
    expect(updateAlert).toHaveBeenCalledWith('alert', { active: false })
  })
})
