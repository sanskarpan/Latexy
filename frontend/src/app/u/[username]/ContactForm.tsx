'use client'

import { FormEvent, useState } from 'react'

import { apiClient } from '@/lib/api-client'
import { recordPortfolioContact } from '@/lib/analytics/portfolio'

type ContactStatus =
  | { kind: 'idle' }
  | { kind: 'success'; message: string }
  | { kind: 'error'; message: string }

export default function ContactForm({ username, theme = 'default' }: { username: string; theme?: string }) {
  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [message, setMessage] = useState('')
  const [sending, setSending] = useState(false)
  const [status, setStatus] = useState<ContactStatus>({ kind: 'idle' })

  const isDark = theme === 'dark'
  const isProfessional = theme === 'professional'
  const labelClass = isDark ? 'text-gray-200' : isProfessional ? 'text-slate-700' : 'text-gray-700'
  const fieldClass = `rounded-lg border bg-transparent px-3 py-2 text-sm text-inherit transition focus:border-blue-500 focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-2 ${
    isDark
      ? 'border-gray-500 placeholder:text-gray-400 focus-visible:ring-offset-gray-950'
      : isProfessional
        ? 'border-slate-500 placeholder:text-slate-500 focus-visible:ring-offset-slate-50'
        : 'border-gray-500 placeholder:text-gray-500 focus-visible:ring-offset-white'
  }`
  const buttonRingClass = isDark
    ? 'focus-visible:ring-offset-gray-950'
    : isProfessional
      ? 'focus-visible:ring-offset-slate-50'
      : 'focus-visible:ring-offset-white'
  const statusClass =
    status.kind === 'success'
      ? isDark ? 'text-green-400' : 'text-green-700'
      : isDark ? 'text-red-400' : 'text-red-700'

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setSending(true)
    setStatus({ kind: 'idle' })
    try {
      await apiClient.sendPortfolioContact(username, { name, email, message })
      void recordPortfolioContact(username)
      setName('')
      setEmail('')
      setMessage('')
      setStatus({ kind: 'success', message: 'Your message was sent.' })
    } catch (error) {
      setStatus({
        kind: 'error',
        message: error instanceof Error ? error.message : 'Unable to send your message.',
      })
    } finally {
      setSending(false)
    }
  }

  return (
    <form className="grid max-w-lg grid-cols-2 gap-4" onSubmit={handleSubmit}>
      <div className="flex flex-col gap-1">
        <label htmlFor="portfolio-contact-name" className={`text-sm ${labelClass}`}>Name</label>
        <input
          id="portfolio-contact-name"
          name="name"
          value={name}
          onChange={(event) => setName(event.target.value)}
          required
          maxLength={100}
          autoComplete="name"
          placeholder="Your name"
          className={fieldClass}
        />
      </div>
      <div className="flex flex-col gap-1">
        <label htmlFor="portfolio-contact-email" className={`text-sm ${labelClass}`}>Email</label>
        <input
          id="portfolio-contact-email"
          name="email"
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          required
          maxLength={254}
          autoComplete="email"
          type="email"
          placeholder="your@email.com"
          className={fieldClass}
        />
      </div>
      <div className="col-span-2 flex flex-col gap-1">
        <label htmlFor="portfolio-contact-message" className={`text-sm ${labelClass}`}>Message</label>
        <textarea
          id="portfolio-contact-message"
          name="message"
          value={message}
          onChange={(event) => setMessage(event.target.value)}
          required
          maxLength={5000}
          rows={4}
          placeholder="Say hello…"
          className={`resize-y ${fieldClass}`}
        />
      </div>
      <div className="col-span-2 flex items-center gap-3">
        <button
          type="submit"
          disabled={sending}
          className={`rounded-lg bg-blue-600 px-5 py-2 text-sm font-semibold text-white transition focus-visible:ring-2 focus-visible:ring-blue-500 focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-60 ${buttonRingClass}`}
        >
          {sending ? 'Sending…' : 'Send'}
        </button>
        {status.kind !== 'idle' && (
          <p
            role={status.kind === 'error' ? 'alert' : 'status'}
            className={`text-sm ${statusClass}`}
          >
            {status.message}
          </p>
        )}
      </div>
    </form>
  )
}
