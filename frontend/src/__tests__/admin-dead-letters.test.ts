import { describe, expect, it } from 'vitest'
import { readFileSync } from 'node:fs'

const read = (path: string) => readFileSync(new URL(path, import.meta.url), 'utf8')

describe('admin dead-letter surface', () => {
  const operations = read('../components/admin/AdminOperations.tsx')
  const component = read('../components/admin/AdminDeadLetters.tsx')
  const apiClient = read('../lib/api-client.ts')

  it('is mounted on the operations surface and reads the sanitized admin endpoint', () => {
    expect(operations).toContain("import AdminDeadLetters from '@/components/admin/AdminDeadLetters'")
    expect(operations).toContain('<AdminDeadLetters refreshKey={refreshKey} />')
    expect(component).toContain('Dead letters')
    expect(component).toContain('getAdminOperationsDlq')
    expect(apiClient).toContain('`/admin/operations/dlq${suffix}`')
    expect(apiClient).toContain('/admin/operations/dlq/${encodeURIComponent(taskName)}/${encodeURIComponent(taskId)}/retry')
    expect(apiClient).toContain('/admin/operations/dlq/${encodeURIComponent(taskName)}/${encodeURIComponent(taskId)}/resolve')
    expect(apiClient).toContain('AdminDlqResponse')
    expect(apiClient).toContain('AdminDlqMutationResponse')
  })

  it('offers retry and resolve with retry gated on the server retryable flag', () => {
    expect(component).toContain("action === 'retry'")
    expect(component).toContain('retryAdminDlqEntry')
    expect(component).toContain('resolveAdminDlqEntry')
    expect(component).toContain('disabled={busy || !entry.retryable || !entry.task_id}')
    expect(component).toContain('window.confirm')
    expect(component).toContain('Resolve')
  })

  it('never renders document or provider content from a dead-letter entry', () => {
    expect(component).not.toContain('latex_content')
    expect(component).not.toContain('job_description')
    expect(component).not.toContain('retry_kwargs')
    expect(component).not.toContain('REDIS_PASSWORD')
    expect(component).not.toContain('CELERY_BROKER_URL')
  })
})
