import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import type { ResumeResponse } from '@/lib/api-client'
import {
  isBuilderResume,
  isLinkedBuilderVariant,
  resolveResumeKind,
  resumeKindLabel,
  resumeRouteFailure,
} from '@/lib/resume-kind'
import { resumeEditorHref, resumeSourceEditorHref } from '@/lib/resume-navigation'
import { cloneStructuredResume } from '@/lib/resume-builder'

type Identity = Parameters<typeof resolveResumeKind>[0]

const builderResume = {
  id: 'builder-1', user_id: 'owner-1', access_role: 'owner',
  content_source: 'builder', builder_status: 'active',
  selected_template_id: 'template-1', structured_content: cloneStructuredResume(),
  parent_resume_id: null, document_type: 'resume',
} satisfies Identity & Pick<ResumeResponse, 'id' | 'user_id' | 'access_role' | 'document_type'>

const importedResume = {
  ...builderResume,
  id: 'imported-1', content_source: 'manual_latex', builder_status: 'detached',
  selected_template_id: null, structured_content: null,
} satisfies Identity & Pick<ResumeResponse, 'id' | 'user_id' | 'access_role' | 'document_type'>

const linkedVariant = {
  ...builderResume,
  id: 'variant-1', content_source: 'builder_variant', builder_status: 'active',
  structured_content: null, parent_resume_id: 'builder-1',
} satisfies Identity & Pick<ResumeResponse, 'id' | 'user_id' | 'access_role' | 'document_type'>

const forkedLegacy = {
  ...builderResume,
  id: 'fork-1', content_source: 'manual_latex', builder_status: 'detached',
  structured_content: null, parent_resume_id: 'imported-1',
} satisfies Identity & Pick<ResumeResponse, 'id' | 'user_id' | 'access_role' | 'document_type'>

const detachedBuilder = {
  ...builderResume,
  id: 'detached-1', builder_status: 'detached',
} satisfies Identity & Pick<ResumeResponse, 'id' | 'user_id' | 'access_role' | 'document_type'>

describe('resume kind resolution', () => {
  it('recognises builder, linked variant and imported documents', () => {
    expect(resolveResumeKind(builderResume)).toBe('builder')
    expect(resolveResumeKind(linkedVariant)).toBe('builder_variant')
    expect(resolveResumeKind(importedResume)).toBe('legacy')
    expect(resolveResumeKind(forkedLegacy)).toBe('legacy')
  })

  it('keeps the structured data of a detached builder resume for reattachment', () => {
    expect(resolveResumeKind(detachedBuilder)).toBe('builder')
    expect(isBuilderResume(detachedBuilder)).toBe(true)
  })

  it('does not treat partial builder payloads as builder documents', () => {
    expect(isBuilderResume({ ...builderResume, structured_content: null })).toBe(false)
    expect(isBuilderResume({ ...builderResume, selected_template_id: null })).toBe(false)
    expect(isBuilderResume(importedResume)).toBe(false)
  })

  it('only links variants that point at a builder source', () => {
    expect(isLinkedBuilderVariant(linkedVariant)).toBe(true)
    expect(isLinkedBuilderVariant({ ...linkedVariant, parent_resume_id: null })).toBe(false)
    expect(isLinkedBuilderVariant(forkedLegacy)).toBe(false)
  })

  it('labels every kind without claiming imported documents are builder documents', () => {
    expect(resumeKindLabel('builder')).toBe('Builder resume')
    expect(resumeKindLabel('builder_variant')).toBe('Builder variant')
    expect(resumeKindLabel('legacy')).toBe('Imported LaTeX resume')
  })
})

describe('resume kind routing', () => {
  it('sends owners of active builder resumes to the builder', () => {
    expect(resumeEditorHref(builderResume, 'owner-1')).toBe('/workspace/builder/builder-1')
  })

  it('sends imported, detached and forked documents to the one source editor', () => {
    expect(resumeEditorHref(importedResume, 'owner-1')).toBe('/workspace/imported-1/edit')
    expect(resumeEditorHref(detachedBuilder, 'owner-1')).toBe('/workspace/detached-1/edit')
    expect(resumeEditorHref(forkedLegacy, 'owner-1')).toBe('/workspace/fork-1/edit')
    expect(resumeEditorHref(linkedVariant, 'owner-1')).toBe('/workspace/variant-1/edit')
    expect(resumeEditorHref(builderResume, 'owner-1', true)).toBe('/workspace/builder-1/edit')
  })

  it('encodes document identities as a single source-editor segment', () => {
    expect(resumeSourceEditorHref('doc/with spaces')).toBe('/workspace/doc%2Fwith%20spaces/edit')
    expect(resumeEditorHref({ ...builderResume, id: 'doc/with spaces' }, 'owner-1')).toBe('/workspace/builder/doc%2Fwith%20spaces')
  })

  it('recognises the server errors that must become actionable route states', () => {
    expect(resumeRouteFailure(new Error('HTTP 404: Builder data not available for this resume'))).toBe('builder_unavailable')
    expect(resumeRouteFailure(new Error('HTTP 409: This is not a source-linked builder variant'))).toBe('not_linked_variant')
    expect(resumeRouteFailure(new Error('HTTP 500: Something else'))).toBeNull()
    expect(resumeRouteFailure(null)).toBeNull()
  })
})

describe('legacy editing surface contract', () => {
  const editor = readFileSync(new URL('../app/workspace/[resumeId]/edit/page.tsx', import.meta.url), 'utf8')
  const builder = readFileSync(new URL('../app/workspace/builder/[resumeId]/page.tsx', import.meta.url), 'utf8')
  const variant = readFileSync(new URL('../app/workspace/variant/[resumeId]/page.tsx', import.meta.url), 'utf8')

  it('forces source mode for imported documents and hides Builder field modes', () => {
    expect(editor).toContain('const legacySourceOnly = resumeKind === \'legacy\' && !isLinkedVariant')
    expect(editor).toContain('shouldFallbackFromDeniedVisualMode || legacySourceOnly ? \'source\' : engineMode')
    expect(editor).toContain('!legacySourceOnly && <button disabled={!engineSupported}')
    expect(editor).toContain('!legacySourceOnly && <CapabilityGate feature="b10">')
    expect(editor).toContain('Imported LaTeX resume.')
    expect(editor).toContain('Create a Builder resume')
  })

  it('offers a source CTA when fields cannot represent the layout', () => {
    expect(editor).toContain('onOpenSource={() => handleToggleEditorMode(\'source\')}')
    const fields = readFileSync(new URL('../components/ResumeFieldsEditor.tsx', import.meta.url), 'utf8')
    expect(fields).toContain('Edit LaTeX source')
  })

  it('turns builder and variant 404/409 responses into source-editor paths', () => {
    expect(builder).toContain('resumeRouteFailure(loadError) === \'builder_unavailable\'')
    expect(builder).toContain('Open source editor')
    expect(builder).not.toContain("router.push('/workspace')")
    expect(variant).toContain('resumeRouteFailure(loadError) === \'not_linked_variant\'')
    expect(variant).toContain('Open source editor')
  })
})
