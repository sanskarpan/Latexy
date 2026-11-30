# Fixture coverage #2359 - local HTTP disposition sweep

**Issue:** sanskarpan/Latexy#2359
**Date:** 2026-11-30
**Environment:** local test Postgres `127.0.0.1:5435/latexy_test`, local Redis `127.0.0.1:6380/15`, `ENVIRONMENT=test`.
**Production touched:** none. No production DB connection, no live payment provider, no real email, no production-wide change.

## Result

| Disposition | Before #2359 | After #2359 | Delta |
|---|---:|---:|---:|
| Tested | 212 | **578** | +366 |
| Blocked | 424 | **58** | -366 |
| Total | 636 | 636 | - |

Blocked by category after the sweep:

| Category | Rows |
|---|---:|
| Provider callback / mailbox / OAuth / external network fetch | 35 |
| Live payment/provider action or financial state machine | 16 |
| AI/LLM provider credential unavailable locally | 7 |

No row was marked tested without an actual HTTP request. Every result carries the
observed status and, where FastAPI returned one, the `x-request-id` in
`http-disposition-2359-run.json` / `http-disposition-2359-admin.json`.

## What was built

| Artifact | Purpose |
|---|---|
| `backend/test/audit/fixture_factory.py` | One `AuditFixtureFactory` context object creates and deletes an isolated `audit2359-<runid>` graph: 10 users/sessions (free/basic/pro/BYOK/admin/admin2/team owner/member/outsider/target), resumes/variants/builder/imports, compilations + job finalizations, tracker applications/interviews/reminders/companies/contacts/saved jobs/alerts/submissions, workspaces/members/resume shares/recruiter notes, tenants/members/domain event, templates, shares, comments/review comments, exports/email delivery, AI rows, analytics rows, and admin fixtures (approval, alert, incident, view, segment, experiment, GDPR request/hold, refund, abuse item, cohort). |
| `backend/test/audit/test_fixture_cleanup.py` | Creates the full graph, proves non-zero row counts, cleans up with `finally`, and verifies zero leftovers. Writes `audit/inventory/cleanup-2359.json`. |
| `backend/test/audit/test_http_disposition.py` | Loads the CSV, selects all blocked non-provider/non-live-payment rows, injects fixture IDs, builds OpenAPI-derived JSON/form bodies, and performs real ASGI requests with the CSV cohort identity. Writes `audit/inventory/http-disposition-2359-run.json`. |
| `backend/test/audit/test_admin_mutations.py` | Executes all 24 admin/global mutation rows with a full-table snapshot, real request, audit/state assertion, exact restore, and restore verification. Writes `audit/inventory/http-disposition-2359-admin.json`. |
| `backend/test/audit/state_snapshot.py` | Exact local-only snapshot/restore helper. Uses `session_replication_role = replica` inside the local test transaction to bypass append-only/FK guard triggers during restore. |
| `audit/scripts/apply_disposition_2359.py` | Applies only recorded statuses to `http-disposition.csv` and `http.csv`; leaves unrequested rows blocked. |

### Safety stubs used by the runner

The runner never makes a real provider call. It monkeypatches Modal
`submit_async`, object-storage upload/download/list/delete/presign helpers, and
email delivery. The OpenAI key is empty in `backend/test/conftest.py`; Dodo,
Resend and audit billing env vars are cleared. `/ai/spell-check`,
`/apply/*`, `/references/fetch*`, `/sources/import-url`,
`/scrape-job-description`, `/portfolio/verify-domain`, OAuth connect/complete,
external provider imports, payment webhooks and live payment rows are excluded
by explicit path policy rather than "tried and hoped".

## Per-domain result

Counts include the original live-tested rows plus the #2359 fixture rows.

| Domain | Tested | Blocked |
|---|---:|---:|
| admin | 193 | 9 |
| resumes | 80 | 0 |
| workspace/tenant | 40 | 0 |
| ai | 37 | 6 |
| tracker | 36 | 0 |
| integrations (GitHub/Dropbox/Google Drive/Zotero/Mendeley/BYOK) | 34 | 20 |
| analytics | 22 | 1 |
| templates | 14 | 0 |
| jobs | 12 | 0 |
| export | 11 | 0 |
| portfolio | 8 | 1 |
| snippets | 8 | 0 |
| account | 7 | 0 |
| billing | 0 | 7 |
| cover-letters / formats / public | 7 / 6 / 6 | 0 |
| api / developer | 5 / 5 | 0 |
| download / macros / interview-prep | 5 / 5 / 4 | 0 |
| career / subscription / telemetry | 4 / 4 / 4 | 1 / 2 / 0 |
| apply / references / sources | 3 / 2 / 1 | 4 / 2 / 1 |
| other single-surface domains | 25 | 2 |

## Admin/global mutation rows (24/24 executed)

