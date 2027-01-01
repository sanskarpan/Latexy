'use client'

import { useEffect, useRef, useState, type ReactNode } from 'react'

/** Prefetch panels roughly one screen ahead so scroll reveals feel immediate. */
export const ADMIN_LAZY_ROOT_MARGIN = '360px 0px'

interface AdminLazyMountProps {
  children: ReactNode
  /** Section ids inside the panel that deep links may target with location.hash. */
  sectionIds?: readonly string[]
  /** Optional id on the wrapper itself, also matched against the URL hash. */
  id?: string
  /** Accessible placeholder label shown while waiting for viewport proximity. */
  label?: string
  className?: string
}

function hashTarget(): string | null {
  if (typeof window === 'undefined') return null
  const hash = window.location.hash
  if (!hash || hash === '#') return null
  try {
    return decodeURIComponent(hash.slice(1))
  } catch {
    return hash.slice(1)
  }
}

export default function AdminLazyMount({
  children,
  sectionIds,
  id,
  label = 'Panel loads when scrolled into view.',
  className,
}: AdminLazyMountProps) {
  const ref = useRef<HTMLDivElement>(null)
  const [mounted, setMounted] = useState(false)
  const sectionKey = sectionIds?.join('\u0000') ?? ''

  useEffect(() => {
    if (mounted) return
    const targets = sectionKey ? sectionKey.split('\u0000') : []
    const matchesHash = () => {
      const target = hashTarget()
      if (!target) return false
      return target === id || targets.includes(target)
    }
    if (matchesHash()) {
      setMounted(true)
      return
    }
    if (typeof IntersectionObserver !== 'function') {
      // Older or hardened browsers keep the whole control plane usable.
      setMounted(true)
      return
    }
    const node = ref.current
    if (!node) {
      setMounted(true)
      return
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting || entry.intersectionRatio > 0)) {
          setMounted(true)
          observer.disconnect()
        }
      },
      { rootMargin: ADMIN_LAZY_ROOT_MARGIN, threshold: 0 },
    )
    observer.observe(node)
    const onHashChange = () => {
      if (matchesHash()) {
        observer.disconnect()
        setMounted(true)
      }
    }
    window.addEventListener('hashchange', onHashChange)
    return () => {
      observer.disconnect()
      window.removeEventListener('hashchange', onHashChange)
    }
  }, [id, mounted, sectionKey])

  useEffect(() => {
    if (!mounted) return
    const targets = sectionKey ? sectionKey.split('\u0000') : []
    let frame = 0
    let attempts = 0
    let observer: MutationObserver | null = null
    const scrollIfPresent = (): boolean => {
      const target = hashTarget()
      if (!target || (target !== id && !targets.includes(target))) return true
      const node = document.getElementById(target)
      if (!node) return false
      node.scrollIntoView?.({ block: 'start' })
      return true
    }
    const scheduleScroll = () => {
      window.cancelAnimationFrame(frame)
      frame = window.requestAnimationFrame(() => {
        if (scrollIfPresent()) {
          observer?.disconnect()
          observer = null
          return
        }
        if (attempts++ < 180) scheduleScroll()
      })
    }
    const start = () => {
      attempts = 0
      scheduleScroll()
      if (typeof MutationObserver !== 'undefined') {
        observer?.disconnect()
        observer = new MutationObserver(() => {
          if (scrollIfPresent()) {
            observer?.disconnect()
            observer = null
          }
        })
        observer.observe(document.body, { childList: true, subtree: true })
      }
    }
    start()
    window.addEventListener('hashchange', start)
    return () => {
      window.cancelAnimationFrame(frame)
      observer?.disconnect()
      window.removeEventListener('hashchange', start)
    }
  }, [id, mounted, sectionKey])

  return (
    <div
      ref={ref}
      id={id}
      className={className}
      data-admin-lazy={mounted ? 'mounted' : 'pending'}
      aria-busy={mounted ? undefined : true}
    >
      {mounted ? (
        children
      ) : (
        <div
          role="status"
          aria-live="polite"
          data-admin-lazy-placeholder
          className="flex min-h-[240px] items-center justify-center rounded-[var(--radius-lg)] border border-dashed border-line bg-surface px-4 py-6 text-center text-xs text-fg-3"
        >
          {label}
        </div>
      )}
    </div>
  )
}
