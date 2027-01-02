import { renderToStaticMarkup } from 'react-dom/server'
import { JSDOM } from 'jsdom'
import { describe, expect, it, vi } from 'vitest'

const fixture = vi.hoisted(() => ({
  getPortfolio: vi.fn(),
}))

vi.mock('next/navigation', () => ({
  notFound: vi.fn(() => {
    throw new Error('notFound')
  }),
}))
vi.mock('@/lib/api-client', () => ({
  apiClient: { getPortfolio: fixture.getPortfolio },
}))
vi.mock('@/components/portfolio/PortfolioAnalytics', () => ({
  default: () => null,
}))
vi.mock('@/lib/analytics/portfolio', () => ({
  recordPortfolioContact: vi.fn(),
}))

import PortfolioPage from '@/app/u/[username]/page'

function portfolio(theme: string) {
  return {
    username: 'alice',
    name: 'Alice Example',
    tagline: 'Accessible portfolio tagline',
    theme,
    resumes: [
      {
        id: 'resume-1',
        title: 'Software Engineer Resume',
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
        accessible_text: 'Alice Example\nSoftware Engineer',
      },
    ],
  }
}

async function renderPortfolio(theme = 'dark') {
  fixture.getPortfolio.mockResolvedValue(portfolio(theme))
  const element = await PortfolioPage({ params: Promise.resolve({ username: 'alice' }) })
  const html = renderToStaticMarkup(element)
  return { html, document: new JSDOM(html).window.document }
}

describe('public portfolio accessibility semantics', () => {
  it('renders one h1, section h2s, and h3 resume titles inside a list of articles', async () => {
    const { document } = await renderPortfolio('dark')

    expect(Array.from(document.querySelectorAll('h1')).map((node) => node.textContent)).toEqual([
      'Alice Example',
    ])
    expect(Array.from(document.querySelectorAll('h2')).map((node) => node.textContent)).toEqual([
      'Resumes',
      'Contact',
    ])
    expect(Array.from(document.querySelectorAll('h3')).map((node) => node.textContent)).toEqual([
      'Software Engineer Resume',
    ])

    const list = document.querySelector('ul')
    expect(list).not.toBeNull()
    const item = list?.querySelector(':scope > li')
    expect(item).not.toBeNull()
    const article = item?.querySelector('article')
    expect(article).not.toBeNull()
    const title = article?.querySelector('h3')
    expect(title?.id).toBe('resume-resume-1-title')
    expect(article?.getAttribute('aria-labelledby')).toBe(title?.id)
  })

  it('labels navigation and gives the resume text a focusable accessible scroll region', async () => {
    const { document } = await renderPortfolio('dark')

    expect(document.querySelector('nav[aria-label="Portfolio sections"]')).not.toBeNull()
    expect(document.querySelector('nav[aria-label="Footer"]')).toBeNull()
    expect(document.querySelector('footer')?.textContent).toContain('Powered by')

    const pre = document.querySelector('pre')
    expect(pre?.getAttribute('tabindex')).toBe('0')
    expect(pre?.getAttribute('role')).toBe('region')
    expect(pre?.getAttribute('aria-label')).toBe('Software Engineer Resume accessible resume text')
    expect(pre?.textContent).toContain('Alice Example')
  })

  it('labels the contact form controls', async () => {
    const { document } = await renderPortfolio('dark')

    const labels = Array.from(document.querySelectorAll('form label')).map((label) => label.textContent)
    expect(labels).toEqual(['Name', 'Email', 'Message'])
    expect(document.querySelectorAll('form input, form textarea')).toHaveLength(3)
  })
})
