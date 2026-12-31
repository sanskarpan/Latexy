# PostHog integration and analytics policy

Status: **implemented** (frontend + backend + admin overview). PostHog project:
`756020`, US Cloud.

## Why PostHog sits beside the first-party analytics

Latexy already stores authoritative product events in `usage_analytics`,
compilations, optimizations, payments, subscriptions, and webhook dead letters.
Those tables remain the source of truth for billing, entitlements, and the admin
KPI cards. PostHog adds the exploration layer: funnels, paths, retention,
feature adoption, and **consented, masked session replay**.

The backend mirrors first-party events into PostHog through
`app/services/posthog_service.py`; it never replaces the database record.

## Privacy contract

These rules are enforced in code and by
`scripts/ci/no-session-recording.sh`:

1. **No browser analytics or replay before consent.** `posthog-js` is imported
   only by `frontend/src/lib/analytics/posthog.ts`. `AnalyticsProvider`
   initializes it only when `latexy-analytics-consent === "granted"`. Limited
   server-side service/billing analytics is a separate, non-replay path and is
   disclosed in the privacy policy.
2. **Total masking.** The SDK sets `mask_all_text`, `mask_all_element_attributes`,
   `session_recording.maskAllInputs`, and `session_recording.maskTextSelector: '*'`.
   The PostHog project is also set to “Total privacy (mask all text/images)”.
3. **Document surfaces are blocked.** The résumé editor, guest editor, public
   share page, and portfolio page carry `ph-no-capture` /
   `data-ph-no-capture`. The wrapper uses
   `blockSelector: '.ph-no-capture, [data-ph-no-capture]'`.
4. **No IP storage.** The PostHog project discards client IP data. The backend
   sends `$geoip_disable: true`.
5. **URLs are templated before every send.** `before_send` rewrites
   `$current_url` and `$referrer` for all SDK-created events, including
   autocapture. Pageleave capture is disabled because the SDK derives it from
   the raw browser URL, which can contain a share token.
6. **No content in events.** The frontend sanitizer drops keys matching email,
   name, résumé, LaTeX, content, prompt, text, token, secret, password, auth,
   cookie, SSN, birth, salary, job description, and cover letter. The backend
   sanitizer applies the same rule and drops nested objects/arrays.
7. **Withdrawal works.** “Privacy choices” in the footer clears consent; the
   provider stops recording, opts out, and resets the identity immediately.

If any of these change, update the privacy policy, accessibility statement, and
the CI guard in the same pull request.

## Environment variables

### Frontend (Vercel)

| Variable | Purpose |
| --- | --- |
| `NEXT_PUBLIC_POSTHOG_KEY` | Public, write-only project token (`phc_…`). |
| `NEXT_PUBLIC_POSTHOG_HOST` | Ingestion host, `https://us.i.posthog.com`. |
| `NEXT_PUBLIC_POSTHOG_UI_HOST` | App host for admin links, `https://us.posthog.com`. |
| `NEXT_PUBLIC_POSTHOG_PROJECT_ID` | `756020`; enables admin deep links. |
| `NEXT_PUBLIC_POSTHOG_INSIGHT_FUNNEL_ID` | Optional PostHog short id for the saved **Activation funnel**. Blank opens a prefilled funnel draft. |
| `NEXT_PUBLIC_POSTHOG_INSIGHT_TRENDS_ID` | Optional short id for **Product event trends**. |
| `NEXT_PUBLIC_POSTHOG_INSIGHT_PATHS_ID` | Optional short id for **Navigation paths**. |
| `NEXT_PUBLIC_POSTHOG_INSIGHT_RETENTION_ID` | Optional short id for **Weekly retention**. |
| `NEXT_PUBLIC_POSTHOG_INSIGHT_STICKINESS_ID` | Optional short id for **Feature stickiness**. |
| `NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID` | Optional short id for the **Signup drop investigation** notebook. |
| `NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID` | Optional short id for the **Compile failure investigation** notebook. |
| `NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID` | Optional short id for the **Checkout failure investigation** notebook. |
| `NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID` | Optional short id for the **AI cost spike investigation** notebook. |
| `NEXT_PUBLIC_APP_RELEASE` | Deployed git SHA or semver tag. Bounded to 64 safe characters and sent as `release` / `$release_id`; leave blank when unattested rather than inventing a version. |

All `NEXT_PUBLIC_POSTHOG_*` variables are build-time values. Vercel reads them
from project environment variables; Docker/self-host builds accept them as build
args in `frontend/Dockerfile.prod`, passed by `docker-compose.prod.yml` from
`.env.production`, and by `.github/workflows/release.yml` from repository
`vars.*` (Settings → Variables). `frontend/.env.example`,
`frontend/.env.production.example`, and `.env.production.example` list the same
names so Vercel, release, and compose builds stay in sync.

Leave the key blank to disable analytics without changing code. If the release
is not configured, quality links omit the release filter and label it as
missing instead of pretending every event belongs to an unknown release.

### Backend (Modal secret `latexy-posthog`)

