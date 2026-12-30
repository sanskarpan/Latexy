# Admin control room

Status: Phase 1 implementation (billing/webhook control room, User 360, audit).

## Surfaces

| Tab | Endpoint | Purpose |
| --- | --- | --- |
| Revenue | `GET /admin/billing/summary` | MRR/ARR, plan mix, period revenue net of INR refunds, open refunds, unacknowledged webhook failures |
| Revenue | `GET /admin/billing/webhooks` | Durable Dodo webhook receipts with local-ledger link, acknowledgement, and reconcile state |
| Revenue | `POST /admin/billing/webhooks/{id}/acknowledge` | Record review of a known provider-side/dead-letter event; never changes provider state |
| Revenue | `POST /admin/billing/webhooks/{id}/reconcile` | Re-read the linked checkout from Dodo; fails honestly when no local intent exists |
| Revenue | `POST /admin/billing/refunds` | Create a refund or goodwill request from a local payment UUID or Dodo payment ID (full, or partial with a provider line-item ID), with bounded reason/evidence |
| Revenue | `POST /admin/billing/refunds/{id}/approve\|reject` | Second-admin decision; the requester cannot decide their own request |
| Revenue | `POST /admin/billing/refunds/{id}/execute` | Submit an approved/retryable refund to Dodo exactly once; retries require reconciliation |
| Revenue | `POST /admin/billing/refunds/{id}/reconcile` | Re-read a stuck provider refund without resubmitting it |
| Growth & Cost | `GET /admin/analytics/activation` | Signup → résumé → compile → export → AI optimize → paid funnel, with plan/provider segments plus the provider-segmented signup start → complete → verified funnel, median time-to-verify and OAuth-failure counters |
| Growth & Cost | `GET /analytics/conversion-funnel` | Admin-only landing → trial → registration → subscription funnel; now includes the same server-derived signup/provider report |
| Growth & Cost | `GET /admin/analytics/landing-conversion` | Landing visits and same-device first-touch trial/registration conversion by page key, experiment/variant, and mobile/tablet/desktop class; overall funnel summary kept as the authoritative sample, missing variants labelled, cells below five visits suppressed |
| Growth & Cost | `GET /admin/analytics/retention` | Weekly D1/D7/D30 cohorts with a minimum cohort size |
| Growth & Cost | `GET /admin/analytics/ai-cost` | Estimated token cost, model/plan/user breakdowns, margin estimates, spend-cap and outlier alerts |
| Growth & Cost | `GET /admin/analytics/credential-mix` | BYOK vs platform-key calls, tokens and estimated cost by feature/plan/day/provider/model/persona with key-ownership counts only; source shares reconcile to 100% and small cohorts are suppressed |
| Growth & Cost | `GET /admin/analytics/timeseries` | Event/compile/optimize/revenue series filtered by plan, auth provider, or feature |
| Growth & Cost | `GET /admin/analytics/feature-depth` | Per-feature users/events, median and p95 events per user, repeat rate, frequency buckets (1, 2-4, 5-9, 10+), habitual users (>=5 events/week), and distinct-feature breadth; plan and signup-cohort filters, groups below five users suppressed |
| Growth & Cost | `GET /admin/analytics/compile-latency` | p50/p95/p99 compile latency by plan family, compiler, and template with sample counts, explicit sparse buckets, missing-attribution counts and ranked slowest buckets |
| Customers | `GET /admin/users/{id}/360` | Masked account, activation, usage, billing, security, and integration summary |
| Customers | `POST /admin/users/{id}/pii/reveal` | Admin-only email/name reveal with a mandatory reason and audit record |
| Customers | `POST /admin/users/{id}/plan` · `POST /trial/reset` · `POST /quota/reset` · `POST /sessions/revoke` · `POST /passkeys/revoke` · `POST /api-keys/revoke` | Admin-only audited support actions |
| Customers | `POST /admin/users/{id}/features/grant\|revoke` | Row-locked, idempotent per-user feature override stored in `users.user_metadata`; confirmation and reason required |
| Customers | `POST /admin/users/{id}/trial/extend` · `POST /trial/eligibility` | Support trial extension or explicit eligibility, confirmation and reason required |
| Receipts | `GET /admin/receipts/search` | Exact receipt search by payment/subscription/user id or normalized email digest; ledger identifiers and money metadata only |
| Receipts | `GET /admin/users/{id}/payments/{payment_id}/receipt` | Normalized receipt preview with bounded provider line items and invoice-PDF availability |
| Receipts | `POST /admin/users/{id}/support/resend-receipt` | Audited receipt resend with reason, confirmation, provider idempotency key, cooldown and duplicate-send prevention |
| Audit | `GET /admin/audit` | Append-only operator audit trail with cursor pagination |
| Overview | `GET /analytics/admin/overview` | Seven executive KPIs with equal-length prior-period comparison, absolute/percent deltas and daily sparklines; cached for 60 seconds in-process and in Redis |
| Overview | `GET /admin/operations/attention` | Failed webhooks/payments, past-due subscriptions, stuck jobs, and partial domain coverage with one-click filtered links |
| Overview | `GET /admin/operations/health` | Cached aggregate of dependency, storage, capacity, queue, billing, compile and worker/container health with per-section status, worker CPU/memory/last-seen, stale-worker counts, queue ownership and provider-console links |
| Overview | `GET /admin/operations/providers` | Cached read-only public status feeds for Dodo, Modal, Neon, Upstash and Resend with sanitized incident and scheduled-maintenance metadata; optional per-provider overrides use `PROVIDER_STATUS_FEED_<KEY>` (legacy alias `PROVIDER_STATUS_URL_<KEY>`) and must be HTTPS on the allowlisted host |
| Overview | `GET /admin/operations/queues` | Per-queue sampled depth, oldest pending message age, and enqueue/completion rates with a bounded throughput series |
| Overview | `GET /admin/operations/stuck-jobs` | Bounded per-job queued/processing/stale diagnosis with age, heartbeat/lease, worker, queue, stage and reason |
| Overview | `POST /admin/operations/stuck-jobs/{job_id}/retry` | Fence the stuck original and dispatch one linked replacement (recoverable compilation families only); reason, confirmation and audit required |
| Overview | `POST /admin/operations/stuck-jobs/{job_id}/cancel` | Durable cancellation through the finalization arbiter; reason, confirmation and audit required |
| Overview | `POST /admin/operations/stuck-jobs/{job_id}/fence` | Durable stale-worker fence and non-revivable tombstone; reason, confirmation and audit required |
| Overview | `GET /admin/alerts` | Durable, deduplicated alerts with severity, owner, state, occurrence count and runbook |
| Overview | `PATCH /admin/alerts/{id}` | Acknowledge or snooze an alert with a mandatory reason; every action is audited |
| Feature Flags | `GET /admin/feature-flags`, `PATCH /admin/feature-flags/{key}` | Admin-only runtime toggles with mandatory reason and immutable audit history. Operational flags keep their six-key public/experiment contract; application-outcome gates (`tracker_candidate_outcomes`, `tracker_candidate_signal`, `tracker_employer_outcomes`) are seeded disabled, DB-read without cache, fail closed, and excluded from `/config/feature-flags` |
| Employer integrations | `POST /admin/employer-integrations`, `GET /admin/employer-integrations`, `POST /admin/employer-integrations/{id}/revoke` | Admin-only `lx_emp_` integration management. Raw bearer key returned once; only prefix + SHA-256 hash stored. Create/revoke require reason and write `employer_integration.create` / `.revoke` audit rows without secret material |

