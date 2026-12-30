/**
 * Changelog / shipping-log entries, newest first.
 *
 * Kept in a data module (rather than inline in the page) so the log has a
 * single source of truth that's easy to append to and could later be sourced
 * from a CMS or generated from release notes.
 *
 * `id` is the stable analytics slug mirrored by
 * backend/app/services/changelog_catalog.py. Do not rename an existing id.
 */
export interface ChangelogEntry {
  id: string
  date: string
  title: string
  points: string[]
  /** Optional destination for a real entry link; omitted when none exists. */
  href?: string
}

export const changelog: ChangelogEntry[] = [
  {
    id: 'ats-score-card-page-count',
    date: 'August 24, 2026',
    title: 'ATS Score Card & Page-Count Guidance',
    points: [
      'Multi-dimensional ATS score card breaks your score into named categories with click-to-fix deep links',
      'Academic-CV aware page-count guidance',
    ],
  },
  {
    id: 'onboarding-workspace-redesign',
    date: 'August 12, 2026',
    title: 'Onboarding & Workspace Redesign',
    points: ['Faster template previews with a reworked onboarding flow', 'Refreshed workspace layout for clearer project navigation'],
  },
  {
    id: 'overleaf-style-studio-rebuild',
    date: 'August 08, 2026',
    title: 'Overleaf-Style Studio Rebuild',
    href: '/try',
    points: ['Rebuilt /try as a three-pane editor, preview, and log workspace', 'Theme-aware editor, themed 404, and a cleaned-up display type system'],
  },
  {
    id: 'guided-optimization-project-import',
    date: 'August 02, 2026',
    title: 'Guided Optimization & Project Import',
    href: '/try',
    points: ['Guided-intake direction fields now steer the optimization prompt', 'Import projects directly from GitHub and public URLs'],
  },
  {
    id: 'admin-control-plane',
    date: 'July 25, 2026',
    title: 'Admin Control Plane',
    points: ['Feature and plan toggles with role-based access control', 'Entitlement engine wired into enforcement across the API'],
  },
  {
    id: 'production-readiness-layer',
    date: 'July 03, 2026',
    title: 'Production Readiness Layer',
    points: ['Observability core with business, compile, ATS, and LLM metrics', 'API hardening, health checks, and performance instrumentation'],
  },
  {
    id: 'premium-frontend-system',
    date: 'March 06, 2026',
    title: 'New Premium Frontend System',
    href: '/',
    points: ['Rebuilt marketing experience with multi-page architecture', 'Unified dark visual language across app and marketing routes'],
  },
  {
    id: 'expanded-job-event-streaming',
    date: 'March 04, 2026',
    title: 'Expanded Job Event Streaming',
    points: ['Improved event flow for logs, progress, and token streams', 'Enhanced reliability in queue-driven execution'],
  },
  {
    id: 'byok-provider-enhancements',
    date: 'March 01, 2026',
    title: 'BYOK Provider Enhancements',
    href: '/byok',
    points: ['Improved key validation flow', 'Better provider metadata support'],
  },
]
