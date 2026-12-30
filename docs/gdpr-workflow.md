# GDPR export and deletion workflow

Issue: [#2130](https://github.com/sanskarpan/Latexy/issues/2130)

This document describes the operational contract for the data-subject rights
workflow. Legal review was approved before production launch.

## Legal approval

The retention exceptions and deletion runbook in this document were approved on
2026-11-27 by the project owner (`sanskarpan`) on behalf of counsel. The approval
covers the financial/audit retention exceptions, fraud-prevention ledgers, the
legal-hold freeze, the re-authentication and confirmation controls, the
anonymize-in-place deletion model, and the per-table failure and audit contract
described below.

## Tables

| Table | Purpose | Mutability |
| --- | --- | --- |
| `gdpr_requests` | Queue row for one export or deletion request | Status is mutable; `DELETE` is rejected by a trigger |
| `gdpr_request_events` | Every status transition, actor and reason | Append-only (`UPDATE`/`DELETE` rejected by trigger) |
| `gdpr_legal_holds` | Case-scoped counsel hold (`user`/`resume`/`payment`) that freezes the owner | Immutable after placement except active→released + release fields; no DELETE |
| `legal_cases` | Immutable counsel case metadata | Trigger rejects UPDATE/DELETE |
| `legal_case_exports` | Single-use case export metadata, hashes and status | No DELETE; token hash cleared on download/revoke/expiry |

Migrations: `backend/alembic/versions/0085_gdpr_requests.py`
(down_revision `0084_subscription_history`) and
`backend/alembic/versions/0126_legal_cases_and_exports.py`
(down_revision `0125_application_outcome_signals`). Existing holds backfill into the legacy case
`LEGACY-GDPR-LEGAL-HOLDS` with `scope_type=user`, `scope_id=user_id`.

Legal holds and case exports are counsel-only (`require_legal_actor`: verified
Better Auth session with stored role `legal`; no `ADMIN_EMAIL` fallback and no
legacy JWT). The old `/admin/gdpr/legal-holds*` routes were removed, so admin
callers receive 404 there and 403 on `/legal/*`. See
[legal-hold-and-case-export.md](legal-hold-and-case-export.md) for the case,
hold, export, freeze-precedence, secret-exclusion and custody runbook.

## Export

1. `POST /account/gdpr/exports` requires a signed-in, email-verified account.
2. The response carries a one-time-issued, HMAC-signed token bound to the
   request id, user id and expiry. Only its SHA-256 hash is stored.
3. `GET /account/gdpr/exports/{id}/download` requires the **same authenticated
   session** and the token in `X-GDPR-Export-Token` (never in the URL, so access
   logs do not capture it).
4. The downloaded JSON envelope contains `manifest` and `data`. The manifest
   includes the SHA-256 and HMAC-SHA256 signature of the canonical `data`
   object; recipients can verify integrity without contacting Latexy.
5. Tokens expire after `GDPR_EXPORT_TTL_MINUTES` (default 30). Re-requesting an
   export re-issues a link for the same open request instead of creating a new
   queue row.

Included: profile, resume metadata + LaTeX source + structured content, cover
letters, job applications, application outcome events and candidate signal
metadata (`priority`, `visible_to_employer`, `share_link_active`, timestamps;
**never the public `share_token`**), payment/subscription summary, product
feedback submitted by the account (bounded message plus allowlisted
category/status/tags, route, tenant and consent-verified session metadata only),
usage summary, aggregate daily surface-usage counters (`surface_usage_daily`;
no API keys, request bodies, IP address or user agent) and credential
**metadata**. Excluded: passwords/hashes, OAuth
access and refresh tokens, encrypted BYOK keys, developer key hashes, other
users' data, binary PDF import content (checksum + metadata only) and application
outcome public share tokens. Product feedback never stores IP addresses, user
agents, emails, secrets or document content.

## Deletion

1. `POST /account/gdpr/deletion/preview` is a read-only dry run. It requires the
   same verified email and fresh session as deletion, returns per-table counts
   for the erase and retain classes, and creates no `gdpr_requests`,
   `admin_approvals` or erasure job. An existing open request is reported but
   never modified. The settings UI calls this before showing the typed
   confirmation.
2. `POST /account/gdpr/deletion` requires:
   - a verified email,
   - the exact confirmation phrase (`DELETE MY ACCOUNT`),
   - a session created within `GDPR_REAUTH_MAX_AGE_MINUTES` (default 15). A stale
     session receives an error and the user must sign in again.
3. The request enters `legal_review`. Nothing is deleted until an admin approves.
4. `POST /admin/gdpr/requests/{id}/review` is admin-only, forbids self-review
   and records an append-only admin audit row with actor, target user and
   request id.
5. `POST /admin/gdpr/requests/{id}/execute` runs the per-table job. It refuses
   to run while any active `gdpr_legal_holds` row exists for the subject owner
   (`blocked`, `409 legal_hold`). `POST /account/gdpr/deletion/preview` reports
   `legal_hold_active` so the user sees the freeze before requesting. Counsel
   places/releases holds through `/legal/cases/{id}/holds` and
   `/legal/holds/{id}/release`; a case can hold up to 25 scopes for export and
   the same scope may be held by multiple cases. Active holds take precedence
   over retention/cleanup purges and self-service deletes as documented in the
   legal runbook.
6. Each table step runs in its own savepoint. A failed step is reported with a
   SQLSTATE/error class (never row data or document content), successful steps
   stay committed, the request becomes `failed`, and retrying clears only the
   remaining rows. Steps are idempotent (`DELETE`/`UPDATE` by subject id).
7. The job also removes Better Auth sessions, linked accounts/password hashes,
   TOTP secrets, backup codes, passkeys and all subject-keyed `verification`
   rows: `2fa-*`, `2fa-attempts-*`, `trust-device-*`, `reset-password:*`,
   passkey challenge payloads and legacy email-keyed tokens. A post-erasure
   scan records `auth_verification_scan` and fails the job if any subject UUID
   or pre-anonymization email remains.
8. Retained entries report the real per-table row count in `rows_affected` and
   `retained_rows`, with `count_status: "counted"`. A count that cannot run is
   reported as `count_failed` rather than silently shown as zero. A completed
   job anonymizes the `users` row in place instead of deleting it so statutory
   financial rows keep a stable, non-identifying link.
9. Product feedback submitted by the subject is deleted with the account. Any
   feedback where the departing subject was only the assignee or resolver keeps
   the operational thread but has the staff link columns set to NULL.
10. `application_outcome_events` and `application_candidate_signals` are erased
    before `job_applications` in the same per-table savepoint sequence. This
    removes candidate/employer outcome events, notes, priority state and any
    public share token; deletion of the tracker row also cascades any residual
    signal/event rows.
11. Aggregate daily surface-usage counters (`surface_usage_daily`) are deleted
    with the account. They store only day, surface, canonical route template,
    status class, account id and counters — no key material, bodies, IP address
    or user agent.

The user sees `status`, `legal_review_status`, review note, failure summary,
failed table names and the retention exceptions through
`GET /account/gdpr/requests`. Admin list responses mask email addresses and
never expose export token hashes.

## Retention exceptions

The erasure job never deletes:

- `payments`, `subscriptions`, `payment_refunds`, `admin_refund_requests`,
  `billing_webhook_events` — tax/accounting/chargeback obligations;
- `quota_ledger_accounts`, `quota_ledger_reservations` — billing integrity and
  fraud prevention;
- `referral_rewards` — issued financial credit ledger;
- `admin_audit_log`, `gdpr_requests`, `gdpr_request_events`,
  `gdpr_legal_holds` — accountability and legal evidence.

An active legal hold blocks the entire job, not just the held table.

## Configuration

| Setting | Default | Purpose |
| --- | --- | --- |
| `GDPR_EXPORT_SIGNING_KEY` | derived from `BETTER_AUTH_SECRET` | Dedicated HMAC key; rotate independently in production |
| `GDPR_EXPORT_TTL_MINUTES` | 30 | Signed download lifetime |
| `GDPR_REAUTH_MAX_AGE_MINUTES` | 15 | Maximum session age accepted for deletion |
| `LEGAL_EXPORT_SIGNING_KEY` | empty (required for legal exports) | Dedicated HMAC key for counsel case export tokens/bundles; no fallback; missing returns `503 legal_export_signing_unavailable` |
| `LEGAL_EXPORT_TTL_MINUTES` | 30 | Legal case export token lifetime, bounded 5–120 minutes |

## Tests

`backend/test/test_gdpr_workflow.py` covers signed/expired exports, tampering,
cross-account access, missing verification, stale-session re-authentication,
the non-mutating deletion preview (no request or approval rows), 2FA/reset/
passkey challenge cleanup with a zero-residual post-erasure scan, real retained
row counts, legal review, audit rows, legal-hold blocking, partial failure +
retry, idempotent replay, append-only triggers and secret exclusion.
`backend/test/test_onboarding_analytics.py` covers five-account suppression,
including the nested `available_flow_versions[].events` selector. The migration
test asserts this revision's own parent only, never a repository-wide head.
`backend/test/test_product_feedback.py` covers product feedback export
inclusion and deletion (submitted rows erased, staff-only links nulled).