## Credential health metadata

`GET /admin/credentials/health` is read-only admin metadata backed by allowlisted
presence booleans, operator rotation metadata and aggregate telemetry. Secret
values, prefixes, ciphertext, fingerprints, tokens, raw provider errors and user
identifiers are never selected, logged or returned.

Three optional environment settings (wired through `docker-compose.prod.yml`
for backend, celery-worker and celery-beat, the k8s `latexy-config` ConfigMap,
and both `.env.production.example` / `backend/.env.example`) drive rotation and
expiry state:

- `CREDENTIAL_ROTATED_AT` — JSON map of allowlisted provider id to ISO-8601
  timestamp/date when the current credential was set/replaced. Evidence older
  than this timestamp is ignored for verification.
- `CREDENTIAL_EXPIRES_AT` — JSON map of allowlisted provider id to ISO-8601
  expiry timestamp/date.
- `CREDENTIAL_ROTATION_MAX_AGE_DAYS` — maximum key age in days before rotation
  is due (default 90).

Malformed or unknown metadata entries are ignored, never echoed, surfaced via
`invalid_rotation_metadata` / `invalid_expiry_metadata` and an explicit
`credentials.metadata_invalid` alert. Expired and rotation-due alerts are built
from rotation metadata independently of a provider's single display status, so
expired/incomplete and rotation-due/validation-failed states both stay visible.

