/**
 * Public share links have three distinct 404 meanings:
 *
 * - the token never existed or was revoked;
 * - the token is valid but the owner has no accepted PDF yet;
 * - an accepted PDF existed but its artifact is no longer retrievable.
 *
 * The API sends those meanings in ``detail``; classify before choosing copy so
 * a valid-but-uncompiled link is never described as revoked.
 */

export type ShareLinkErrorKind = 'revoked' | 'no-artifact' | 'artifact-unavailable' | 'unknown'

export interface ShareLinkErrorCopy {
  title: string
  message: string
  /** True when the viewer needs to compile/accept a PDF in their workspace. */
  needsOwnerAction: boolean
}

export const SHARE_LINK_ERROR_COPY: Record<Exclude<ShareLinkErrorKind, 'unknown'>, ShareLinkErrorCopy> = {
  revoked: {
    title: 'Link unavailable',
    message: 'This share link has been revoked or does not exist.',
    needsOwnerAction: false,
  },
  'no-artifact': {
    title: 'No accepted PDF yet',
    message: 'This share link is valid, but the owner has not accepted a compiled PDF yet. '
      + 'The owner can open the résumé in Latexy, compile it, and accept the latest build. '
      + 'Once an accepted PDF exists, this link will show it automatically.',
    needsOwnerAction: true,
  },
  'artifact-unavailable': {
    title: 'Accepted PDF unavailable',
    message: 'This share link is valid, but the accepted PDF can no longer be retrieved. '
      + 'The owner can recompile the résumé and accept the new build to restore this link.',
    needsOwnerAction: true,
  },
}

export function classifyShareLinkError(message: string): ShareLinkErrorKind {
  const normalized = message.trim().toLowerCase()
  if (!normalized) return 'unknown'
  // Check the no-artifact and expired-artifact details before the generic 404
  // marker, because every one of these responses uses HTTP 404.
  if (
    normalized.includes('no compiled pdf')
    || normalized.includes('has not been compiled')
    || normalized.includes('not been compiled yet')
    || normalized.includes('compile your resume first')
    || normalized.includes('compile it first')
  ) {
    return 'no-artifact'
  }
  if (
    normalized.includes('pdf no longer available')
    || normalized.includes('recompile your resume')
    || normalized.includes('recompile the resume')
  ) {
    return 'artifact-unavailable'
  }
  if (
    normalized.includes('not found')
    || normalized.includes('revoked')
    || normalized.includes('http 404')
  ) {
    return 'revoked'
  }
  return 'unknown'
}
