import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { paginateFeatures } from '@/lib/admin-entitlements'

const adminSource = readFileSync(new URL('../app/admin/page.tsx', import.meta.url), 'utf8')

describe('admin capability matrix pagination', () => {
  it('renders at most 50 capability rows per page', () => {
    const features = Array.from({ length: 165 }, (_, index) => index)
    const first = paginateFeatures(features, 0, 50)
    expect(first.items).toHaveLength(50)
    expect(first.pageCount).toBe(4)
    expect(first.start).toBe(0)
    expect(first.end).toBe(50)

    const last = paginateFeatures(features, 99, 50)
    expect(last.page).toBe(3)
    expect(last.items).toHaveLength(15)
    expect(last.start).toBe(150)
    expect(last.end).toBe(165)
  })

  it('clamps empty and negative pages instead of rendering an empty matrix', () => {
    expect(paginateFeatures([], 4, 50)).toMatchObject({ items: [], page: 0, pageCount: 1 })
    expect(paginateFeatures([1, 2, 3], -2, 2)).toMatchObject({ items: [1, 2], page: 0 })
  })

  it('wires the helper into the matrix with sticky filters and paged rows', () => {
    expect(adminSource).toContain('const MATRIX_PAGE_SIZE = 50')
    expect(adminSource).toContain('paginateFeatures(filteredFeatures, page, MATRIX_PAGE_SIZE)')
    expect(adminSource).toContain('{pagedGrouped.map((')
    expect(adminSource).not.toContain('{grouped.map(({ category, features }) => (')
    expect(adminSource).toContain('sticky top-0 z-20')
    expect(adminSource).toContain('aria-label="Capability pages"')
  })

  it('requires confirmation before a global kill-switch change', () => {
    expect(adminSource).toContain("if (scope === 'global'")
    expect(adminSource).toContain('window.confirm(')
    expect(adminSource).toContain('This affects every plan and account role.')
  })
})