Validation evidence is intentionally conservative:

- LLM call-attempt telemetry (`llm_call_attempts`) is informational usage
  evidence over a 30-day window only; BYOK and platform-key calls cannot be
  separated, and cancellations, timeouts, rate limits or invalid output never
  mark a platform credential failed or open `credentials.invalid`.
- Dodo billing webhook events have no recorded mode or signature-failure proof,
  so they never verify the active-mode credential and handler failures are
  surfaced only through `billing.webhook_failures`, never `credentials.invalid`.
- Resend delivery events are per-message outcomes; `email.failed` and other
  delivery failures are not credential failures. Signed events after rotation
  can verify the configured webhook secret in active live mode, while the API
  key itself stays `configured_unverified` absent real validation metadata.
- OAuth and infrastructure rows stay `configured_unverified` from presence
  alone. BYOK `rotation_due_keys` measures key set/replacement age
  (`user_api_keys.created_at`, refreshed on key replacement); `stale_keys`
  separately counts keys whose last validation is older than the window.

## Security invariants

- `admin_audit_log` is append-only enforced by a PostgreSQL trigger. Application
  code has no update or delete path, and there is no mutation API for audit rows.
- `GET /admin/audit` uses a stable `(created_at, id)` descending keyset cursor.
  `limit` is bounded to 200; responses return `next_cursor`, `has_more`, the
  applied `filters`, and a filtered `total`. Actor, action, target type/id, and
  time-range filters apply to cursor pages exactly as they do to the first page.
- Audit payloads are bounded and redacted. Secrets, credentials, document
  content, prompts, job descriptions, and direct identifiers are dropped rather
  than stored, and before/after contain only fields whose values changed.
- Compile-latency analytics reads only persisted aggregate dimensions
  (`plan_family`, `compiler`, `template_id`) and duration on completed
  compilations. It never reads résumé source, document content, or compile
  error text.
- Support can open the Customers and read-only Feedback surfaces. Support sees
  masked email/name, no admin actions, cannot reveal PII or perform feedback
  mutations/export, and admin-only replay/person investigation links are
  withheld from support responses.
- Refunds use separation of duties: one admin requests, a different admin
  approves/rejects, and execution is never automatic.
- Billing webhook acknowledgement is independent of provider status. A failed
  event stays failed until the local outcome is genuinely reconciled.
- User 360 never selects resume/LaTeX/prompt/job-description content. It returns
  titles, counts, timestamps, statuses, and redacted event names only. Masked
  responses are cached for 60 seconds and invalidated by support mutations;
  revealed PII is overlaid live and is never cached.
- No provider credential, card detail, or bank detail is returned to the browser.
- Receipt search accepts an email only as the same one-way SHA-256 digest used
  by email health. Responses contain payment/subscription/account UUIDs, money
  and status metadata; they never include an address, name, card field or raw
  provider payload. Receipt preview returns only normalized line-item
  description/quantity/amount/currency fields plus invoice availability.
- Receipt PDFs are fetched from the provider's documented invoice endpoint with
  a fixed origin, a bounded size and a real `%PDF-` content check. The bytes are
  attached to the customer email only and never returned in JSON, logs or audit
  metadata.
- Receipt resends require a reason, explicit confirmation and a validated
  idempotency key. The append-only audit log is the durable idempotency store:
  a completed key replays the earlier result, a recent in-flight key conflicts,
  a key cannot be reused for another payment, and the provider receives a stable
  idempotency header. Cooldown is per actor+account+payment; a failed handoff
  releases the window so the same key can be retried safely.
- Growth segments and retention cohorts suppress rates below five users to
  avoid re-identifying a small group. Feature-depth groups below five users are
  omitted and a filtered cohort below five users returns no counts; only
  aggregate counts are returned, never event metadata, document text, or
  per-user event rows. Landing-conversion cells below five visits are omitted,
  missing variant/page data is labelled instead of imputed, and the report
  credits a registration at most once using the earliest same-device landing
  view; it never builds a cross-device user funnel. No path, query string,
  share token, account id, or device fingerprint is returned.
- The BYOK vs platform-key mix labels each semantic run with a non-secret
  credential source. Older runs use the existing keyed-fingerprint comparison;
  legacy optimization rows are reported as unknown. Responses contain only
  aggregate calls, tokens, estimated cost and key-ownership counts. API keys,
  ciphertext, key names, key ids, fingerprints, prompts and document content
  are never selected or returned.
