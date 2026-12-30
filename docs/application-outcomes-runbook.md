# Application-outcome signals runbook (#1331 / #1381–#1384)

Status: research-MVP implementation shipped behind three **admin-only,
default-off** runtime feature flags. Do not enable in production until operator
and privacy/counsel sign-off below are complete.

## Feature flags (admin-only)

Toggle in **Admin → Feature Flags** (or `PATCH /admin/feature-flags/{key}` with a
mandatory reason; every toggle is audited as `feature_flag.update`).

| Flag | Default | Enables |
| --- | --- | --- |
| `tracker_candidate_outcomes` | off | Candidate self-reported outcomes (`POST/DELETE /tracker/applications/{id}/outcomes`) and outcome reads |
| `tracker_candidate_signal` | off | Candidate priority/share signal (`PUT .../candidate-signal`) and public `/application-signal/{token}` |
| `tracker_employer_outcomes` | off | Employer/ATS ingestion (`POST /employer/v1/outcomes`) and employer event UI |

Operational properties:

- These three keys are in `RUNTIME_FLAGS` (`OPERATIONAL_FLAGS | APPLICATION_OUTCOME_FLAGS`),
  never in `PUBLIC_FLAG_KEYS`, never in the capability/role registry, and never in
  `/config/feature-flags`. `OPERATIONAL_FLAGS` stays the exact six experiment/
  exposure keys.
- `feature_flag_service.get_flag` reads outcome flags from the database with **no
  cache**; a missing row or DB error returns `false` (fail closed).
  `sync_get_flag` returns `false` for outcome flags.
- Missing/disabled public signals always return the same no-store `404` body.

## Candidate and employer APIs

- `GET /tracker/outcomes/capabilities` — authenticated owner; returns availability
  booleans and never breaks tracker loading if it fails.
- `GET /tracker/applications/{id}/outcomes` — owner-only events, summary and
  candidate signal metadata (owner-only `share_url`; never raw token).
- `POST /tracker/applications/{id}/outcomes` — candidate event allowlist:
  `interview`, `offer`, `rejected`, `withdrawn`, `no_response`. Reason codes are
  only accepted for `rejected`; notes are candidate-only, trimmed and ≤500 chars.
  `update_tracker_status` defaults true and maps `offer`/`rejected`/`withdrawn`;
  `interview`/`no_response` never change tracker status.
- `DELETE /tracker/applications/{id}/outcomes/{event_id}` — candidate events only.
- `PUT /tracker/applications/{id}/candidate-signal` — `priority` and
  `visible_to_employer`; visible requires priority; sharing mints a token, hiding
  clears the token and timestamp permanently (re-sharing creates a new token).
- `GET /application-signal/{token}` — public, `Cache-Control: no-store`,
  noindex/no-referrer; when flag on + visible returns only
  `{priority, label, disclosure}`. Otherwise uniform 404. No analytics/capture,
  no resume-view writes, no company/role/events/notes/email/token leakage.
- `POST /employer/v1/outcomes` — Bearer `lx_emp_...` integration key (SHA-256
  lookup, active only) + `tracker_employer_outcomes` flag + per-integration
  Redis rate limit (60/min). Body: `job_id`, exactly one of
  `external_application_id` or `applicant_email`, and 1–50 events
  `{event_id, type, occurred_at, reason_code?}`. Employer types: `viewed`,
  `downloaded`, `responded` (alias `response` normalized), `rejected`,
  `interview`, `offer`. No notes; reason only on rejected; occurrence >5 min in
  future rejected. Email is hashed immediately with HMAC-SHA256 (normalized
  strip+casefold) and never stored/logged. `ON CONFLICT DO NOTHING` dedupes
  `(integration, event_id)`. Exactly one submitted, tracker-linked submission
  must match the integration provider/job id + identifier; zero/ambiguous/
  provider-mismatch rows are dropped silently. Always returns uniform
  `202 {"status":"accepted","received":N}` for valid authenticated requests and
  never mutates tracker status.
