# Admin chart release markers (issue #2062)

Production deploys are recorded in the append-only `deployment_events` table
(migration `0116_release_events`) and overlaid on the admin Product analytics
charts. Markers are **never inferred from traffic**; a marker exists only when
the verified deploy hook or an audited admin write records it.

## Data contract

Each marker stores:

- `id` (UUID), `commit_sha` (40 lowercase hex), `environment` (`production`),
  `deployed_at` (UTC timestamptz), optional `release_label` (≤120 chars),
  `source` (`deploy_hook` or `admin_manual`), unique `idempotency_key` (≤160
  chars), and `recorded_at`.
- No secrets, tokens, URLs, or user data are stored or returned.
- Migration `0116_release_events` adds a `BEFORE UPDATE OR DELETE` trigger, so
  the table is append-only at the database layer. There is no update/delete API.

## Endpoints

- `GET /admin/releases?days=7|30|90` (validated 1–365) — admin only. Returns
  chronological events with UTC window metadata, `count`, `empty`, and an
  explicit `empty_state` message when no events exist.
- `POST /admin/releases` — admin only, `extra=forbid` body
  `{commit_sha, environment, deployed_at, release_label?, idempotency_key?, reason}`.
  Requires a reason and writes the marker plus an `admin_audit_log` row in one
  transaction. Duplicate idempotency keys return the existing row (HTTP 200)
  without inserting or duplicating the audit row.
- `POST /internal/deploy-events` — signed deploy hook. Requires
  `DEPLOY_EVENT_INGEST_SECRET`; if unset the endpoint fails closed with 503.
  Headers: `X-Latexy-Deploy-Timestamp` (Unix seconds) and
  `X-Latexy-Deploy-Signature` (hex HMAC-SHA256 over
  `<timestamp>.<raw body bytes>`). Signatures are compared in constant time
  and timestamps outside `DEPLOY_EVENT_SIGNATURE_TOLERANCE_SECONDS` (default
  300s) are rejected. The endpoint is narrowly allowlisted in the deployment traffic-hold
  middleware as defense-in-depth for release hooks; the current workflow calls
  it after the hold is lifted.

## Deploy workflow setup

`.github/workflows/deploy-modal.yml` calls `POST /internal/deploy-events` only
for the explicit `held-release` phase, after the deployed revision, health
checks, and template catalog verification have passed. Held cutover deploys do
not record a production marker.

Configure the same random secret in both places:

1. Repository secret `DEPLOY_EVENT_INGEST_SECRET` (GitHub → Settings → Secrets).
2. Backend runtime environment `DEPLOY_EVENT_INGEST_SECRET` (for Modal, add it
   to the `latexy-backend-secrets` secret; for Docker Compose, set it in
   `.env.production`).

The workflow sends
`idempotency_key = github:deploy-modal:<run_id>:<run_attempt>`. Retries inside
one run attempt deduplicate on that key; a GitHub workflow re-run increments
`run_attempt` and therefore records a separate event if the release phase runs
again. For a manual backfill of one deployment, call `POST /admin/releases`
with the original key (or a new one after checking the release list). If the
repository secret is missing, or the hook returns an error/non-matching
response, the workflow emits an explicit warning and leaves the otherwise
healthy release successful; an operator can backfill with `POST /admin/releases`.
The backend hook still rejects all unsigned calls.

Generate the shared secret with `openssl rand -hex 32`.