- KPI comparisons use an equal-length previous window. A zero (or negative)
  baseline returns no percent delta instead of infinity, and the UI uses a
  neutral tone in that case. Snapshot KPIs compare against the count at the
  start of the period.
- Operations responses contain counts, ages, statuses and safe metric values
  only. Probe failures return fixed details; raw provider errors, connection
  strings, credentials, document content and customer identifiers are never
  returned.
- Provider status feeds are read-only public HTTPS endpoints on a fixed host
  allowlist. Overrides use `PROVIDER_STATUS_FEED_<KEY>` (or the legacy alias
  `PROVIDER_STATUS_URL_<KEY>`) and are validated before use. Requests never
  carry credentials, cookies or operator headers; responses expose only
  sanitized status, incident and scheduled-maintenance metadata. A malformed or
  crashing feed degrades to `unknown` for that provider only, Dodo's RSS feed is
  never treated as proof of operational status, and last-success timestamps are
  persisted in Redis with a longer TTL than the 60-second snapshot cache.
- Worker/container heartbeats are short-lived Redis keys written by Celery
  workers and Modal invocations. Only an opaque worker label, worker kind, CPU
  and memory percentages, last-seen time and logical queue names are stored.
  Hostnames, PIDs, container IDs, environment variables, credentials and raw
  provider errors are never written or returned. Keys expire after 15 minutes,
  stale after two minutes, and the admin endpoint reports the last check time.
- Queue snapshots are aggregate operational metadata only: depth, oldest-message
  age, and cumulative enqueue/completion totals. They never store job payloads,
  task arguments, document content or broker credentials. Samples are pruned
  after 24 hours, and the admin queue endpoint requires an admin actor.
- The compile worker requests an explicit, operator-overridable resource floor
  (`MODAL_LATEX_CPU`, default 1.0; `MODAL_LATEX_MEMORY`, default 2048 MiB) rather
  than inheriting Modal's smaller implicit default. `/jobs/health` exposes the
  applied pool values under `compile_capacity.pool`, alongside the pending Modal
  spawn backlog. `GET /jobs/{job_id}/state` exposes separate queue, Modal spawn,
  boot and worker-claim timestamps/durations in `timing`; the values come only
  from the existing bounded lifecycle and spawn metadata.
- Attention rows are read-only. Nothing in the queue auto-retries, refunds,
  cancels or acknowledges a provider event. Custom-domain and certificate
  expiry inside 30 days is actionable; null metadata is reported as `unknown`
  or `partial`, never as healthy or far-future. Every row links to its filtered
  Revenue, Job queue or Customers view.
- Stuck-job diagnosis never reads document content, prompts, job descriptions,
  provider errors or customer PII. It exposes bounded job IDs, owner UUIDs,
  job type, queue, status/stage, age, heartbeat/lease and a fixed reason code.
  Retry/cancel/fence require an explicit confirmation and a reason, use the
  existing finalization/fence primitives, and write exactly one append-only
  audit row per effective state change. Repeats are idempotent no-ops; terminal
  jobs are never retried. A retry creates one linked replacement job and links
  it in the audit row. Non-compilation families are not retried because their
  prompts and job descriptions are intentionally not persisted.
- Per-user feature overrides live in `users.user_metadata.entitlement_overrides`
  and are consumed by `entitlement_service`. A grant supplements the plan/SKU
  matrix for one capability; a revoke denies it. Neither bypasses a global kill
  switch or account-role refusal. Writes take a row lock, are idempotent, and
  invalidate the User 360 and compatibility entitlement caches.
- Alerts deduplicate on a stable key while active, update an occurrence count
  and auto-resolve when the condition clears. A resolved incident may create a
  new row if it returns later. Acknowledgement and snooze require a reason and
  write an append-only audit record.
- Alert payloads contain counts, ages, thresholds and safe metric values only.
  Per-user spend outliers stay in the Growth tab and are never copied into the
  alert strip.
- AI cost is deliberately labeled estimated: legacy optimization rows store
  only total tokens, so the dashboard applies a blended input/output rate from
  the configured `RESUME_ENGINE_MODEL_PRICING` table and the
  `ADMIN_AI_COST_USD_INR_RATE` conversion. Resume-engine stage rows prefer the
  provider-recorded `cost_usd`. Costs are reported in USD cents and revenue /
  margin in INR paise. Unknown models use a visible fallback estimate and are
  listed explicitly, never a claim of zero cost. Each response carries the
  versioned pricing table (no provider keys) and a sampled-invoice
  reconciliation contract.
