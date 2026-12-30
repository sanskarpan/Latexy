import { notFound } from 'next/navigation'
import type { Metadata } from 'next'
import { apiClient, type PortfolioResponse } from '@/lib/api-client'
import PortfolioAnalytics from '@/components/portfolio/PortfolioAnalytics'
import ContactForm from './ContactForm'

interface PageProps {
  params: Promise<{ username: string }>
}

export async function generateMetadata({ params }: PageProps): Promise<Metadata> {
  const { username } = await params
  return {
    title: `${username} — Portfolio`,
    description: `Public portfolio for ${username} on Latexy`,
  }
}

async function fetchPortfolio(username: string): Promise<PortfolioResponse | null> {
  try {
    return await apiClient.getPortfolio(username)
  } catch {
    return null
  }
}

export default async function PortfolioPage({ params }: PageProps) {
  const { username } = await params
  const portfolio = await fetchPortfolio(username)

  if (!portfolio) notFound()

  const { name, tagline, theme, resumes } = portfolio

  const themeClass =
    theme === 'dark'
      ? 'bg-gray-950 text-gray-100'
      : theme === 'professional'
        ? 'bg-slate-50 text-slate-900'
        : 'bg-white text-gray-900'

  const accentClass = theme === 'dark' ? 'text-blue-400' : 'text-blue-600'

  const cardClass =
    theme === 'dark'
      ? 'bg-gray-900 border-gray-800'
      : theme === 'professional'
        ? 'bg-white border-slate-200 shadow-sm'
        : 'bg-gray-50 border-gray-200'

  const headerClass =
    theme === 'dark'
      ? 'border-gray-800 bg-gray-950/90 backdrop-blur'
      : theme === 'professional'
        ? 'border-slate-200 bg-slate-50/90 backdrop-blur'
        : 'border-gray-200 bg-white/90 backdrop-blur'

  const mutedClass =
    theme === 'dark'
      ? 'text-gray-300'
      : theme === 'professional'
        ? 'text-slate-600'
        : 'text-gray-600'

  return (
    <div className={`ph-no-capture min-h-screen ${themeClass}`} data-ph-no-capture>
      <PortfolioAnalytics username={username} />
      {/* Header */}
      <header className={`sticky top-0 z-50 border-b ${headerClass}`}>
        <div className="mx-auto max-w-5xl px-6 h-14 flex items-center justify-between">
          <span className="font-bold text-lg">{name || username}</span>
          <nav aria-label="Portfolio sections" className="flex gap-6 text-sm">
            <a href="#resumes" className={`${accentClass} hover:underline`}>Resumes</a>
            <a href="#contact" className={`${accentClass} hover:underline`}>Contact</a>
          </nav>
        </div>
      </header>

      {/* Hero */}
      <section className="mx-auto max-w-5xl px-6 py-16" aria-labelledby="portfolio-name-heading">
        <h1 id="portfolio-name-heading" className="text-4xl font-extrabold tracking-tight sm:text-5xl">
          {name || username}
        </h1>
        {tagline && (
          <p className={`mt-4 text-xl max-w-xl ${mutedClass}`}>{tagline}</p>
        )}
      </section>

      {/* Resumes */}
      <section className="mx-auto max-w-5xl px-6 pb-12" id="resumes" aria-labelledby="resumes-heading">
        <h2 id="resumes-heading" className="text-2xl font-bold mb-6 pb-2 border-b border-current/20">
          Resumes
        </h2>
        {resumes.length === 0 ? (
          <p className={mutedClass}>No public resumes yet.</p>
        ) : (
          <ul className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {resumes.map((r) => (
              <li key={r.id}>
                <article
                  aria-labelledby={`resume-${r.id}-title`}
                  className={`h-full rounded-xl border p-5 transition hover:border-blue-500 ${cardClass}`}
                >
                  <h3 id={`resume-${r.id}-title`} className="font-semibold">
                    {r.title}
                  </h3>
                  <p className={`text-sm mt-1 ${mutedClass}`}>
                    Updated{' '}
                    {new Date(r.updated_at).toLocaleDateString('en-US', {
                      month: 'short',
                      year: 'numeric',
                    })}
                  </p>
                  <details className="mt-4 text-sm">
                    <summary className={`cursor-pointer font-medium ${accentClass}`}>
                      Read accessible resume text
                    </summary>
                    <pre
                      tabIndex={0}
                      role="region"
                      aria-label={`${r.title} accessible resume text`}
                      className="mt-3 max-h-80 overflow-auto whitespace-pre-wrap break-words rounded-[var(--radius-md)] font-sans text-sm leading-6"
                    >
                      {r.accessible_text || 'No readable text is available for this resume.'}
                    </pre>
                  </details>
                </article>
              </li>
            ))}
          </ul>
        )}
      </section>

      {/* Contact */}
      <section className="mx-auto max-w-5xl px-6 pb-16" id="contact" aria-labelledby="contact-heading">
        <h2 id="contact-heading" className="text-2xl font-bold mb-6 pb-2 border-b border-current/20">
          Contact
        </h2>
        <ContactForm username={username} theme={theme} />
      </section>

      {/* Footer */}
      <footer className={`text-center py-8 text-sm ${mutedClass}`}>
        <nav aria-label="Footer" className="inline">
          Powered by{' '}
          <a
            href="https://latexy.xyz"
            target="_blank"
            rel="noopener noreferrer"
            className={accentClass}
          >
            Latexy
          </a>
        </nav>
      </footer>
    </div>
  )
}