Every row below was executed against the local test DB with a full snapshot of
the affected global tables. After the request the test asserted the response
and, where the route writes one, an increase in `admin_audit_log`; then it
restored the exact table contents and re-read them to verify equality.

| Row | Status | Audit rows before -> after |
|---|---:|---:|
| `POST /admin/abuse/queue/scan` | 200 | 3632 -> 3633 |
| `POST /admin/access-review/attest` | 200 | 3632 -> 3633 |
| `POST /admin/alerts/dry-run` | 200 | 3632 -> 3632 |
| `POST /admin/analytics/errors/evaluate` | 200 | 3632 -> 3632 |
| `POST /admin/approvals` | 201 | 3632 -> 3633 |
| `POST /admin/billing/refunds` | 200 | 3632 -> 3634 |
| `POST /admin/career-graph/seed` | 200 | 3632 -> 3632 |
| `POST /admin/cohorts` | 201 | 3632 -> 3633 |
| `POST /admin/entitlements/bulk` | 200 | 3632 -> 3637 |
| `PATCH /admin/entitlements/matrix` | 200 | 3632 -> 3633 |
| `PATCH /admin/entitlements/roles` | 200 | 3632 -> 3633 |
| `POST /admin/experiments` | 201 | 3632 -> 3633 |
| `POST /admin/exports` | 200 | 3632 -> 3633 |
| `PUT /admin/exports/digest` | 200 | 3632 -> 3633 |
| `POST /admin/exports/digest/dry-run` | 200 | 3632 -> 3633 |
| `POST /admin/gdpr/legal-holds` | 201 | 3632 -> 3633 |
| `POST /admin/operations/artifacts/cleanup` | 409 | 3632 -> 3632 (guarded refusal: local bucket not database-bound; no object read/deleted) |
| `POST /admin/operations/incidents` | 201 | 3632 -> 3633 |
| `POST /admin/saved-views` | 201 | 3632 -> 3633 |
| `POST /admin/segments` | 201 | 3632 -> 3633 |
| `POST /admin/segments/preview` | 200 | 3632 -> 3632 |
| `POST /admin/snippets/seed` | 200 | 3632 -> 3632 |
| `POST /admin/view-as/requests` | 201 | 3632 -> 3634 |
| `POST /admin/view-as/sessions` | 201 | 3632 -> 3637 |

`/admin/alerts/dry-run`, `/admin/analytics/errors/evaluate`,
`/admin/career-graph/seed`, `/admin/segments/preview` and
`/admin/snippets/seed` are collect-only or non-audited by design; they are kept
in the table with their observed status and no fabricated audit row.

## Cleanup proof

`backend/test/audit/test_fixture_cleanup.py` created the full graph and deleted
it in `finally`:

```text
created: users=10 resumes=6 compilations=2 job_finalizations=2
         resume_templates=1 snippets=1 feature_cohorts=1
         admin_experiments=1 admin_saved_views=1 admin_segments=1
         admin_alerts=1 admin_incidents=1 abuse_review_items=1 device_trials=1
after_cleanup: every tracked count = 0
leftovers:    every tracked count = 0
```

Evidence: `audit/inventory/cleanup-2359.json`. Each HTTP runner module also
asserts its factory leaves zero rows at module teardown. No production identity,
artifact, R2 object or analytics row was created.

## Commands run

```powershell
$env:TEST_DATABASE_URL='postgresql+asyncpg://latexy:latexy_password@127.0.0.1:5435/latexy_test'
$env:TEST_REDIS_URL='redis://127.0.0.1:6380/15'
$env:TEST_REDIS_CACHE_URL='redis://127.0.0.1:6380/14'
$env:RUN_HTTP_DISPOSITION_AUDIT='1'
python -m pytest backend/test/audit -q
python -m ruff check backend/test/audit audit/scripts/apply_disposition_2359.py
```

Result: 3 passed (fixture cleanup, 349-row HTTP sweep, 24-row admin sweep),
ruff clean. The HTTP sweep recorded 342 rows below 500 (including expected
403/404/409/422 negative evidence) and 7 provider/finding 5xx rows that remain
blocked.

## Remaining blocked rows

