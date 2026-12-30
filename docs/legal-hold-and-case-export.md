# Legal hold and legal case export runbook

Issue: [#2142](https://github.com/sanskarpan/Latexy/issues/2142)

This runbook covers the counsel-only legal-case workflow: immutable case
metadata, scoped legal holds (user, resume, payment), and single-use case
exports. It complements [GDPR export and deletion workflow](gdpr-workflow.md).

## Operator blockers before enabling in production

Do not enable legal exports or place production holds until all four items are
signed off:

1. **Signing key** — configure a dedicated `LEGAL_EXPORT_SIGNING_KEY` in the
   server secret manager (high-entropy random value; never reuse JWT, Better
   Auth, GDPR or admin export keys). There is **no fallback**: while unset,
   export issuance and download return `503 legal_export_signing_unavailable`.
   `LEGAL_EXPORT_TTL_MINUTES` defaults to 30 and is bounded to 5–120 minutes.
2. **Named, verified legal accounts** — provision at least two named staff
   accounts with verified emails and stored `role = 'legal'`. Legal grants and
   `admin <-> legal` moves require a second admin approval through the existing
   approval queue; self-approval is rejected. Seed accounts out-of-band from the
   database/ops console, not via `ADMIN_EMAIL*` (the admin bootstrap explicitly
   excludes `legal`).
3. **Two-person grant rehearsal** — verify the approval queue can create and
   approve `role_escalation` payloads for `new_role: "legal"` and
   `admin -> legal` / `legal -> admin` moves, and verify the last-legal demotion
   guard (`409 last_legal`) while any active hold exists.
4. **Counsel review** — obtain written counsel sign-off on:
   - the freeze scope (every active hold freezes the resolved owner across
     self-service deletes, retention purges, render artifact sweeps and account
     erasure until released);
   - export contents (case metadata, active+released holds, chain of custody,
     scoped subject data, secret exclusions and binary-PDF exclusion);
   - retention of immutable cases, released holds, export metadata and hashes
     (no raw bundles or raw tokens are persisted);
   - chain-of-custody fields and the PII minimization in export payloads and
     audit metadata.
   The privacy-policy legal-hold note also carries a counsel-review flag.

## Roles and access

- `ACCOUNT_ROLES = user | support | admin | legal`.
- `require_legal_actor` accepts only a Better Auth session whose stored user has
  `role = 'legal'` and a verified email. It never accepts the legacy JWT, never
  uses the `ADMIN_EMAIL` allowlist, and returns `503` on database failure.
- Admin/support gates explicitly reject `legal` (including the `ADMIN_EMAIL`
  fallback), and admin pages reject the legal role.
- `legal` is intentionally absent from `CAPABILITY_ROLES`: legal accounts are
  staff-only and are denied every product capability (and cannot be assigned
  role capability cells).
- Access review roster/flags include `legal` accounts (2FA, stale, never-used
  flags and summary counts).

## Data model (migration `0126_legal_cases_and_exports`)

| Table | Purpose | Mutability |
| --- | --- | --- |
| `legal_cases` | Immutable case number/title/description/creator | Trigger rejects UPDATE and DELETE |
| `legal_case_exports` | Export issuance/download/revocation metadata and hashes | No-delete trigger; status/download/revoke fields mutable; unique partial token hash |
| `gdpr_legal_holds` | Scoped hold owned by a case and subject owner | No-delete + immutability trigger: released rows immutable; only active true→false plus release fields allowed |

`gdpr_legal_holds` now requires `case_id` (`legal_cases.id`, `RESTRICT`),
`scope_type` (`user`/`resume`/`payment`) and `scope_id`; `user_id` remains the
resolved subject owner with `ON DELETE RESTRICT`. Active uniqueness is
`(case_id, scope_type, scope_id) WHERE active`, so the same scope can be held by
multiple cases but not duplicated within one case.

Existing holds are backfilled into the immutable legacy case
`LEGACY-GDPR-LEGAL-HOLDS` with `scope_type = 'user'` and `scope_id = user_id`.
The branch-local migration chains to `0124_campaign_cost_reporting` and is
re-chained by integration if needed.

## API (all routes require `require_legal_actor`)

| Method | Path | Notes |
| --- | --- | --- |
| GET | `/legal/cases` | List cases; audited `legal.cases.listed` |
| POST | `/legal/cases` | Create immutable case (`case_number` unique, title/description bounded); audited `legal.case.created` |
| GET | `/legal/cases/{id}` | Case with holds (active+released), export metadata and custody summary; audited `legal.case.viewed` |
| POST | `/legal/cases/{id}/holds` | `{scope_type, scope_id, reason}`; resolves owner, rejects anonymized/missing scope, `409 hold_exists`; audited `legal.hold.placed` |
| POST | `/legal/holds/{id}/release` | `{reason}`; audited `legal.hold.released` |
| POST | `/legal/cases/{id}/exports` | `{reason}`; requires ≥1 active hold, ≤25 scopes; returns one-time token + `X-Legal-Export-Token` header name + expiry; audited `legal.export.created` |
| POST | `/legal/case-exports/{id}/revoke` | `{reason}`; clears token hash; audited `legal.export.revoked` |
| GET | `/legal/case-exports/{id}/download` | Token only via `X-Legal-Export-Token` header; single-use; `no-store` headers; returns bundle + SHA-256 headers |

The old `/admin/gdpr/legal-holds*` routes and service functions were removed
(they return 404; admins receive 403 on `/legal/*`). Admin GDPR deletion
review/execution remains admin-only.

### Export issuance, download and verification

1. Issuance snapshots the active held scopes and stores only a SHA-256 hash of
   the HMAC token (payload binds version, export id, case id, actor user id,
   expiry and nonce). The raw token is returned once in the response and never
   persisted or logged.
2. Download locks the export row `FOR UPDATE` and verifies: `ready` status,
   row/token expiry, not revoked, token hash, HMAC signature, export/case/actor
   binding and single-use state. Expired exports transition to `expired`
   (audited `legal.export.expired`); revoked/failed/downloaded states are
   refused.
3. The bundle is built on demand and never persisted. It contains the case,
   all holds (active and released), chain of custody from append-only legal
   audit rows, and scoped subject data:
   - `user` scope reuses the factored GDPR subject export;
   - `resume` scope exports the resume row, cover letters and PDF-import
     metadata (binary PDF bytes excluded);
   - `payment` scope exports the payment, subscription summary and refund rows.
   Secrets are scrubbed: passwords/hashes, sessions, OAuth tokens, BYOK
   ciphertext, developer key hashes, webhook secrets and binary PDFs are
   excluded; row caps fail closed (`row_cap_exceeded`, export marked `failed`).
4. The response is a canonical-JSON envelope with `manifest` (`payload_sha256`,
   HMAC signature, algorithm, scope/row counts) and `payload`. The stored row
   records `payload_sha256`, `bundle_sha256` (SHA-256 of the emitted bundle),
   `size_bytes` and `row_counts`; the token hash is cleared. Response headers
   include `Cache-Control: no-store`, `Pragma: no-cache`,
   `X-Content-Type-Options: nosniff`, a sandbox CSP and hash headers. A second
   download is refused (`410 export_already_downloaded`).
5. Any build failure is marked `failed` with a bounded `failure_code` and
   audited `legal.export.failed`.

## Audit visibility

Legal actions (`legal.case.created`, `legal.case.viewed`, `legal.cases.listed`,
`legal.hold.placed`, `legal.hold.released`, `legal.export.created`,
`legal.export.downloaded`, `legal.export.expired`, `legal.export.revoked`,
`legal.export.failed`) are stored in `admin_audit_log` with target types
`legal_case`, `legal_hold` and `legal_case_export`. The admin audit list and
admin export audit reports always exclude `legal.*` actions and legal target
types so admins cannot read them through existing audit surfaces; counsel sees
them in case custody output.

## Hold precedence (freeze scope)

While an owner has any active hold row:

- account deletion execution is blocked (`409 legal_hold`, request moves to
  `blocked`); deletion preview reports `legal_hold_active: true`;
- history-retention purge skips the owner;
- finalization and PDF-import expiry purges skip the owner;
- render artifact sweep protects held finalizations, held compilation
  pointers/owners and excludes held manifests from expiry deletion;
- self-service deletes on resume, checkpoint, cover letter, tracker,
  tracker-workflow, workspace, interview prep, bullet variants, macros, PDF
  imports and comments return `409` with `detail.code = "legal_hold"`;
- credential/BYOK/developer-key revocation, integration disconnect, logout and
  session controls remain available so security response is never blocked.

Releasing the last active hold restores normal deletion/cleanup behavior.
Demoting the last legal account while any active hold exists is rejected with
`409 last_legal`.

## Tests

- `backend/test/test_legal_cases.py` — auth/role matrix, old route removal,
  admin isolation, role approvals, last-legal guard, access review inclusion,
  migration backfill/triggers/constraints, export HMAC/SHA/custody/single-use/
  tamper/expiry/revoke/secret exclusion/caps, audit hiding, invalid scopes.
- `backend/test/test_legal_hold_precedence.py` — purge/cleanup gates, render
  sweep protection, self-service delete gates, multi-case/multi-hold release
  behavior and preview `legal_hold_active`.
- `frontend/src/__tests__/legal-console.test.ts`,
  `account-role-isolation.test.ts`, `admin-approvals.test.ts` — counsel console,
  role isolation and approval prompts.