- Soft caps warn and hard caps pause *new* AI job admissions for the affected
  user; already-admitted work is never interrupted, accounts are never
  auto-suspended, and each decision is logged with actor and reason. Rolling
  anomalies use a median+MAD baseline with a minimum sample window before
  alerting. Alert payloads contain aggregate counts only; per-user details stay
  in the Growth tab.

## Migrations

`0077_admin_control_room` creates:

- `admin_audit_log` + append-only trigger/indexes
- `admin_refund_requests` + one-open-request partial unique index
- `billing_webhook_events` review/acknowledgement/reconcile columns and index

`0104_refund_requests` classifies refund versus goodwill requests and retains
bounded reviewer evidence. The downgrade refuses to discard evidence while
financial-review rows still carry it.

`0078_admin_alerts` creates:

- `admin_alerts` with one active row per `dedupe_key` (partial unique index)
- severity/state/history indexes and a fixed severity/state check constraint

`0079_tenant_domain_expiry` adds nullable `tenants.domain_expires_at` and
`tenants.domain_certificate_expires_at` timestamps. Null means unknown, so the
attention view reports partial coverage rather than assuming a far-future date.

The evaluator runs from the existing five-minute Modal maintenance fan-out; it
upserts signals, reopens expired snoozes and auto-resolves cleared conditions.
It never pages or mutates a payment, job or provider object.

## Subscription history and churn

`0083_subscription_history` creates the append-only `subscription_history`
ledger. Every checkout/lifecycle change writes a row inside the same
transaction that mutates `subscriptions`; the natural key
`(subscription_id, effective_at, plan_id, status)` plus
`ON CONFLICT DO NOTHING` makes provider retries and admin replays idempotent.
The row stores only a user UUID, plan/status identifiers, period timestamps,
an allowlisted event type/reason/source and the effective time. It has no
email, name, document, provider payload, token or free-form text.

Existing subscriptions cannot be replayed from logs. The migration writes one
baseline snapshot per existing row from its current plan/status/period with
`previous_* = NULL`, `event_type/reason/source = backfill`. Backfill rows seed
the state-at-period-start/end calculation but are deliberately excluded from
movement, cancellation and churn counters. Re-running the backfill is safe.

The admin endpoint is `GET /admin/subscriptions/analytics` (admin role only).
It returns plan mix, upgrades/downgrades, cancellation reasons and churn by
signup month, with `signup_month`/date-range and plan filters. Responses contain
aggregates only; cohorts below five subscribers are omitted. Currency is
explicit and amounts use minor units (`paise` for INR).

## Dunning and past-due recovery

`0091_dunning_history` creates the append-only `subscription_status_history`
ledger. Provider status observations are written in the same transaction as the
current subscription row. The natural key
`(subscription_id, provider_event_at, status)` makes duplicate deliveries
idempotent; an out-of-order event is retained with `applied = false` so it can
inform chronology without regressing the live state. Updates are rejected by a
database trigger. The table stores only a user/subscription UUID, plan/status
identifiers, allowlisted event/reason/source, provider timestamps and an event
ID. It has no email, name, document, provider payload, token or free-form note.

The admin endpoint is `GET /admin/billing/dunning-recovery` (admin role only;
`/admin/subscriptions/dunning` is a stable alias). It returns current
past-due/on-hold/paused counts, recovery and cancellation rates, median time to
active/cancel, plan and signup-cohort breakdowns, cohort/date/plan filters and
reconciliation checks. Plan/cohort slices below five users are suppressed. The
report is read-only: it never downgrades, refunds or grants access. A durable
`billing.dunning_recovery` advisory appears when at least five past-due/on-hold
subscriptions are open; acknowledging it uses the existing audited alert route.

## Database role hardening

Migration `0077_admin_control_room` installs the append-only trigger, but table
privileges are environment-specific. Run the role-neutral script after
migrations as the table owner (never as the application role):

```bash
psql "$DATABASE_URL" -v app_role=latexy_app \
  -f backend/scripts/harden_admin_audit_role.sql
```

The script is idempotent, refuses an application role that owns the table, and
fails if the append-only trigger is missing or disabled. It revokes all
privileges on `admin_audit_log`, then grants only `SELECT` and `INSERT`, so the
application role cannot `UPDATE` or `DELETE` audit rows even if a future code
path tries to. `backend/test/test_admin_audit_hardening.py` executes the same
script against a throwaway role and asserts the resulting grants.