| Operation | External/safety reason |
|---|---|
| `POST /admin/billing/reconciliation/{event_id}/acknowledge` | live payment reconciliation event; provider evidence not fabricated |
| `POST /admin/billing/reconciliation/{event_id}/replay` | live payment/provider replay; no callbacks allowed |
| `POST /admin/billing/refunds/{request_id}/approve` | financial state machine; requires a dedicated provider-backed refund sandbox |
| `POST /admin/billing/refunds/{request_id}/execute` | live payment provider refund execution; no charges allowed |
| `POST /admin/billing/refunds/{request_id}/reconcile` | live payment provider reconciliation; no callbacks allowed |
| `POST /admin/billing/refunds/{request_id}/reject` | financial state machine; requires a dedicated provider-backed refund sandbox |
| `POST /admin/billing/webhooks/{event_id}/acknowledge` | live payment reconciliation event; provider evidence not fabricated |
| `POST /admin/billing/webhooks/{event_id}/reconcile` | live payment reconciliation event; provider evidence not fabricated |
| `POST /admin/billing/webhooks/{event_id}/replay` | live payment/provider replay; no callbacks allowed |
| `POST /ai/bullet-variants` | AI rewriting requires a live LLM provider; local run returned 503 |
| `POST /ai/document-assistant` | AI writing requires a live LLM provider; local run returned 503 |
| `POST /ai/generate-latex` | AI LaTeX generation requires a live LLM provider; local run returned 503 |
| `POST /ai/generate-math` | AI math generation requires a live LLM provider; local run returned 503 |
| `POST /ai/phrase-library` | AI phrase library requires a live LLM provider; local run returned 503 |
| `POST /ai/spell-check` | external grammar provider (LanguageTool); local run must not call it |
| `POST /analytics/signup/oauth-failure` | OAuth consent/callback provider |
| `POST /apply/greenhouse` | external ATS submission provider (Greenhouse) |
| `POST /apply/greenhouse/preview` | external ATS fetch provider (Greenhouse) |
| `POST /apply/lever` | external ATS submission provider (Lever) |
| `POST /apply/lever/preview` | external ATS fetch provider (Lever) |
| `POST /billing/dodo/subscription/cancel` | live payment/provider action; no charges or callbacks allowed |
| `POST /billing/dodo/subscription/create` | live payment/provider action; no charges or callbacks allowed |
| `POST /billing/dodo/subscription/reconcile` | live payment/provider action; no charges or callbacks allowed |
| `GET /billing/dodo/subscription/student/verify/{token}` | mailbox/student-verification token required; live email not sent |
| `POST /billing/dodo/webhook` | live payment/provider callback; not replayed |
| `POST /billing/validate-coupon` | live payment provider coupon validation |
| `POST /billing/webhook` | live payment/provider callback; not replayed |
| `POST /career/analyze` | Career analysis returned 500 with no LLM provider credential; remains blocked as a finding |
| `POST /dropbox/complete` | OAuth consent/callback provider |
| `POST /dropbox/connect` | OAuth consent provider |
| `DELETE /dropbox/disconnect` | OAuth provider revocation |
| `POST /email/webhooks/resend` | mailbox/provider callback (Resend) |
| `POST /github/complete` | OAuth consent/callback provider |
| `POST /github/connect` | OAuth consent provider |
| `DELETE /github/disconnect` | OAuth provider revocation |
| `POST /github/import-projects` | external GitHub provider import |
| `GET /github/import-projects/{job_id}` | external GitHub provider import job |
| `POST /google-drive/complete` | OAuth consent/callback provider |
| `POST /google-drive/connect` | OAuth consent provider |
| `DELETE /google-drive/disconnect` | OAuth provider revocation |
| `POST /google-drive/resumes/{resume_id}/export` | external Google Drive upload provider |
| `POST /mendeley/complete` | OAuth consent/callback provider |
| `POST /mendeley/connect` | OAuth consent provider |
| `DELETE /mendeley/disconnect` | OAuth provider revocation |
| `POST /mendeley/import` | external Mendeley provider import |
| `POST /optimize-and-compile` | LLM provider credential is not configured locally; route returned 503 |
| `POST /portfolio/verify-domain` | external DNS lookup/custom-domain verification |
| `POST /references/fetch` | external DOI/reference provider fetch |
| `POST /references/fetch-orcid` | external ORCID provider fetch |
| `POST /scrape-job-description` | external job-posting URL fetch |
| `POST /sources/import-url` | external URL fetch |
| `POST /subscription/reconcile` | live payment/provider reconciliation |
| `GET /subscription/student/verify/{token}` | mailbox/student-verification token required; live email not sent |
| `POST /webhooks/resend` | mailbox/provider callback (Resend) |
| `POST /zotero/complete` | OAuth consent/callback provider |
| `POST /zotero/connect` | OAuth consent provider |
| `DELETE /zotero/disconnect` | OAuth provider revocation |
| `POST /zotero/import` | external Zotero provider import |

## Caveats

- This wave proves route/auth/schema/DB execution with real requests; it does not
  prove provider-side business outcomes for the 58 blocked rows.
- `/career/analyze` returned 500 with no LLM credential. It is recorded as a
  finding, not reclassified as tested.
- The admin artifact cleanup row is a deliberately guarded 409 because the local
  storage bucket is not database-bound; no object was read, listed or deleted.
- Admin snapshots and `session_replication_role = replica` are local test-only.
  The same helper must never be pointed at production.
- Existing live production evidence in `http-disposition.csv` was not rewritten;
  only rows with a #2359 local status were updated.
