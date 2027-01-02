import { describe, expect, it } from 'vitest'
import { paginateFeatures } from '@/lib/admin-entitlements'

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
})