Retention is an explicit, reviewed operator action by a role that does not
serve normal traffic; there is no application delete path or scheduled purge.

## Tests

- `backend/test/test_admin_control_room_api.py` covers audit immutability,
  billing summary, webhook acknowledgement/reconcile, dual-control refunds,
  masked User 360, PII reveal audit, quota/session/key actions, and plan changes.
- `backend/test/test_admin_refund_requests.py` covers amount bounds, partial
  and already-refunded balances, provider-ID lookup, self-approval, rejection,
  double execution, provider failure redaction, requester/approver/executor
  audit, legacy payload hashes and admin-only RBAC.
- `backend/test/test_admin_audit_hardening.py` covers cursor stability under
  identical timestamps, filter echo, page-size bounds, changed-only redaction,
  the absence of audit mutation routes, and the database-role grant script.
- `backend/test/test_admin_support_actions_api.py` covers support-action RBAC,
  cooldown, receipt search by payment/subscription/user/email digest, missing
  provider invoices, invoice-PDF attachment, idempotent replay, key-reuse
  conflicts, failure-state audit rows and response redaction.
- `backend/test/test_dodo_provider.py` covers the fixed-origin invoice-PDF
  endpoint, redirect refusal, size/content validation and identifier rejection.
- `frontend/src/__tests__/admin-receipt-lookup.test.ts` pins the Receipts tab,
  exact search fields, timeline links, reason/confirmation/idempotency wiring
  and the absence of card or provider payload rendering.
- `backend/test/test_analytics_admin_fixes.py` pins the INR-only refund
  timeseries and substring-based telemetry redaction.
- `backend/test/test_admin_operations_api.py` covers admin-only access, the
  attention aggregate, partial-source visibility, health-cache behavior and
  fixed failure details.
- `backend/test/test_admin_worker_health_api.py` covers healthy/degraded/
  unhealthy worker mapping, stale workers, missing metrics, queue ownership,
  provider outage, sanitized heartbeat payloads and admin-only access.
- `backend/test/test_admin_kpi_trends.py` covers current/previous/absolute/
  percent deltas (including the clamped conversion rate over the prior UTC
  window), sparkline completeness and bounds, zero-baseline handling, finite
  JSON output and the 60-second overview cache (in-process, Redis hit/miss and
  Redis outage fallback).
- `backend/test/test_admin_alerts_api.py` covers evaluator deduplication,
  occurrence counts, auto-resolution, admin-only acknowledgement/snooze and
  audit coverage.
- `backend/test/test_signup_funnel.py` covers server-derived provider
  assignment/unknown fallback, start → complete → verified conversion, median
  time-to-verify, OAuth failure counts, cohort suppression below 5, PII/token
  exclusion and admin-only access.
- `backend/test/test_subscription_history.py` covers exactly-once lifecycle
  and payment recording, idempotent backfill, live schema allowlists, plan
  movement/churn reconciliation, cohort filters, five-subscriber suppression
  and admin-only aggregate responses.
- `frontend/src/__tests__/subscription-analytics.test.ts` covers minor-unit
  conversion, movement/churn labels, cohort labels and suppression copy.
- `frontend/src/__tests__/signup-funnel.test.ts` covers the server-derived OAuth
  callback failure counter and its wiring into the Better Auth route.
- `frontend/src/__tests__/admin-control-room.test.ts` pins the tab wiring,
  support-only navigation, refund controls, operations-panel loading and
  PostHog privacy hardening.

## Rollout

1. Apply Alembic `0077_admin_control_room`.
2. Deploy backend with the migration in the held release path.
3. Deploy the frontend after the backend health check.
4. Verify `/health`, `/readyz`, `/admin/billing/summary`, and the Revenue tab.
5. Apply Alembic `0082_signup_funnel_providers` before the backend rollout;
   it backfills `users.auth_provider` from Better Auth account rows and creates
   the aggregate `signup_funnel_events` table used by the Growth tab.
6. Apply Alembic `0083_subscription_history` before the backend rollout; it
   creates and backfills the append-only subscription ledger used by the
   Subscriptions tab. Existing rows receive one baseline snapshot only.
7. The five known quarantined Dodo test dead letters may be acknowledged with a
   reason after review; acknowledgement does not grant access or move money.