| Variable | Purpose |
| --- | --- |
| `POSTHOG_API_KEY` | Same public project token; the Python SDK uses it. |
| `POSTHOG_HOST` | `https://us.i.posthog.com`; the admin query proxy derives `https://us.posthog.com` from it when `POSTHOG_API_HOST` is blank. |
| `POSTHOG_ENABLED` | `true`; set `false` for an emergency stop. |
| `POSTHOG_PERSONAL_API_KEY` | Server-only PostHog personal API key for the admin PostHog proxies. Required scopes for the CDP admin surfaces: `hog_function:read` for safe destination status and `hog_function:write` for audited disable of operator-approved destinations. Blank disables upstream admin routes with a safe `503 not_configured` response. Never copy to the frontend, logs, audit rows, or responses. |
| `POSTHOG_PROJECT_ID` | Optional fixed project id for server-side queries; defaults to the public project `756020`. Client requests never choose a project. |
| `POSTHOG_API_HOST` | Optional API host override for the server-side query proxy; must be an `https://` URL (`http://` is rejected) and blank derives `https://us.posthog.com` or `https://eu.posthog.com` from `POSTHOG_HOST`. |
| `POSTHOG_QUERY_TIMEOUT_SECONDS` | Per-query timeout (default `10` seconds, bounded). |
| `POSTHOG_QUERY_MAX_RESPONSE_BYTES` | Upstream response-size cap (default `262144` bytes, bounded). |
| `ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE` | Per-actor query limit (default `20` per minute; Redis-backed with a bounded in-memory fallback). |
| `POSTHOG_EMBED_ENABLED` | `false`; opt-in for native, allowlisted admin dashboard projections (#2171). |
| `POSTHOG_EMBED_DASHBOARDS` | Empty; bounded JSON array of `{key, dashboard_id, label, description}`. Slugs and digits-only ids only; URLs, public share/embed tokens, control characters and oversized values are rejected. |
| `POSTHOG_CDP_ENABLED` | `false`; enables the lifecycle-only CDP propagation outbox (#2172). |
| `POSTHOG_CDP_APPROVED_DESTINATION_IDS` | Empty; bounded comma-separated UUID allowlist of approved PostHog CDP destination hog-function ids. |
| `POSTHOG_PRIVACY_API_KEY` | Server-only dedicated PostHog privacy key used only for opt-out/deletion writes. Declared `repr=False`; no fallback to `POSTHOG_PERSONAL_API_KEY`; blank fails privacy writes closed (`503 not_configured`). |

The secret is attached through `_base_secrets` in `backend/modal_app.py`.
`POSTHOG_PERSONAL_API_KEY` and `POSTHOG_PRIVACY_API_KEY` are declared with
`repr=False` and must stay in the server-side `latexy-posthog` Modal secret or
backend `.env` only. They must never be prefixed with `NEXT_PUBLIC_` or included
in a browser bundle. `POSTHOG_PRIVACY_API_KEY` is a separate key with only the
privacy write scopes needed for `person:read`/`person:write`; it is never a
fallback for admin reads and the broad admin key is never used for CDP privacy
writes.

## Event taxonomy

### Frontend

| Event | Properties | Where |
| --- | --- | --- |
| `$pageview` | `path`, sanitized `$current_url`, sanitized `$referrer` | `AnalyticsProvider` on route change |
| `$autocapture` | sanitized URL/route only; clicked element text and DOM chains are stripped | PostHog autocapture (`autocapture: true`) |
| `compilation_tracked` | `status`, `duration_ms`, `surface` (`compilation`), plus derived `route` and `$release_id` | `apiClient.trackCompilation` |
| `optimization_tracked` | `provider`, `model`, `surface` (`optimization`), plus derived `route` and `$release_id`; `tokens_used` is dropped by the privacy sanitizer and is not emitted | `apiClient.trackOptimization` |
| `feature_used` | `feature`, `surface` (`product`) | `apiClient.trackFeatureUsage` |
| `checkout_started` / `checkout_failed` | `plan_key`, `billing_period`, `surface`; `checkout_started` also has `has_coupon` (no `failure_code`, `provider`, or `status`) | `apiClient.createSubscription` |
| `subscription_cancel_requested` | none | `apiClient.cancelSubscription` |
| `export_completed` / `export_failed` | `format`, `guided_builder` | `apiClient.exportResume` |
| `cover_letter_generated` | none | `apiClient.generateCoverLetter` |
| `share_link_created` | `anonymous`, `review_comments` | `apiClient.createShareLink` |
| `portfolio_generated` | none | `apiClient.generatePortfolioSite` |
| `$exception` | sanitized `error_type`, bounded exception value, sanitized stack filenames, `route`, `$release_id` | PostHog exception autocapture (`capture_exceptions: true`) |
| `$rageclick` | sanitized `$current_url`, `route`, `$release_id` | PostHog autocapture |
| `$dead_click` | sanitized `$current_url`, `route`, `$release_id` | PostHog dead-click extension (`capture_dead_clicks: true`) |

The generic `apiClient.trackEvent` no longer emits a browser `product_event`.
Its server endpoint accepts only the shared client vocabulary, so an arbitrary
action cannot create a `usage_analytics` row or a PostHog event. The accepted
actions and feature labels live in
`backend/app/services/analytics_vocabulary.py`; feature labels are limited to
the registry keys plus the six labels the shipped client sends.

Autocapture is disabled entirely on document, share, portfolio, guest-editor
and workspace surfaces. On other routes the `before_send` boundary removes
`$el_text`, `$elements_chain` and `$elements`, so a generic click event cannot
carry clicked résumé text.

Paths are templated before capture: `/r/:token`, `/u/:username`,
`/workspace/:resumeId`, `/workspaces/:workspaceId`. Every SDK event also gets a
`route` property derived from the sanitized pathname and, when configured, the
`release` super property and `$release_id`.

### Backend

The analytics mirror emits `backend_<event_type>` for every first-party
`analytics_service.track_event` call (for example `backend_compile`,
`backend_optimize`, `backend_feature_usage`). The mirrored vocabulary is
writer-backed: `backend/test/test_analytics_funnel_contract.py` verifies that
every allowlisted name has a live emitter and fails CI otherwise.

Career generations use the same names as their first-party actions:
`backend_cover_letter_generated`, `backend_interview_prep_generated` and
`backend_career_analysis_generated`. Signup, public share views, checkout start,
tenant upgrade intent and ATS scores are mirrored from their owning services.

Properties on the mirrored events used by the investigation notebooks:

| Event | Properties actually forwarded |
| --- | --- |
| `backend_signup` | `provider`, `surface` (`auth`) (lifecycle-only CDP allowlist; standard service/environment metadata added by the capture boundary) |
| `backend_resume_created` | `resource_type`, `document_type`, `event_type`, `source` |
| `backend_compile` | `status`, `compilation_time`, `template_id`, `plan`, `event_type`, `source` (no `route`); queued jobs emit at admission (`processing`) and later terminal updates only update the first-party row, so `status` may reflect the first-emitted status rather than the terminal outcome |
| `backend_optimize` | `provider`, `model`, `event_type`, `source` (no `plan`, `feature`, or `tokens_used`; token-named keys are dropped by the sanitizer) |
| `backend_feature_usage` | `feature`, `event_type`, `source` |

Explicit lifecycle events:

| Event | Properties |
| --- | --- |
| `backend_job_submitted` | `job_type`, `plan_key`, `cached` |
| `backend_checkout_created` | `plan_key`, `billing_period`, `provider` |
| `backend_checkout_failed` | `plan_key`, `billing_period`, `failure_code`, `provider` |
| `backend_payment_succeeded` | `plan_key`, `amount`, `currency`, `provider` |
| `backend_subscription_status_changed` | `plan_key`, `status`, `provider` |
| `backend_refund_status_changed` | `status`, `amount`, `currency`, `provider`, `surface` |
| `backend_account_deletion_requested` | none (no PII) |
| `backend_account_deletion_completed` | none (no PII) |
| `backend_admin_flag_changed` | `feature_key`, `enabled` |
| `backend_admin_kill_switch_changed` | `feature_key`, `disabled` |
| `backend_admin_entitlement_changed` | `plan_key`, `feature_key`, `enabled` |
| `backend_admin_role_matrix_changed` | `role`, `feature_key`, `enabled` |
| `backend_admin_user_role_changed` | `target_user_id`, `previous_role`, `new_role` |

IDs are opaque UUIDs. Amounts are integer minor units for payments and are not
linked to card data. No endpoint sends a customer email or name to PostHog.

Lifecycle-only CDP events pass through the static `CDP_LIFECYCLE_EVENTS`
allowlist in `backend/app/services/posthog_cdp_service.py`. Each event accepts
only the exact scalar properties listed above (plus `surface` where emitted by
the writer); nested objects, arrays, non-allowlisted keys, PII-shaped values,
control characters and email/token-shaped strings are stripped before the
shared `posthog_service.capture` boundary adds service/environment metadata.
Deletion lifecycle events carry no properties and are emitted once: requested
when a deletion request is created, completed when erasure completes.

## Admin surface

`GET /analytics/admin/overview?days=7|30|90` returns one admin payload:

- authoritative system KPIs (users, subscriptions, revenue, compilations,
  optimizations, trials, conversion);
- conversion funnel;
- per-day timeseries (new/active users, compilations, optimizations, events,
  net revenue);
- top features;
- redacted recent events;
- 24-hour operations counters (queued, processing, completed, failed, webhook
  failures, active users).

The admin **Analytics** tab renders this payload and links to PostHog saved
funnels, trends, paths, retention, and stickiness, plus the four reusable
**investigation notebooks** (signup drop, compile failure, checkout failure, AI
cost spike), replays, dashboards, people, replay privacy settings, and a set of
**pre-filtered replay triage** links (see below). The admin **Replays** tab
hosts the fuller replay library/browser with saved filters and a custom filter
builder. The admin
**Quality** tab hosts route-level JavaScript-error, rage-click, and dead-click
triage.

## Dashboards and saved insights to create in PostHog

Create these once in the project; the admin deep links assume the project. The
five **saved insight** names match the typed catalog and are opened directly by
the admin Analytics tab when their short ids are configured.

1. **Activation funnel** (saved insight): `backend_signup` → `backend_resume_created`
   → `backend_compile` → `backend_export` → `backend_optimize` →
   `backend_payment_succeeded`. These are the same six milestones as the
   first-party activation report in `admin_growth_service.ACTIVATION_STEPS`.
2. **Product event trends** (saved insight): daily `compilation_tracked`,
   `optimization_tracked`, and `checkout_started`, grouped by sanitized `route`.
3. **Compile health**: `compilation_tracked` broken down by `status`; alert on
   failure rate over 10% for 30 minutes.
4. **AI adoption and cost**: `optimization_tracked` and `backend_optimize`
   counts by `provider` and `model`, plus `backend_feature_usage` by `feature`.
   Treat `provider`/`model` as caller-reported routing hints (the browser call
   sites currently send `openai` and often `gpt-4o-mini`). Token counts and
   dollar cost are not sent to PostHog because both sanitizers drop token-named
   properties; reconcile cost with first-party admin usage data instead.
5. **Billing funnel**: `checkout_started` → `backend_payment_succeeded` →
   `backend_subscription_status_changed`.
6. **Weekly retention** (saved insight): weekly retained users after first
   `compilation_tracked`.
7. **Navigation paths** (saved insight): `$pageview` paths starting at
   `/dashboard`.
8. **Feature stickiness** (saved insight): daily `feature_used` grouped by the
   bounded `feature` key.
9. **Replay review**: filter to `/dashboard`, `/templates`, `/tracker`,
   `/billing`, `/pricing`, and `/settings`; exclude `/r/:token`,
   `/u/:username`, `/share/:token`, `/portfolio/:username`, and workspace/editor
   paths (already blocked at capture).
10. **Admin actions**: `backend_admin_*` events grouped by admin ID.
11. **Quality triage**: `$exception` (breakdowns: `error_type`, `route`,
    `$release_id`), `$rageclick`, and `$dead_click` (breakdowns: `route`,
    `$release_id`) as tables over 7 and 30 days. Add a minimum-count filter in
    PostHog if a saved view needs to exclude groups below five events.

## Saved insight catalog (admin Analytics)

`frontend/src/lib/analytics/saved-insights.ts` is the typed catalog behind the
**PostHog saved insights** panel on the admin Analytics tab. It covers five
aggregate views:

| Descriptor | PostHog type | Events / grouping |
| --- | --- | --- |
| Activation funnel | `FUNNELS` | `backend_signup` → `backend_resume_created` → `backend_compile` → `backend_export` → `backend_optimize` → `backend_payment_succeeded` |
| Product event trends | `TRENDS` | daily `compilation_tracked`, `optimization_tracked`, `checkout_started`, grouped by sanitized `route` |
| Navigation paths | `PATHS` | `$pageview` paths starting at `/dashboard` |
| Weekly retention | `RETENTION` | weekly recurring `compilation_tracked` cohorts |
| Feature stickiness | `STICKINESS` | daily `feature_used`, grouped by bounded `feature` |

Every descriptor carries the selected 7/30/90-day range. The panel is rendered
inside `AdminAnalytics`, which is reachable only through the admin tab list;
there is no public page, share link, or export.

There is no public share URL for these views; the only links point at the
authenticated PostHog project.

**Saved ids are optional.** No database migration is needed: the ids are
deployment configuration, and the catalog always has a prefilled-draft
fallback. When a `NEXT_PUBLIC_POSTHOG_INSIGHT_*_ID` is set, the link opens
`{UI_HOST}/project/{PROJECT_ID}/insights/{SHORT_ID}?filters_override=...` with
`{"date_from":"-30d","date_to":null}` so the saved view re-runs over the admin's
selected range. When an id is blank or invalid, the same card opens
`.../insights/new?insight={TYPE}&q=...` with a complete, prefilled
`InsightVizNode` query that already embeds the date range. Save that view once
in PostHog and set the environment variable if you want a stable saved id.

**First-party fallback.** If `NEXT_PUBLIC_POSTHOG_PROJECT_ID` is missing, the
panel labels the exploration links as unavailable and lists the five
descriptors without hrefs. The authoritative first-party KPI cards continue to
load from the Latexy database; no count is zero-filled from a missing PostHog
project.

**Language of the links.** The saved-insight cards remain read-only links to the
authenticated PostHog project. Aggregate server-side reads are available through
the separate **PostHog HogQL templates** panel described below, which requires
the server-only `POSTHOG_PERSONAL_API_KEY`. The first-party KPI cards above remain
the authoritative source for billing, compile, and account counts; the proxy is
an aggregate exploration view, not a parity authority.

## Admin HogQL template proxy (X10, issues #2169 / #2182)

`POST /admin/analytics/hogql` is an admin-only, backend-only proxy for audited
PostHog queries. It accepts a **server-side allowlisted template id plus
validated parameters only**; it does not accept raw HogQL, SQL, project ids, or
arbitrary event names.

| Template id | Category | Validated params | Bounded output |
| --- | --- | --- | --- |
| `activation_funnel` | Milestone counts | `days` (1–90, default 30) | Independent six-milestone distinct-user counts; this is not an ordered funnel and users may appear in multiple steps; counts 1–4 suppressed. |
| `event_trends` | Trends | `days` (1–90), `event` from static allowlist | Up to 90 daily rows; rows below 5 events/users withheld. |
| `weekly_retention` | Retention | `weeks` (8–12, default 8), `event` from static allowlist | Up to 12 cohorts first seen in the selected window; small cohorts/cells suppressed; immature cohorts return `null` with a `not_yet_eligible` status instead of false zeros. |
| `replay_health` | Replay metadata | `days` (1–90) | Up to 90 daily replay/session metadata and console-error aggregates from `session_replay_events` (`start_time`); rows below 5 replays/users withheld. |
| `replay_errors` | Replay errors | `days` (1–90) | Up to 90 daily `$exception` count aggregates; rows below 5 errors/users withheld. |

**Backend-only configuration.** Set `POSTHOG_PERSONAL_API_KEY` (secret,
`repr=False`), optional fixed `POSTHOG_PROJECT_ID` (default `756020`), and
optional `POSTHOG_API_HOST` (must be HTTPS; `http://` is rejected; blank
derives `https://us.posthog.com` or `https://eu.posthog.com` from
`POSTHOG_HOST`). `docker-compose.prod.yml` passes all `POSTHOG_*` and
`ADMIN_HOGQL_*` settings through the explicit backend (and celery-worker)
environment list, matching `.env.production.example`. When the personal key is
missing or the host is invalid the endpoint returns a safe `503` with
`{"code": "not_configured", "status": "not_configured", ...}` and no PostHog
request is made. The key is exclusive to the server; it is never returned,
logged, included in errors/audit rows, or placed in any `NEXT_PUBLIC_*`
browser variable.

**Read-only and data boundary.** Unknown templates, extra request fields,
non-object `params`, overlong template ids, malformed JSON, and invalid
parameters are rejected with `422` and audited after admin auth (no raw field
values are stored); `params` are strictly validated per template (no nested
values, no extra keys, no SQL strings). Generated HogQL is built only from
static `SELECT` fragments and re-checked by a guard that rejects writes/DDL,
statements separated by `;`, comments, wildcard projections, non-allowlisted
tables, PII tables/columns (`persons`, emails, names, résumé/document/content
columns, etc.), and missing or excessive `LIMIT` clauses. A schema contract test
checks every referenced template column against the PostHog `events` and
`session_replay_events` schema (`session_replay_events` uses `start_time`;
`min_first_timestamp` exists only on the raw replay table). Upstream rows are
mapped strictly by returned column name (missing columns fail with
`502 upstream_error` instead of positional fallback), dates must be valid
`YYYY-MM-DD`, and responses contain no distinct ids, per-user rows, emails,
names, document content, raw SQL, raw upstream error bodies, or the personal
key.

**Limits and audit.** Per-actor rate limiting uses Redis when available and a
bounded in-memory fallback otherwise; exceeded calls return `429` with
`Retry-After`. Queries enforce a total timeout (`504` on timeout), a streaming
response-size cap (`502 response_too_large`), and a server row cap requested
from PostHog as `row_limit + 1` with `truncated` set when the extra row is
returned. Day windows align to UTC day boundaries (`toStartOfDay(now())`)
and retention windows align to week boundaries so bucket counts match the
requested range. Suppression hides counts 1–4, applies complementary
suppression when a retained cell's 1–4 remainder against `cohort_users` would
reveal a small group (for example 98 of 100), and reports suppression
metadata. Every authenticated admin attempt — success, malformed-body or
parameter validation denial, rate limit, not-configured, or upstream failure —
writes an append-only `admin_audit_log` row with the actor, action
(`admin.hogql.query`, `admin.hogql.query.denied`, `admin.hogql.query.failed`),
template id, outcome, and SHA-256 parameters hash only (never raw parameters,
SQL, or the key). Authenticated non-admin denials are audited as
`admin.hogql.query.denied` with `reason=non_admin`, rate-limited to a bounded
number of audit rows per actor per minute; unauthenticated `401` denials are
logged with status only. The endpoint is admin-only (`401` unauthenticated,
`403` non-admin), and releases its database transaction before the upstream
PostHog call.

**Admin UI.** `frontend/src/components/admin/AdminHogQLQuery.tsx` is imported
directly by the admin **Analytics** tab and mounted after the PostHog
saved-insight panel (there is no wrapper re-export). It offers only a template
selector, allowlisted event selector, window/cohort controls, and a **Run
template** button — there is no arbitrary SQL editor, and queries run only on
that explicit button (not on mount, dropdown, or date changes). It renders
explicit loading, `not_configured`, retryable error, truncated, and aggregate
result-table states. Only the explicit `not_configured` error code/status maps
to **Not configured**; a temporary HTTP `503` remains a retryable error. The
table distinguishes missing/unavailable `null` cells from suppressed cells
(`Suppressed (<5)` / `Suppressed (complementary)`) and immature retention
cohorts (`Not yet eligible`). When PostHog is not configured the panel shows
**Not configured** and explains that no query was sent; first-party admin KPIs
continue to load independently.

Backend coverage lives in `backend/test/test_admin_hogql.py` (admin authz
`401/403/200`, allowlist and parameter validation, write/DDL/multi-statement/PII
rejection, schema column contract, all five templates through a mock, date
window alignment, `row_limit + 1` truncation, timeout/row/response caps,
per-actor `429`, safe missing-key `503`, HTTPS host validation, key redaction
in responses/logs/audit, audit parameters hash and malformed-body auditing,
non-admin denial audit throttling, DB release during upstream I/O, immature
retention, complementary suppression, missing upstream columns/date validation,
and small-cohort/no-PII output) with PostHog HTTP mocked. Frontend coverage
lives in `frontend/src/__tests__/admin-hogql-query.test.ts`.

## Native admin dashboards (issue #2171)

**Public-token caveat:** PostHog's public sharing links and embedded-dashboard
URLs are bearer capabilities and are forbidden by the analytics guardrail;
PostHog offers no signed/JWT embed token. Latexy therefore does **not** use
PostHog public share tokens, embed URLs or iframes, and the strict CSP is
unchanged (no `frame-src` exception; no `posthog-js` on admin panels). The admin **Analytics** tab mounts `AdminPostHogEmbeds`, which renders
native panels, insight descriptor tables and authenticated fallback links.

**API and configuration.** `GET /admin/posthog/embeds` requires
`require_admin_actor`, releases the database transaction before the upstream
PostHog call, returns `Cache-Control: no-store`, and audits the read outcome
(`admin.posthog.embeds.read`). It is enabled only when all of these are true:
`POSTHOG_EMBED_ENABLED=true`, `POSTHOG_EMBED_DASHBOARDS` is a valid bounded JSON
allowlist, and the server-side PostHog admin key/project/HTTPS host are valid.
Any missing/invalid configuration returns a safe `503 not_configured` and makes
no PostHog request. The allowlist is a JSON array of objects with only `key`
(slug), `dashboard_id` (digits), `label` and optional `description` (bounded
text). URLs, `phc_`/`phx_`/bearer tokens, control characters, duplicate
keys/dashboard ids, extra fields and oversized configs are rejected. The
allowlist value itself is server-only; `GET /admin/posthog/status` reports only
bounded metadata under `embeds` (enabled/configured/dashboard count/allowlist
validity) and `embed_configured`, never the key or raw config.

For each allowed id the backend fetches
`GET /api/projects/{project_id}/dashboards/{dashboard_id}/` through the existing
server-side PostHog helper and projects only `key`, `dashboard_id`, configured
`label`/`description`, sanitized name/timestamps, bounded insight descriptors
(`id`, `short_id`, sanitized name/description, allowlisted chart type,
timestamps) and a fallback URL built from the allowlisted HTTPS host, validated
project id and digits-only dashboard id:
`{api_host}/project/{project_id}/dashboard/{dashboard_id}`. Upstream identity
mismatches, timeouts, non-2xx responses, oversized bodies and missing
configuration fail closed with safe error codes; raw upstream bodies, personal
keys, share/embed tokens, URLs from upstream, filters, queries and PII are never
returned. `backend/test/test_admin_posthog_embeds.py` covers parsing,
authorization, host/SSRF restrictions, upstream errors, redaction, audit and
the no-share-token/no-iframe boundary; frontend coverage lives in
`frontend/src/__tests__/admin-posthog-embeds.test.ts`.

**Native numeric charts.** Insight type/display is derived from fixed enum
keys in the modern `query` payload (`query.source.kind` plus
`trendsFilter`/`stickinessFilter` display such as `ActionsTable`,
`ActionsPie`, `BoldNumber`, line/area/bar charts), falling back to legacy
`type`/`filters` values; no query payload is serialized. For the first bounded
allowlisted insights per dashboard (`MAX_CHART_INSIGHTS_PER_DASHBOARD = 6`) the
backend also fetches safe numeric aggregate data from
`GET /api/projects/{project_id}/insights/{insight_id}/?refresh=force_cache`
using the same server-side admin key and path-safe insight id (numeric id
when present, otherwise short id). Only bounded numeric chart projections are
returned: at most 6 generic series (`Series 1`...), 90 points per series,
12 bar items and values bounded to `1_000_000_000`; point labels are validated
ISO date prefixes from upstream `days` arrays (hourly timestamps normalize to
`YYYY-MM-DD`) or generic `Point N` labels, and bar items use generic `Item N`
labels. Bar totals prefer `aggregated_value` over a zero `count`. Upstream
labels/breakdowns, queries, filters, persons, URLs, tokens and raw response
bodies are dropped before serialization. Unsupported insight types stay
metadata-only, insights beyond the chart cap are `not_fetched`, and a
per-insight upstream failure degrades only that chart to a safe `unavailable`
code. The browser renders inline native SVG/HTML sparklines, bars and metric
values (no iframe, no PostHog public share/embed token or URL, no `posthog-js`,
no CSP change).
Chart payload metadata includes `chart_insights_limit`,
`chart_insights_truncated` and `charts_native`; tests assert PII/label
dropping, bounds, per-chart degradation and the no-iframe/no-token boundary.
Product/security acceptance of native charts versus the recorded embed
decision remains tracked on #2171.

**Consent parity.** PostHog browser capture starts only after an explicit
grant, and the first-party `page_view` writer now checks the same consent state.
A visitor who denies or withdraws analytics therefore produces neither a
PostHog event nor a first-party landing/app pageview. The one intentional
asymmetry is the consent-choice record itself: a denial or withdrawal is stored
in the first-party consent table so the privacy decision is provable, but no
PostHog event is sent for it.

**Privacy guardrails.**

- Breakdowns are limited to `route`, `plan`, `feature`, `event_type`, `status`,
  `format`, `provider`, `model`, `billing_period`, and a few browser/enums.
  Emails, names, user/distinct ids, person histories, document paths, prompts,
  and tokens are rejected by the catalog before a URL is built.
- PostHog groups with fewer than five users or events are suppressed during
  review. The panel states the policy and the helper in the module suppresses
  any small local aggregate before display.
- **No public embed.** The saved-insight panel renders no iframe and generates
  no PostHog share or embed token. PostHog public sharing/embeds require a
  public sharing token plus a CSP `frame-src` review, so this surface
  deliberately links out to the authenticated project instead. Native
  allowlisted dashboard projections (#2171) use the same rule: server-side
  metadata plus bounded native numeric aggregates and links out only, never
  public share tokens, embed URLs, raw labels/queries or iframes, and no CSP
  exception.

Tests live in `frontend/src/__tests__/saved-insights.test.ts` (URL, project,
range, saved-id validation, breakdown allowlist, fallback, and cohort
suppression) and `frontend/src/__tests__/admin-posthog-insights.test.ts`
(admin-only wiring, rendering, embedded-content guardrail, and docs).

## Investigation notebooks (admin Analytics)

`frontend/src/lib/analytics/notebook-links.ts` is the typed catalog and URL
contract behind the **PostHog investigation notebooks** panel on the admin
Analytics tab (`AdminNotebookLinks`, mounted next to `AdminPostHogInsights`).
It provides four reusable starting points for the most common investigations:

| Notebook | Env var short id | Saved insight / query references | Allowed aggregate dimensions |
| --- | --- | --- | --- |
| Signup drop investigation | `NEXT_PUBLIC_POSTHOG_NOTEBOOK_SIGNUP_DROP_ID` | Activation funnel, Navigation paths, signup pageviews → `backend_signup` conversion query | sanitized `route`, `$release_id` |
| Compile failure investigation | `NEXT_PUBLIC_POSTHOG_NOTEBOOK_COMPILE_FAILURE_ID` | Compile health, Product event trends, `compilation_tracked` failures by sanitized `route` and `status` query | `route`, `status`, `$release_id` |
| Checkout failure investigation | `NEXT_PUBLIC_POSTHOG_NOTEBOOK_CHECKOUT_FAILURE_ID` | Billing funnel, `backend_checkout_failed` failures by `plan_key`/`failure_code` query | `plan_key`, `billing_period`, `failure_code`, `provider` |
| AI cost spike investigation | `NEXT_PUBLIC_POSTHOG_NOTEBOOK_AI_COST_SPIKE_ID` | AI adoption and cost, Product event trends, daily `optimization_tracked`/`backend_optimize` counts by provider and model plus `backend_feature_usage` by feature query | `provider`, `model`, `feature`, `$release_id` |

**Field caveats for notebook queries.**

- The compile notebook uses `compilation_tracked` for terminal `status` and
  sanitized `route`, with `backend_compile` as a secondary status/plan signal.
  `backend_compile` carries no `route` or `error_type`, and because queued jobs
  emit it at admission while terminal updates only modify the first-party row,
  its `status` may not be terminal. Browser `$exception` events carry
  `error_type` but are blocked on `/workspace*` and `/try` document surfaces, so
  the compile notebook does not rely on them.
- The checkout failure query is based on `backend_checkout_failed`, which
  carries `failure_code` and `provider`. The browser `checkout_failed` event
  carries only `plan_key`, `billing_period`, and `surface`; neither event has a
  `status` property.
- The AI cost notebook does not query `tokens_used`, `plan`, or any cost field:
  both PostHog sanitizers drop keys containing `token`, `plan` is not attached
  to optimization or feature-usage events, and browser call sites currently
  report `provider: openai` with `model` often fixed to `gpt-4o-mini`. Use
  `backend_feature_usage` (and `feature_used`) for feature adoption and
  first-party admin usage data / the `optimizations.tokens_used` database field
  for token/cost reconciliation.

**How to create and configure a notebook.** In the PostHog project (`756020`)
open **Notebooks → New notebook**, add the saved insight or SQL/trend query
cells listed above (saved queries/insights must already exist in the project),
and keep any narrative text free of individual user data. Copy the notebook
short id from the notebook URL
(`https://us.posthog.com/project/756020/notebooks/<SHORT_ID>`) and set the
matching `NEXT_PUBLIC_POSTHOG_NOTEBOOK_*_ID` variable for the frontend build
(Vercel environment variable, Docker compose `.env.production` build arg, or
GitHub Actions repository variable — see the environment section above).
The admin link is then
`{NEXT_PUBLIC_POSTHOG_UI_HOST}/project/{NEXT_PUBLIC_POSTHOG_PROJECT_ID}/notebooks/{SHORT_ID}`.
Short ids are validated against a bounded allowlist (letters, digits, hyphen,
underscore); URLs, paths, whitespace, tokens, and values longer than 64
characters are rejected rather than linked or echoed.

**Missing configuration is explicit.** If `NEXT_PUBLIC_POSTHOG_PROJECT_ID` is
missing or invalid, the panel labels the notebooks unavailable and generates no
links. If the project is configured but a notebook short id is blank or
invalid, that card shows **Notebook link unavailable** with the env var name,
the panel summary distinguishes missing from invalid ids, and the panel still
links to the configured project notebooks home
(`/project/{PROJECT_ID}/notebooks`) so an admin can create or locate the
notebook. No link is fabricated from a missing or invalid id.

**Ownership and refresh expectations.** Owner: the analytics/admin surface
owner (the maintainer of `AdminAnalytics` and this document). Notebook cells
execute live in PostHog when opened, so counts are never mirrored into Latexy.
Review each notebook
narrative and its saved query/insight references on the cadence listed in the
catalog: monthly for signup, compile, and checkout investigations; weekly for
the AI cost spike investigation. Also review immediately whenever the event
taxonomy in this document changes, a billing provider or failure code changes,
or model/provider routing or token pricing changes. Update the short id env var
if a notebook is recreated.

**Privacy and access rules for notebooks.**

- **Admin-only.** The panel renders only inside the admin Analytics tab, which
  is gated by the admin role. There is no public page or public share action.
- **No public notebook links.** Never use PostHog's public share link, sharing
  token, or iframe embed. Every link opens the authenticated project notebook;
  `POSTHOG_NOTEBOOK_EMBED_POLICY.enabled` is `false` and there is no CSP
  `frame-src` exception.
- **No PII in saved queries.** Notebook queries use aggregate events and the
  allowlisted low-cardinality dimensions above only. Emails, names, person or
  distinct ids, document content, prompts, payment credentials/card data, and
  personal histories are forbidden in query filters, breakdowns, and narrative
  cells.
- **No personal API key exposed.** The frontend reads only the public project
  id, UI host, and notebook short ids. No PostHog personal API key is read,
  embedded, or sent to the browser. Notebook short ids are not secrets, but do
  not place sensitive values inside notebook cells because project members can
  read them in PostHog.

Tests live in `frontend/src/__tests__/posthog-notebook-links.test.ts` (catalog,
short-id validation, URL building, missing/invalid states, panel rendering, and
admin-only wiring).

## Admin PostHog surveys and experiments (L5, issue #2167)

The admin **Surveys & Experiments** tab (`?tab=surveys`,
`AdminPostHogSurveysExperiments`) exposes a server-side allowlisted proxy over
the PostHog Surveys and Experiments HTTP APIs plus a first-party,
consent-gated exposure/completion sample ledger. The browser never chooses a
URL, project id, SQL/HogQL statement, or API key.

### Allowlisted proxy endpoints

Every admin endpoint requires `require_admin_actor` (unauthenticated `401`,
non-admin `403`). Responses never include the personal API key, upstream error
bodies, raw survey responses, person data, URLs or replay secrets.

| Method | Path | PostHog API | Bounded behavior |
| --- | --- | --- | --- |
| `GET` | `/admin/posthog/status` | none | Safe configured-state metadata (`configured`, missing env var names, project links); the personal key is never returned. |
| `GET` | `/admin/posthog/surveys` | `GET /api/projects/{id}/surveys/` | `limit` 1–100, `offset` 0–10000, allowlisted `status`, bounded `search`, plan/feature targeting filters; projected survey/question fields only. |
| `GET` | `/admin/posthog/surveys/{id}` | `GET /api/projects/{id}/surveys/{id}/` | One safely projected survey; bounded id allowlist. |
| `GET` | `/admin/posthog/surveys/{id}/responses` | `GET /api/projects/{id}/surveys/{id}/responses/` | Aggregate-only first page: `limit` must be exactly `50` and `offset` must be `0` (small/arbitrary drilldowns rejected); pages/questions below five respondents are suppressed whole; distinct ids, session ids, response UUIDs, extra/URL fields, free-text answers and small bucket keys are withheld; counts of 1–4 suppressed; audited read (`admin.posthog.survey.responses.read`). |
| `POST` | `/admin/posthog/surveys/{id}/pause` | `POST /api/projects/{id}/surveys/{id}/stop/` | Surveys have no separate pause endpoint; the lifecycle `stop/` endpoint is idempotent and preserves existing end-date history. Requires running state, `reason` + `confirm: true`; audited (`admin.posthog.survey.pause`). |
| `POST` | `/admin/posthog/surveys/{id}/stop` | `POST /api/projects/{id}/surveys/{id}/stop/` | Requires running/complete state, `reason` + `confirm: true`; audited (`admin.posthog.survey.stop`). |
| `GET` | `/admin/posthog/experiments` | `GET /api/projects/{id}/experiments/` | Same pagination/search/status/targeting bounds; projected experiment, variant and metric fields only (no raw filters, payloads or creator data); type is bounded to `web` / `product`. |
| `GET` | `/admin/posthog/experiments/{id}` | `GET /api/projects/{id}/experiments/{id}/` | One safely projected experiment. |
| `POST` | `/admin/posthog/experiments/{id}/pause` | `POST /api/projects/{id}/experiments/{id}/pause/` | Deactivates the linked feature flag through PostHog's pause endpoint (no `PATCH end_date`). Requires running state, `reason` + `confirm: true`; audited (`admin.posthog.experiment.pause`). |
| `POST` | `/admin/posthog/experiments/{id}/stop` | `POST /api/projects/{id}/experiments/{id}/end/` | Requires running/paused state, `reason` + `confirm: true`; audited (`admin.posthog.experiment.stop`). |
| `GET` | `/admin/posthog/samples` | none (first-party) | Aggregate exposure/completion/dismissal sample sizes, completion rate, plan/feature breakdowns and numeric score average for the last 1–90 days; counts of 1–4 suppressed. Works even when PostHog is unconfigured. |

**Configured-state gating.** The server requires a non-empty
`POSTHOG_PERSONAL_API_KEY`, a digits-only `POSTHOG_PROJECT_ID`, and an HTTPS
API host on the standard PostHog host allowlist. When any of these is missing or
invalid, every upstream proxy endpoint fails closed with
`503 {"detail": {"code": "not_configured", "status": "not_configured", ...}}`
and makes no PostHog request. `GET /admin/posthog/status` still returns `200`
with `configured: false` and the missing env var names so the admin UI can show
a clear unavailable state; the first-party sample table continues to load.

**Targeting by plan/feature.** Survey and experiment targeting is read from the
allowlisted `plan` / `plan_family` / `feature_key` properties of the linked or
targeting PostHog flag filters, mapped to the five plan families
(`free`, `basic`, `pro`, `byok`, `team`) and registered feature keys. Raw flag
filters and cohorts are never returned. The admin list accepts `plan` and
`feature` filters and shows the parsed targeting per item; non-matching items
are counted as `filtered_out`. No document, share, portfolio or guest-editor
surface is a valid targeting surface.

**Exposure/completion capture.** `POST /analytics/posthog/events` is
authenticated and consent-gated: it verifies the latest first-party analytics
decision for the supplied opaque browser id and rejects missing/denied/withdrawn
consent with `403`. The request model forbids unknown fields and accepts only
`item_type` (`survey`/`experiment`), bounded `item_id` validated against the
registered survey/experiment item catalog (UUID survey ids, numeric experiment
ids and the shipped in-app survey id), `event`
(`exposure`/`completion`/`dismissal`, dismissal surveys only), optional
registered `feature_key`, allowlisted non-document `surface`, and optional
integer `score` 0–10 for survey completions. Rows live in the existing
`usage_analytics` JSONB column (no migration), store the server-derived plan
family, a pseudonymous one-way subject key and no raw consent id, IP address,
user agent, email, name, document text, free text, prompt or token, and dedupe
per subject/item/event/UTC-day.
`frontend/src/lib/analytics/surveys-experiments.ts` is the matching
consent-gated browser transport (`recordSurveyExperimentEvent`), which sends
through the shared `apiClient` so the Better Auth Bearer token and auth-ready
gate match every other API call; it blocks `/workspace*`, `/workspaces*`,
`/try`, `/r/*`, `/u/*`, `/share/*` and `/portfolio/*`.
`frontend/src/components/analytics/SurveyPrompt.tsx` renders the in-app survey
prompt in the root layout and records exposure, dismissal and completion through
those helpers. Native PostHog surveys are disabled (`disable_surveys: true`) so
they cannot bypass the consent/surface guardrails; `before_send` drops
`$survey_*` events on document pages and strips `$survey_response*` properties
from every event.

**Sample size and guardrails.** The admin panel shows first-party sample size,
exposures, completions, completion rate, plan/feature breakdowns, numeric score
average over distinct respondents, minimum-sample status and the
compile-error-rate / checkout-abandonment guardrail policy. Every count of 1–4
is replaced with suppression, plan/feature rows use complementary suppression so
a hidden 1–4 group cannot be recovered by subtracting visible rows from the
total, and a sample below five is marked **Minimum sample not met**; no
per-user, per-response or free-text row is returned. Survey-response pages and
questions below five respondents are suppressed whole; small score buckets are
dropped rather than returned as null keys; rating-type numeric strings are
parsed into score buckets only for rating/scale/NPS/CSAT questions. Sample
reports expose `truncated`, `rows_truncated` and `window_capped` when the latest
`MAX_EVENT_ROWS` cap is hit. Tenant isolation comes from authenticated,
account-scoped capture and aggregate-only admin output.

**Audit.** Pause/stop mutations and the aggregate survey-response read write
append-only `admin_audit_log` rows with actor, action, target, reason (for
mutations), outcome and non-PII counts; failed upstream mutations are audited
with a safe error code (never the key or upstream body). Audit write failures
are not swallowed: the route returns `503 audit_failed` instead of reporting an
unlogged success. The database transaction is released before each upstream
HTTP call.

Tests live in `backend/test/test_admin_posthog_surveys_experiments.py` and
`frontend/src/__tests__/admin-posthog-surveys-experiments.test.ts`.

## Lifecycle-only CDP exports and privacy propagation (issue #2172)

PostHog CDP destination setup is **operator-only**. Latexy does not expose any
destination credential, webhook URL, filter editor, destination creation form
or unapproved destination control. The browser can read safe status and
disable an already-approved, enabled destination with an explicit reason and
audit record; the backend exports an exact allowlisted lifecycle taxonomy and
propagates two privacy actions through a durable outbox.

### Static lifecycle allowlist

`backend/app/services/posthog_cdp_service.py` defines
`CDP_LIFECYCLE_EVENTS` with exact scalar properties:

| Event | Allowed scalar properties |
| --- | --- |
| `backend_signup` | `provider` (string), `surface` (string) |
| `backend_checkout_created` | `plan_key`, `billing_period`, `surface`, `provider` (strings) |
| `backend_checkout_failed` | `plan_key`, `billing_period`, `surface`, `provider`, `failure_code` (strings) |
| `backend_payment_succeeded` | `plan_key` (string), `amount` (bounded integer minor units), `currency` (string), `provider`, `surface` (strings) |
| `backend_subscription_status_changed` | `plan_key`, `status`, `provider`, `surface` (strings) |
| `backend_refund_status_changed` | `status` (string), `amount` (bounded integer minor units), `currency`, `provider`, `surface` (strings) |
| `backend_account_deletion_requested` | none |
| `backend_account_deletion_completed` | none |

All lifecycle writers (signup funnel, checkout create/fail, payment success,
subscription status change, refund status change, GDPR request/completion) go
through this allowlist and sanitizer. Non-allowlisted keys, nested objects or
arrays, PII-shaped fields/values, email/token-shaped strings, control
characters and unknown event names are dropped. The taxonomy contract test
`backend/test/test_posthog_cdp.py::test_cdp_lifecycle_taxonomy_contracts`
pins the event set and properties and also checks the writers use the CDP
helper.

### Config and secrets

| Variable | Purpose |
| --- | --- |
| `POSTHOG_CDP_ENABLED` | `false` by default. Gates server-side privacy propagation writes and outbox processing. |
| `POSTHOG_CDP_APPROVED_DESTINATION_IDS` | Empty by default. Bounded comma-separated UUIDs of operator-approved PostHog CDP destination hog-function ids. Invalid/too-many ids fail closed (`approved_destinations_valid=false`); only canonical UUIDs present in this parsed allowlist can be disabled by an admin. |
| `POSTHOG_PRIVACY_API_KEY` | Optional dedicated PostHog privacy key (`repr=False`, Modal secret `latexy-posthog` only). No fallback to `POSTHOG_PERSONAL_API_KEY`; when absent privacy writes fail closed with `503 not_configured`. Required scopes remain only `person:read` and `person:write` for the configured project (enough for persons lookup, `update_property` and `bulk_delete`); it is never used for admin destination status or disable. |

`POSTHOG_PERSONAL_API_KEY` is the existing server-only admin key for PostHog
surveys/experiments/CDP admin controls. For CDP it needs `hog_function:read` to
project hog-function destination status and `hog_function:write` to disable an
operator-approved destination. Disabling uses that admin key only; no new
secret environment variable is introduced, browser-supplied credentials are
never accepted, and missing/invalid admin configuration fails closed with
`503 not_configured` before any upstream request.

Placeholders only are present in `.env.production.example`,
`backend/.env.example`, `docker-compose.prod.yml` and this document; never put
a real key in the repo or browser bundle.

### Propagation behavior and outbox

Migration `0127_cdp_export_propagation` (down-revision
`0126_legal_cases_and_exports`) adds `posthog_propagation_jobs`: UUID `id`,
`action` (`deletion`/`opt_out`), one-way `subject_digest` unique per action,
nullable opaque UUID `subject_id`, `status`
(`pending`/`processing`/`completed`/`failed`), `attempts`, `last_error_code`,
`requested_by`, `next_attempt_at`, timestamps and `completed_at`. It stores no
email, name, document content, provider payload, key or destination config.

- **Opt-out:** authenticated `POST /account/privacy/analytics-opt-out` returns
  `202` with `{status: accepted, action: opt_out, queued: true}` and no PII,
  idempotently enqueuing one `opt_out` job per subject. When a signed-in browser
  withdraws analytics consent, the frontend calls
  `apiClient.recordAnalyticsOptOut()` once fire-and-forget; anonymous visitors
  are unchanged. The worker resolves the person by `distinct_id` via
  `GET /api/projects/{id}/persons/`, treats a missing person as success, and
  sets `cdp_opt_out=true` through `POST .../persons/{person}/update_property/`
  with the dedicated privacy key.
- **Deletion:** `gdpr_service.execute_deletion` enqueues a `deletion` job only
  after all database deletion steps complete successfully. The worker calls
  `POST /api/projects/{id}/persons/bulk_delete/` with
  `distinct_ids=[user_id]`, `delete_events=true`, `delete_recordings=true`
  and projects only bounded counts/booleans (`persons_found`, queued/deleted
  counts, event/recording queued flags); raw upstream bodies are discarded.
- **Retries/backoff:** jobs start at `attempts=0`; each claim increments
  attempts, failures record only a fixed safe code
  (`upstream_error`, `upstream_timeout`, `not_configured`, `invalid_subject`,
  etc.), retry with exponential backoff (60s base, capped at 1h) and mark
  `failed` after 5 attempts. Stale `processing` rows older than 15 minutes are
  reset to pending. The worker (`posthog_propagation_worker.py`) runs on the
  existing five-minute Celery beat entry and the Modal
  `scheduled_five_minute_maintenance` fan-out.

**Operator destination-side deletion caveat.** PostHog's person/event/recording
deletion is asynchronous and destination-side copies (e.g. CRM/warehouse/email
destinations, exports or backups) may retain data until their own retention or
deletion workflow removes it. Use the outbox status and PostHog deletion status
for verification; do not claim destination-side erasure without checking the
destination.

### Operator runbook: PostHog destination filter rules

In PostHog Data pipelines create/configure destinations manually, then put each
destination hog-function id in `POSTHOG_CDP_APPROVED_DESTINATION_IDS`:

1. Restrict destination filters to `event IN (...)` using only the eight
   `CDP_LIFECYCLE_EVENTS` names above (never wildcard all product events).
2. Exclude opted-out persons: filter out properties where
   `person.properties.cdp_opt_out = true` (or equivalent person-property filter)
   so a later event from an opted-out person is not delivered.
3. Do not send PII; lifecycle event properties are scalar enums/amounts only.
   Keep destination inputs/secrets in PostHog, never in Latexy config or UI.
4. Verify the destination is enabled and approved in the admin CDP status
   panel; unapproved destinations are flagged and must not be expected to be
   part of the reviewed policy. Admins can disable an approved, enabled
   destination from that panel with a reason and audit record; re-enabling or
   changing destination setup remains operator-only.

### Admin CDP status and destination disable

`GET /admin/posthog/cdp/status` requires `require_admin_actor`, releases the
database transaction before upstream PostHog calls, sets
`Cache-Control: no-store`, and audits the read outcome
(`admin.posthog.cdp.status`). It returns config state, the lifecycle event
allowlist, local queue counts/ages/failure codes without ids or digests, and a
projection of PostHog `hog_functions` with only `id`, `name`, `type`,
`enabled`, `approved`, `updated_at` and bounded delivery metrics from
`/hog_functions/{id}/metrics/?after=-7d&interval=day&breakdown_by=name`
(`succeeded`, `failed`, `filtered` totals when reported, plus safe per-series
names/totals; unknown metrics return `failed: null` with a safe `reason_code`
instead of a misleading zero). Destination
`inputs`, URLs, filters, secrets, raw upstream bodies and keys are never
returned. It includes an operator fallback link to the PostHog pipeline
destinations page built from the allowlisted host and project id.

`POST /admin/posthog/cdp/destinations/{destination_id}/disable` is admin-only
(`require_admin_actor`), uses a strict body `{"reason": "...", "confirm": true}`
(reason 3–1000 characters) and requires the server PostHog admin key, project
id and HTTPS host or fails closed with `503 not_configured` and no upstream
request. `destination_id` must be an exact canonical UUID present in
`POSTHOG_CDP_APPROVED_DESTINATION_IDS`; malformed or unapproved ids are rejected
before any PostHog call and can never address an arbitrary destination. The
route releases the database transaction before upstream I/O, loads
`GET /api/projects/{project_id}/hog_functions/{id}/` with the server admin key
(`POSTHOG_PERSONAL_API_KEY`, requiring `hog_function:read` + `hog_function:write`)
and fails closed unless the upstream id matches, `type == "destination"` and
`enabled` is a boolean. Already-disabled destinations return idempotent success
without a PATCH; enabled destinations send `PATCH /api/projects/{project_id}/hog_functions/{id}/`
with JSON `{"enabled": false}` and verify the response id/type and
`enabled: false`. All upstream errors map to safe fixed codes without raw
bodies, URLs or secrets. The response contains only `id`, `enabled` (`false`),
`changed` and an optional safe ISO `updated_at`; destination inputs, filters,
URLs and secrets are never returned. Each attempt writes an append-only audit
row (`admin.posthog.cdp.destination.disable`, target type
`posthog_cdp_destination`, destination id, reason, safe before/after `enabled`
flags, and outcome/code metadata); an audit write failure returns
`503 audit_failed`.

The admin **Operations** tab mounts `AdminPostHogCdp` with
disabled/not-configured/error states, no credential/URL inputs, and an
accessible inline confirmation (reason input, Confirm disable / Cancel, pending,
error and success status roles with focus management) shown only for enabled,
approved destinations. Unapproved destinations remain visible as read-only
operator-only rows and cannot be disabled from Latexy; destination setup,
credentials, URLs and filters remain operator-only. Coverage:
`backend/test/test_posthog_cdp.py`,
`frontend/src/__tests__/admin-posthog-cdp.test.ts`, GDPR and consent tests.

### Monitoring and alerts

The durable admin alert evaluator runs on the five-minute maintenance schedule
and raises `posthog.cdp_propagation` (owner Analytics, high severity) when any
propagation job is `failed` or pending/processing longer than 15 minutes. The
payload contains only aggregate counts and ages, never subject ids/digests or
destination secrets. Alert on failed/stale propagation before relying on
PostHog destination data; the local queue remains the source of truth.

## Replay review workflow

1. Open **Analytics → Open session replays**.
2. Prefer replays with console errors, rage clicks, or failed `checkout_*`
   events.
3. Watch layout, navigation, and interaction timing; text is intentionally
   masked, so use the linked event stream for state.
4. Never ask a user to disable masking for a recording. If a specific document
   bug needs reproduction, use a synthetic test account and the local test
   fixture, not a production replay.
5. File product issues with the replay URL, event name, and approximate UTC time.

## Pre-filtered replay triage links

The admin **Analytics** tab exposes direct, pre-filtered replay lists so common
triage cases are one click away. Links are built by
`frontend/src/lib/analytics/replay-links.ts` (a pure, browser-free module with
unit tests in `frontend/src/__tests__/replay-links.test.ts`) and resolved
against the configured project by `analyticsReplayTriageLinks` in
`frontend/src/lib/analytics/posthog.ts`.

Every link targets `{UI_HOST}/project/{POSTHOG_PROJECT_ID}/replay/home` with the
filter JSON URL-encoded into the `filters` search param, using PostHog's
universal recording-filters shape (`RecordingUniversalFilters`). The selected
admin date range (7/30/90 days) is preserved as a relative `date_from`
(`-7d` / `-30d` / `-90d`); PostHog fills the remaining defaults on load.

| Link | PostHog filter |
| --- | --- |
| Checkout failures | `filter_group` event `checkout_failed` |
| JS errors | `filter_group` property `{ key: "level", operator: "exact", type: "log_entry", value: ["error"] }` |
| Long sessions | `duration: [{ key: "active_seconds", operator: "gt", type: "recording", value: 120 }]` |
| By route (dashboard, templates, tracker, billing, pricing, settings) | `filter_group` property `{ key: "$current_url", operator: "icontains", type: "event", value: "<templated path>" }` |
| By plan (free, basic, pro, byok, team) | `filter_group` property `{ key: "plan", operator: "exact", type: "person", value: ["<plan>"] }` |

Route paths use the already-templated values from `sanitizeAnalyticsPath`
(`/dashboard`, `/templates`, `/tracker`, `/billing`, `/pricing`, `/settings`),
and plan values are the low-cardinality `plan` person-property enums. A link
therefore never contains a token, an email, a résumé or workspace id, or
document content. Document, share, portfolio, and guest-editor paths are
deliberately absent from the allowlist.

## Replay library/browser

The admin **Replays** tab (`?tab=replays`) is a library over the same link
builders. It adds:

- **Saved filters** for checkout failures, console errors, long sessions,
  route-specific errors, plan-specific errors, and combined route + checkout
  triage.
- A **custom filter builder** that combines sanitized route, plan, console
  error, minimum active duration, and `checkout_failed` under one AND group.
- A **consent coverage and masking policy** panel. It states the opt-in model,
  the capture-before-consent block, withdrawal behavior, excluded surfaces,
  total text/input/attribute masking, the PostHog "Total privacy" project
  setting, and the absence of any disable-masking control.
- **Triage deep links** for the common views plus the configured project's
  replay home and replay privacy settings.

The browser stores no replay data and renders no replay player. Every action is
an external PostHog link for the configured project and selected 7/30/90-day
range; the filter contract lives in
`frontend/src/lib/analytics/replay-browser.ts` and is unit tested in
`frontend/src/__tests__/replay-browser.test.ts`.

### Product feedback replay and person links

The admin **Feedback** tab (`?tab=feedback`) builds per-item links with
`feedbackReplayLink` and `feedbackPersonLink` in
`frontend/src/lib/analytics/replay-links.ts`. Both require the configured
`NEXT_PUBLIC_POSTHOG_PROJECT_ID` and the row's recorded analytics consent. The
replay link additionally requires the consent-verified PostHog session id
(captured at feedback submission, separate from Latexy's first-party consent
session id), and the person link requires a bounded submitter id. Missing configuration, missing
consent, or a missing/invalid id renders an explicit unavailable/no-consent
state and never fabricates a link. Links carry only those validated ids; no
email, token, message text, or document content is embedded.

Guardrails hold for these links exactly as for the rest of the analytics
boundary:

- **Admin-only.** The links render inside admin-only Analytics, Replays and
  Feedback controls; support receives a read-only Feedback inbox with replay
  and person investigation links withheld by the API; there is no new public
  surface.
- **Consent-based and masked.** They only *open* the existing replay list; they
  do not change capture. Replays remain opt-in and fully text/input masked.
- **No document surfaces.** The links do not reference `/workspace*`, `/try`,
  `/r/:token`, `/u/:username`, `/share/:token`, or `/portfolio/:username`;
  résumé, share, portfolio, and guest-editor pages stay blocked.
- **No tokens or PII in URLs.** Filter values are enum strings and templated
  paths only.

## Error, rage-click, and dead-click triage

The browser wrapper enables three additional signals under the same consent and
masking boundary:

- **Exception autocapture** (`capture_exceptions: true`) sends `$exception`
  events for uncaught errors and unhandled rejections.
- **Dead clicks** (`capture_dead_clicks: true`) send `$dead_click` events when
  a click produces no visible response.
- **Rage clicks** remain part of PostHog autocapture and send `$rageclick`.

`before_send` (`sanitizeAnalyticsEvent` in
`frontend/src/lib/analytics/posthog.ts`) is the single boundary for every SDK
event. It now:

1. Drops `$exception`, `$rageclick`, and `$dead_click` events whose
   `$current_url` or `$pathname` is `/workspace*`, `/workspaces*`, `/try`,
   `/r/*`, `/u/*`, `/share/*`, or `/portfolio/*`. Errors and frustration
   signals on document surfaces are therefore not captured at all. Other
   events keep the existing templated-path sanitization, and replay remains
   blocked there by the `ph-no-capture` markers.
2. Templates URL paths and attaches `route`.
3. Attaches `release` and `$release_id` from `NEXT_PUBLIC_APP_RELEASE` when it
   is a bounded identifier. Invalid free-form values are dropped.
4. Redacts exception values and stack frame filenames: URL query strings,
   emails, vendor tokens, and UUIDs are removed, values are bounded, and the
   exception type is reduced to a safe class name (`error_type`).
5. Removes `$input*`, `$selected_content`, and `$exception_steps` before the
   event leaves the browser, and strips `$el_text` / `$elements_chain` /
   `$elements` from rage-click and dead-click events so clicked element text is
   not part of the quality data.

Consent withdrawal calls `stopExceptionAutocapture()`, stops replay, opts out,
and resets identity. Re-granting starts both replay and exception autocapture
again.

### Admin Quality tab

The admin **Quality** tab (`?tab=quality`) renders `AdminQualityTriage`. It
offers 7- and 30-day ranges plus sanitized route and release filters, then:

- lists the three saved-insight descriptors
  (`frontend/src/lib/analytics/quality-triage.ts`);
- builds a PostHog trends link for each descriptor with breakdowns by `route`,
  optional `$release_id`, and `error_type` for JavaScript errors;
- builds a filtered replay list for the same event, route, and release;
- links JavaScript errors to PostHog error tracking;
- renders a route matrix so an operator can open the same aggregate views per
  sanitized product route.

PostHog ranks the opened table by event count; the admin page deliberately does
not mirror counts, so route/release ordering is always the source-of-truth
PostHog aggregate rather than a stale or zero-filled local copy.

The view never embeds replay data, person rows, session histories, or event
payloads. It has no unmask switch, no per-user filter, and no mutation or
enforcement action. Links are filtered to the selected release and route; when
`NEXT_PUBLIC_POSTHOG_PROJECT_ID` is absent, the UI says **Missing telemetry**
instead of displaying zeroes. PostHog breakdown groups with fewer than five
events must be suppressed during review; the admin copy states that policy
explicitly.

The module and UI are unit tested in
`frontend/src/__tests__/quality-triage.test.ts` and
`frontend/src/__tests__/admin-quality-triage.test.ts`.

### Backend error grouping and threshold alerts

PostHog remains the source of truth for browser exception grouping, error
tracking, and masked replay. In addition, the backend keeps an aggregate-only
error feed keyed by `(source, route, release, error_class)`:

- The consent-gated `before_send` hook mirrors a sanitized
  `{route, release, error_class}` signal to `POST /telemetry/errors`; it never
  sends an exception message or stack.
- Unhandled backend 5xx responses record the route template and
  `type(exc).__name__` only.
- `/admin/analytics/errors` returns groups with at least five occurrences,
  suppression counts, the current threshold, delivery configuration, and a
  runbook link. It never returns per-user rows.
- `/admin/analytics/errors/evaluate` previews or dispatches one aggregate
  Slack/email message per group per cooldown window. A real dispatch requires
  `confirm: true` and an audited reason.

Alert payloads carry the sanitized route, release, error class, counters,
environment, and the
[error alert runbook](observability/error-alert-runbook.md) link. Document,
share, portfolio, and guest-editor routes are dropped before storage.

## Retention and deletion

- Session replay: 30 days (PostHog project setting).
- Product analytics events: up to one year (PostHog plan default).
- `usage_analytics`, payments, subscriptions, and webhook records: governed by
  the application database and the privacy policy.

## Operational checks

```bash
# Frontend guard
bash scripts/ci/no-session-recording.sh

# Frontend unit tests
cd frontend && pnpm exec vitest run src/__tests__/analytics-posthog.test.ts src/__tests__/replay-links.test.ts src/__tests__/replay-browser.test.ts src/__tests__/quality-triage.test.ts src/__tests__/admin-quality-triage.test.ts src/__tests__/saved-insights.test.ts src/__tests__/admin-posthog-insights.test.ts src/__tests__/posthog-notebook-links.test.ts

# Backend data-boundary tests
cd backend && SKIP_INFRA_CHECK=1 .venv/Scripts/python.exe -m pytest test/test_posthog_analytics.py -q

# Live config check
curl -s https://latexy.xyz/api/deployment-identity
```

If PostHog ingestion stops, analytics fails closed: the product keeps working,
the database events remain authoritative, and the admin KPI cards still load.
