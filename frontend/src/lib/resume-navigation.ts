import type { ResumeResponse } from './api-client'
import { isBuilderResume } from './resume-kind'

type ResumeEditorIdentity = Pick<ResumeResponse,
  'id' | 'user_id' | 'access_role' | 'content_source' | 'builder_status' |
  'parent_resume_id' | 'selected_template_id' | 'structured_content' | 'document_type'
>

export function resumeSourceEditorHref(resumeId: string): string {
  return `/workspace/${encodeURIComponent(resumeId)}/edit`
}

export function resumeBuilderHref(resumeId: string): string {
  return `/workspace/builder/${encodeURIComponent(resumeId)}`
}

/** Continue an owner's guided draft; other document workflows retain their editor. */
export function resumeEditorHref(
  resume: ResumeEditorIdentity,
  authenticatedUserId: string | null,
  isVariant = false,
): string {
  const isOwner = Boolean(authenticatedUserId) && resume.user_id === authenticatedUserId &&
    (resume.access_role === undefined || resume.access_role === 'owner')
  const canContinueBuilder = isOwner && !isVariant && !resume.parent_resume_id &&
    isBuilderResume(resume) && resume.builder_status === 'active' &&
    (!resume.document_type || resume.document_type === 'resume')
  return canContinueBuilder ? resumeBuilderHref(resume.id) : resumeSourceEditorHref(resume.id)
}
