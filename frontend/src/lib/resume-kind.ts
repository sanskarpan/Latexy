import type { ResumeResponse } from './api-client'

/** The document shapes that have a distinct editing surface. */
export type ResumeKind = 'builder' | 'builder_variant' | 'legacy'

export type ResumeKindIdentity = Pick<ResumeResponse,
  'content_source' | 'builder_status' | 'parent_resume_id' | 'selected_template_id' | 'structured_content'
>

/** A builder-backed document keeps its structured data even while detached. */
export function isBuilderResume(resume: ResumeKindIdentity): boolean {
  return resume.content_source === 'builder'
    && Boolean(resume.selected_template_id)
    && Boolean(resume.structured_content)
}

/** Only variants created from an active builder resume have a visibility editor. */
export function isLinkedBuilderVariant(resume: ResumeKindIdentity): boolean {
  return resume.content_source === 'builder_variant' && Boolean(resume.parent_resume_id)
}

/**
 * Imported LaTeX/PDF uploads and manual source documents are `legacy`. They have
 * no structured fields to edit, so the source editor is their one coherent path.
 */
export function resolveResumeKind(resume: ResumeKindIdentity): ResumeKind {
  if (isLinkedBuilderVariant(resume)) return 'builder_variant'
  if (isBuilderResume(resume)) return 'builder'
  return 'legacy'
}

export function resumeKindLabel(kind: ResumeKind): string {
  if (kind === 'builder') return 'Builder resume'
  if (kind === 'builder_variant') return 'Builder variant'
  return 'Imported LaTeX resume'
}

/** Server responses that mean "wrong editor for this document", not "retry". */
export type ResumeRouteFailure = 'builder_unavailable' | 'not_linked_variant'

export function resumeRouteFailure(error: unknown): ResumeRouteFailure | null {
  const message = error instanceof Error ? error.message : String(error ?? '')
  if (message.includes('Builder data not available')) return 'builder_unavailable'
  if (message.includes('not a source-linked builder variant')) return 'not_linked_variant'
  return null
}
