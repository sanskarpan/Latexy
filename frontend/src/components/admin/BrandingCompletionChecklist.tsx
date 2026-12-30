'use client'

import type {
  TenantBrandingFieldKey,
  TenantBrandingSummary,
} from '@/lib/api-client'

const BRANDING_FIELD_ORDER: TenantBrandingFieldKey[] = ['logo_url', 'primary_color', 'custom_domain']
const BRANDING_FIELD_LABELS: Record<TenantBrandingFieldKey, string> = {
  logo_url: 'Logo',
  primary_color: 'Primary color',
  custom_domain: 'Custom domain',
}

export function formatBrandingTimestamp(value: string | null | undefined): string {
  if (!value) return 'Never'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Unknown' : date.toLocaleString()
}

export function BrandingCompletionChecklist({ branding }: { branding?: TenantBrandingSummary | null }) {
  if (!branding) return null
  const completed = new Set(branding.completed_fields ?? [])
  const percent = Number.isFinite(branding.completion_percent) ? branding.completion_percent : 0
  return (
    <section className="rounded-[var(--radius-lg)] border border-line bg-surface p-5 space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-[10px] uppercase tracking-[0.25em] text-fg-3">Branding completion</p>
        <span className="rounded-full bg-surface-2 px-2 py-0.5 text-[10px] font-semibold text-fg-2">
          {percent.toFixed(0)}% complete
        </span>
      </div>
      <div className="h-1.5 w-full overflow-hidden rounded-full bg-surface-2" aria-hidden="true">
        <div className="h-full rounded-full bg-accent" style={{ width: `${Math.min(100, Math.max(0, percent))}%` }} />
      </div>
      <p className="text-xs text-fg-2">
        {branding.completed_count ?? completed.size} of {branding.total_fields} fields complete
      </p>
      <ul className="space-y-2">
        {BRANDING_FIELD_ORDER.map((field) => {
          const status = branding.fields?.[field]
          const isComplete = Boolean(status?.complete)
          return (
            <li key={field} className="rounded-[var(--radius-md)] border border-line bg-bg px-3 py-2">
              <div className="flex items-center justify-between gap-2 text-xs">
                <span className="font-medium text-fg">{BRANDING_FIELD_LABELS[field]}</span>
                <span className={isComplete ? 'text-emerald-500' : 'text-amber-600'}>
                  {isComplete
                    ? 'Complete'
                    : field === 'custom_domain' && status?.configured && !status?.verified
                      ? 'Configured, not verified'
                      : 'Missing'}
                </span>
              </div>
              <p className="mt-1 text-[11px] leading-relaxed text-fg-3">
                {branding.definitions?.[field]}
              </p>
            </li>
          )
        })}
      </ul>
      <div className="grid grid-cols-1 gap-1 text-[11px] text-fg-3 sm:grid-cols-2">
        <p>
          <span className="text-fg-2">Completed: </span>
          {(branding.completed_fields ?? []).length > 0
            ? branding.completed_fields.map((field) => BRANDING_FIELD_LABELS[field] ?? field).join(', ')
            : 'None'}
        </p>
        <p>
          <span className="text-fg-2">Missing: </span>
          {(branding.missing_fields ?? []).length > 0
            ? branding.missing_fields.map((field) => BRANDING_FIELD_LABELS[field] ?? field).join(', ')
            : 'None'}
        </p>
      </div>
      <div className="space-y-1 text-[11px] text-fg-3">
        <p>
          <span className="text-fg-2">Last updated: </span>
          {formatBrandingTimestamp(branding.last_updated)}
        </p>
        {branding.notes?.[0] && <p>{branding.notes[0]}</p>}
      </div>
    </section>
  )
}

export default BrandingCompletionChecklist
