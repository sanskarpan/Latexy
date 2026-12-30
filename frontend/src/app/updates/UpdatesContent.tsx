import type { ReactNode } from 'react'
import Link from 'next/link'
import { MotionItem, MotionReveal, MotionStagger } from '@/components/marketing/MotionPrimitives'
import ChangelogTracker from '@/components/analytics/ChangelogTracker'
import { changelog as updates } from '@/data/changelog'

function StaticWrapper({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={className}>{children}</div>
}

export default function UpdatesContent({ staticFallback = false }: { staticFallback?: boolean }) {
  const Reveal = staticFallback ? StaticWrapper : MotionReveal
  const Stagger = staticFallback ? StaticWrapper : MotionStagger
  const Item = staticFallback ? StaticWrapper : MotionItem
  return (
    <div className="bg-bg text-fg">
      <ChangelogTracker />
      {/* ── masthead ── */}
      <section className="mx-auto max-w-6xl px-5 py-16 sm:px-8 lg:py-24">
        <Reveal>
          <span className="font-ui text-xs uppercase tracking-[0.18em] text-fg-3">Updates</span>
          <h1 className="mt-5 max-w-[18ch] text-balance font-display text-[clamp(2.4rem,6vw,4.6rem)] font-semibold leading-[1.0] tracking-[-0.025em] text-fg">
            Shipping log and <span className="text-accent">platform progress.</span>
          </h1>
          <p className="mt-6 max-w-[46ch] font-body text-lg text-fg-2">
            Product and engineering updates published with clear release dates and impact notes.
          </p>
          <p className="mt-4 text-sm text-fg-3">
            Have an idea for what comes next?{' '}
            <Link
              href="/feature-requests"
              className="underline decoration-line underline-offset-4 hover:text-fg"
            >
              Vote on feature requests
            </Link>{' '}
            or browse the{' '}
            <Link
              href="/roadmap"
              className="underline decoration-line underline-offset-4 hover:text-fg"
            >
              public roadmap
            </Link>
            .
          </p>
        </Reveal>
      </section>

      {/* ── changelog ── */}
      <section className="mx-auto max-w-6xl px-5 pb-24 sm:px-8">
        <Stagger className="border-t border-line">
          {updates.map((item) => (
            <Item key={item.id}>
              <article
                data-changelog-entry-id={item.id}
                className="grid gap-4 border-b border-line py-10 md:grid-cols-[.85fr_2.15fr] md:gap-10"
              >
                <div className="flex items-baseline gap-3 md:flex-col md:items-start md:gap-2">
                  <time className="font-ui text-xs uppercase tracking-[0.14em] text-fg-3">{item.date}</time>
                </div>
                <div>
                  <h2 className="font-display text-2xl font-semibold text-fg">
                    {item.href ? (
                      <a
                        href={item.href}
                        data-changelog-entry-link
                        className="transition hover:text-accent focus:outline-none focus-visible:ring-2 focus-visible:ring-accent"
                      >
                        {item.title}
                      </a>
                    ) : (
                      item.title
                    )}
                  </h2>
                  <ul className="mt-4 space-y-3">
                    {item.points.map((point) => (
                      <li key={point} className="flex gap-3 font-body text-fg-2">
                        <span aria-hidden className="mt-[0.55em] h-px w-4 shrink-0 bg-accent" />
                        <span className="leading-relaxed">{point}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              </article>
            </Item>
          ))}
        </Stagger>
      </section>
    </div>
  )
}