- Admin integration management: `POST /admin/employer-integrations` requires
  `name`, `provider` and a normalized `company_token` (the employer's Greenhouse
  board token or Lever company slug), returns the raw `lx_emp_` bearer key
  **once** and stores only the company token, prefix and SHA-256 hash;
  `GET /admin/employer-integrations` returns metadata only (no hash/key);
  `POST /admin/employer-integrations/{id}/revoke` deactivates with reason.
  Create/revoke audit as `employer_integration.create` /
  `employer_integration.revoke` without secret material.

## Data and correlation notes

- Migration `0125_application_outcome_signals` (down_revision
  `0124_campaign_cost_reporting`) adds
  `employer_integrations`, append-only `application_outcome_events`,
  `application_candidate_signals`, and nullable
  `application_submissions.external_application_id` /
  `applicant_email_hash` with indexes. Seeds the three flags disabled. No
  backfill.
- One-click apply captures a bounded opaque provider application id and HMAC
  email hash on success only; neither is exposed in `SubmissionResponse`, and
  provider failures preserve existing behavior/fields null.
- Summaries compute employer viewed/downloaded/first response, response days and
  latest employer event **only** from `source='employer'` rows. Candidate
  `no_response` is separate boolean `candidate_no_response_reported`. There is
  no `ghosted` field. Tracker `stats.response_rate` is unchanged.
- GDPR export includes outcome metadata and candidate signal fields **without**
  `share_token`; deletion removes outcome events and signals before
  `job_applications`. Public policy lists `application_outcome_signals`.

## Operator blockers before enabling flags

1. **Privacy/counsel approval**: review and approve the privacy-policy copy,
   lawful basis, retention and DPIA for self-reported candidate signals,
   employer-side outcome ingestion, public priority link, and HMAC email
   matching. Do not enable flags before written sign-off.
2. **`APPLICATION_OUTCOME_MATCH_KEY`**: configure a dedicated high-entropy
   secret in the backend/worker secret store (falls back to domain-separated
   `BETTER_AUTH_SECRET`, then `JWT_SECRET_KEY`). Rotating it invalidates email
   correlation for existing `applicant_email_hash` rows; re-apply apply capture
   or provide external ids after rotation.
3. **Employer correlation coverage**: HMAC email correlation only matches
   submissions Latexy itself captured (and only when the email matches exactly
   after strip+casefold). External ids are captured only when the provider apply
   response returns an allowlisted id. Older submissions/rows have no backfill
   and will drop unmatched employer events by design.
4. **ATS provider keys/webhooks not included**: this MVP exposes a push API for
   employer/ATS integrations, not automatic Greenhouse/Lever polling or
   webhooks. Each integration is bound to one `company_token`; correlation also
   requires the submitted application URL to match that Greenhouse board token
   (`boards.greenhouse.io/<token>/...` or `job-boards.greenhouse.io/<token>/...`)
   or Lever company slug (`jobs.lever.co/<token>/...`). Separate provider
   credentials/contracts, webhook signature verification, delivery retries and an
   operator UI for integration keys are required before live employer feeds.
   Never paste provider secrets into chat or audit logs.
5. **Redis availability**: employer ingest rate limiting fails closed (503) if
   Redis is unavailable; confirm Redis and the `lx_emp_` key handling in the
   target environment before rollout.
6. **Future migration maintenance**: future migration waves after `0125`
   must chain sequentially after their newest parent and update preflight/head
   expectations accordingly.

## Verification

- Backend: `backend/test/test_application_outcomes.py`,
  `backend/test/test_capability_migration.py`,
  `backend/test/test_dodo_billing_preflight.py`,
  `backend/test/test_modal_billing_preflight.py`,
  `backend/test/test_admin_audit_coverage.py`,
  `backend/test/test_gdpr_workflow.py`, plus tracker suites.
- Frontend: `frontend/src/__tests__/tracker-outcomes.test.ts`,
  `frontend/e2e/tracker-outcomes.spec.ts` (source/mocked; no live provider
  calls).
