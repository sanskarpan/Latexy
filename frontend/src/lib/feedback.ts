/**
 * Pure helpers for customer product-feedback intake.
 *
 * Document, share, portfolio, guest-editor and workspace surfaces are excluded
 * from both the widget and analytics replay, so the guard matches the existing
 * analytics boundary. Routes are stripped of query strings, fragments and
 * opaque identifiers before they leave the browser.
 */

export const FEEDBACK_CATEGORIES = [
  'bug',
  'feature_request',
  'ux',
  'performance',
  'billing',
  'other',
] as const

export type FeedbackCategory = (typeof FEEDBACK_CATEGORIES)[number]

export const FEEDBACK_CATEGORY_LABELS: Readonly<Record<FeedbackCategory, string>> = {
  bug: 'Bug',
  feature_request: 'Feature request',
  ux: 'UX / usability',
  performance: 'Performance',
  billing: 'Billing',
  other: 'Other',
}

export const FEEDBACK_MESSAGE_MIN = 10
export const FEEDBACK_MESSAGE_MAX = 4000
export const FEEDBACK_ROUTE_MAX = 128

const BLOCKED_FEEDBACK_SURFACE =
  /^\/(?:workspace|workspaces|try|r|u|share|portfolio|application-signal)(?:\/|$)/i

const SAFE_FEEDBACK_ROUTE = /^\/[A-Za-z0-9/_.:-]{0,127}$/

export function isFeedbackBlockedPath(pathname: string | null | undefined): boolean {
  const clean = (pathname ?? '').split('?')[0].split('#')[0] || '/'
  return BLOCKED_FEEDBACK_SURFACE.test(clean)
}

export function sanitizeFeedbackRoute(pathname: string | null | undefined): string | null {
  if (!pathname) return null
  const clean = pathname.split('?')[0].split('#')[0] || '/'
  if (isFeedbackBlockedPath(clean)) return null
  const templated = clean
    .replace(/\/r\/[^/]+/g, '/r/:token')
    .replace(/\/u\/[^/]+/g, '/u/:username')
    .replace(/\/share\/[^/]+/g, '/share/:token')
    .replace(/\/portfolio\/[^/]+/g, '/portfolio/:username')
    .replace(/\/workspace\/[^/]+/g, '/workspace/:resumeId')
    .replace(/\/workspaces\/[^/]+/g, '/workspaces/:workspaceId')
    .slice(0, FEEDBACK_ROUTE_MAX)
  if (!SAFE_FEEDBACK_ROUTE.test(templated)) return null
  if (templated.includes('//') || templated.split('/').some((part) => part === '..' || part === '.')) {
    return null
  }
  return templated
}

export function isFeedbackMessageValid(message: string): boolean {
  const trimmed = message.trim()
  return trimmed.length >= FEEDBACK_MESSAGE_MIN && trimmed.length <= FEEDBACK_MESSAGE_MAX
}
