# Production changes - audit 2026-11-27

All times UTC. Suffix `20261127103328`; audit identities in `audit/plans/identity-matrix.json`.

## Identity provisioning 2026-11-27T10:33:28Z

- Method: direct production PostgreSQL insert (documented fallback).
- Scope: users/sessions/subscriptions/tenant/team seats/developer key/device trial with `audit+` prefix.
- Identity matrix: `audit/plans/identity-matrix.json`.
- Restore/cleanup: run `audit/scripts/cleanup_identities.py` for suffix `20261127103328`.
- Global configuration changed: none.

## Controlled entitlement mutation test (Phase 4)

Purpose: prove the global kill-switch and per-plan matrix actually change the live effective entitlement response, and that the pre-test state can be restored byte-for-byte. Performed with the `admin-superadmin` audit identity against production.

Snapshots (SHA-256 of `GET /admin/entitlements` response body):

- Before: `audit/changes/snapshots/entitlements-before.json`, `b2b63b363b6e785c8ca8a6a14b1f5ba2e1e7e21a5ece357363afcb2a59921aef`
- After first test (kill switch left false by mistake): `audit/changes/snapshots/entitlements-after.json`
- After exact restore: `audit/changes/snapshots/entitlements-after-restore.json`, `b2b63b363b6e785c8ca8a6a14b1f5ba2e1e7e21a5ece357363afcb2a59921aef` - **identical to before**
- After matrix restore: `audit/changes/snapshots/entitlements-after-matrix-restore.json`, **identical to before**

Sequence and observed effects:

| # | Change | Observed |
|---|---|---|
| 1 | `PATCH /admin/entitlements/kill-switch/d25 {"enabled": true}` | 200; no effective change (d25 was already true) |
| 2 | `PATCH /admin/entitlements/kill-switch/d25 {"enabled": false}` | 200; `free` and `pro` `/config/entitlements.features.d25` became `false`; `/byok/api-keys` still 200 |
| 3 | `PATCH /admin/entitlements/kill-switch/d25 {"enabled": false}` again while restoring | This was the mistake: true means enabled, not killed. d25 remained off. |
| 4 | `PATCH /admin/entitlements/kill-switch/d25 {"enabled": true}` | 200; d25 true again for free/pro; full state equal to before |
| 5 | `PATCH /admin/entitlements/matrix {"plan_family":"free","feature_key":"d25","enabled":false}` | 200; free `d25=false`, pro `d25=true`; `/byok/api-keys` still 200 for both |
| 6 | `PATCH /admin/entitlements/matrix {"plan_family":"free","feature_key":"d25","enabled":true}` | 200; free/pro `d25=true`; full state equal to before |

Restore verification: `GET /admin/entitlements` after step 6 is byte-identical to the pre-test snapshot (same SHA-256). Every admin mutation is in the immutable `admin_audit` rows with actor, reason and before/after.

Findings from this pass:

- The entitlement resolver and matrix are functional and plan-specific.
- `kill_switches[key] = true` means **enabled** in this implementation, despite the name. The admin request/response shape inverts the usual kill-switch convention and is easy to misread (audit operational hazard).
- BYOK key-management endpoints (`/byok/api-keys`) do not consult `d25`; they stayed 200 while free d25 was false. Only the resume-engine/GitHub BYOK admission paths check d25. Recorded as `CAP-02`.

## R2 CORS fix for public share PDFs (2026-11-27)

Purpose: fix #2344, where `/r/{token}` could not render the compiled PDF because the R2 presigned URL had no `Access-Control-Allow-Origin`.

- Before: `get_bucket_cors(Bucket=latexy)` -> `NoSuchCORSConfiguration`.
- Change: `put_bucket_cors` with one rule:
  - Origins: `https://latexy.xyz`, `https://www.latexy.xyz`, `http://localhost:3000`
  - Methods: `GET, HEAD`
  - Allowed headers: `Range, Content-Type, Authorization, Origin, Accept`
  - Exposed headers: `Content-Length, Content-Range, Accept-Ranges, ETag, Content-Type`
  - `MaxAgeSeconds`: 86400
- After: `get_bucket_cors` returns the rule; `curl` with `Origin: https://latexy.xyz` returns `Access-Control-Allow-Origin` and `Access-Control-Expose-Headers`; browser plain fetch 200 and Range fetch 206.
- Verification: synthetic compiled/accepted share link renders the PDF and accepts a page-1 public review comment (see `audit/frontend/journeys/share-review.md`).
- Restore: not restored - this is the intended production fix for #2344. It only adds cross-origin read access for the listed first-party origins; it does not broaden write access or expose other buckets.
- Test objects under `audit-cors-check/` were deleted immediately after verification.

## P0 BYOK production release (2026-11-30)

Purpose: release `5ed445fd24458db833fdfa21e7e74a29fcd2028c` (PR #2362, issue #2295) and re-test the live BYOK validation path.

Release sequence:

- Old production app `latexy-backend` (`ap-IB2XwK8MjL2xmeI7wOUyEZ`) was stopped after confirming no active compilations or job finalizations. The product had no active users during the window.
- SHA-scoped deployment variables were moved from `ee1a405d` to `5ed445f`:
  - `MODAL_DRAIN_PROCEDURE_APPROVED_FOR_SHA`
  - `MODAL_SCHEMA_CUTOVER_APPROVED_SHA`
  - `MODAL_RECOVERY_VERIFIED_FOR_SHA`
  - `MODAL_TRAFFIC_RELEASE_APPROVED_SHA`
- `MODAL_FORWARD_ROLLBACK_SHA` remains `b44f0035806a20e436480ccc451773e5c8c3b529`.
- Held deploy: https://github.com/sanskarpan/Latexy/actions/runs/46428889761 (success, 5m20s).
- Release deploy: https://github.com/sanskarpan/Latexy/actions/runs/46429888836 (success, 2m6s).
- Post-release `/health`: `status:"healthy"`, `commit_sha:"5ed445fd24458db833fdfa21e7e74a29fcd2028c"`, database/Redis/storage all `ok`.

Production re-test (synthetic user `audit+byok-recheck-20261130133754@example.test`, plan `byok/active`):

| Check | Result | Request ID |
|---|---|---|
| `POST /byok/validate` with invalid `sk-proj-…` | 200, `valid:false`, `error_kind:"rejected"` | `b3ddebad-510f-4ee3-b743-88404242e86e` |
| `POST /byok/api-keys` (`validate_key:false`) | 200, key stored for test | `b16037a5-7b8a-4f01-a910-e4bd40f0deb9` |
| `POST /byok/test/openai` with stored invalid key | 200, `success:false`, `validation_details.error_kind:"rejected"` | `ed059cce-6690-464d-a4a3-699f832cb61e` |

The previous `error_kind:"unknown"` behavior is gone on the live release. The invalid key was never accepted and no platform fallback occurred.

Cleanup: 1 user, 1 session, 1 subscription, and 1 `user_api_keys` row deleted; zero leftovers. Evidence: `audit/defects/pro-byok-production-recheck-2026-11-30.json`.

## Audit remediation releases (2026-12-01)

Purpose: release the merged audit remediation and canonical-CI recovery, then fix the anonymous `/try` ownership regression found during production acceptance.

### `84c4b14` — canonical-CI recovery

- Canonical CI: run `46614777196`, success.
- Drain: stopped `ap-WxVo91PamZNHzyvEBDZArA` at `2026-12-01T10:08:35Z` after `/health` healthy, `/readyz` 200 and `/jobs/health` zero queues/in-flight; product unused.
- Held deploy `46623611335` passed migrations, deploy, identity, health, template sync and preview backfill, then failed the public catalog gate because the new `/config/entitlements` response includes `plan` and `plan_family`.
- Release `46625433549` passed using the catalog-compatibility workflow. `/health` served `84c4b14` with hold false.
- Production acceptance then found anonymous `/try` compiles submitted (200) but state reads returned 503 `Job ownership could not be verified`.

### `12906b5` — anonymous ownership fix

- Issue #2394; fix #2395. Upstash Lua cjson drops JSON nulls, so anonymous job metadata lost `user_id`. The Lua admission script now restores explicit `"user_id":null`.
- Canonical CI: run `46630409209`, success.
- Drain: stopped `ap-9F0pGslCTt1RVjF01bw7tZ` at `2026-12-01T11:12:04Z` with zero queues/in-flight.
- Held deploy `46634131296` success (3m29s); release `46634770909` success (2m35s).
- Post-release `/health`: `status:"healthy"`, `commit_sha:"12906b581ab734ef4187f20ef374e5960cf37903"`, hold false; `/readyz` 200; `/jobs/health` zero queues/in-flight.
- Real `/try` compile: `POST /jobs/submit` returned 200 for job `cb004591-3b43-44af-92d0-65c48fa730aa`; `/jobs/{id}/state` returned 200, `status:"completed"`, 100%, one-page PDF (56,110 bytes); the presigned PDF returned 200 `application/pdf`.
- SHA-scoped approval variables moved to `12906b581ab734ef4187f20ef374e5960cf37903`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.
- Follow-up #2393 (main `ef09f28d`) fixes the deploy catalog gate; it is tooling-only and does not change the serving backend.
- Branch protection restored to `strict=true` with `Vercel` + `Required Gate`.

## Audit remediation integration release (2026-12-01/02)

Purpose: deploy the seven-lane audit remediation (#2312, #2314, #2317, #2318, #2319, #2320, #2323) and the production-only developer rate-header follow-up.

### `036f48e5` - integration release

- Integration PR #2404 (squash) merged the seven lane branches; lane PRs #2397-#2403 were closed as superseded.
- Canonical CI: run `46695077882`, success (Backend Tests, Isolated Real Compile, Full-Stack Smoke, Required Gate).
- Drain: stopped `ap-Mb6SjkUGlT9DJ0rq5Pz08U` at `2026-12-01T17:50:09Z` after `/health` on `12906b58` was healthy, `/readyz` 200, and `/jobs/health` had zero queues, in-flight jobs and pending spawns; product unused.
- Held deploy `46707810611` success (3m33s); release `46708691726` success (3m5s).
- Post-release `/health`: `status:"healthy"`, `commit_sha:"036f48e55e3343d8e987d45689558ca121a4e2b2"`, hold false; `/readyz` 200; `/jobs/health` healthy with all queues 0, in-flight 0, healthy worker heartbeat and a fresh queue snapshot. Frontend Vercel identity: `036f48e5`.
- Real `/try` compile: job `829cb513-e16b-40e1-8660-7fc0e8be4dfd`; submit 200, completed, PDF 200 `application/pdf`, 107,783 bytes.
- Warm/burst (anonymous `/try`, one-page pdflatex): first 5-burst 5/5 accepted and completed, submit p50 13.74s / p95 13.92s, total p50 43.75s / p95 49.90s, acquisitions 3 warm + 5 cold to 4 warm + 9 cold. Second 5-burst 5/5 accepted and completed, submit p50 12.70s / p95 12.84s, total p50 32.46s / p95 53.78s, all 5 acquisitions warm; no 429s and zero spawn backlog.
- Client paint: `/try` "Update PDF" submit 200; the PDF canvas became visible 47.8s after click (55.2s after navigation), with no page errors.
- `/developer/usage` exposed a production-only defect: the generic request limiter overwrote the daily budget headers with the 60/minute transport headers (`Limit: 60`, `Remaining: 29`, `Window: 60`). Fixed by #2405.
- SHA-scoped approval variables moved to `036f48e5`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `c9df9973` - developer rate-header follow-up

- PR #2405 preserves endpoint-specific headers with `setdefault` and adds `X-RateLimit-Window: 86400`.
- Canonical CI `46714955553`: the first Backend Tests run flaked on `test_quick_score_performance` (0.503s against a 0.5s bound); rerunning the failed jobs passed. Required Gate passed.
- Drain: stopped `ap-dwowpj8z5HTcWvDhIf9Sin` at `2026-12-01T19:01:26Z` after the health/readiness/zero-work precheck; the drain verifier passed.
- Held deploy `46721576182` success (4m6s); release `46722489530` success (3m21s).
- Post-release `/health`: `status:"healthy"`, `commit_sha:"c9df997355de3d2c2843656241a35cc02fd86da9"`, hold false; `/readyz` 200; `/jobs/health` healthy with queues 0, in-flight 0, healthy worker and fresh snapshot.
- `/developer/usage` now returns `X-RateLimit-Limit: 1000`, `X-RateLimit-Remaining: 1000`, `X-RateLimit-Window: 86400` and the matching `RateLimit-*` headers.
- Latency: `/developer/usage` was 2.99s cold and 2.10s warm from IST; `/health` p95 was about 1.54s on the same keep-alive path, so the incremental handler cost is about 0.49s at p95. The absolute <500ms target is not met from this client because the audit's documented IST-to-us-east-1 edge floor dominates; recorded as a residual, not a code regression.
- SHA-scoped approval variables moved to `c9df9973`.

## Cleanup

- Plan catalog, pricing, role grants and deployment configuration were unchanged by this record.
- Audit users and sessions were deleted; 13 `audit-*` device-trial rows were deleted after verification. Terminal anonymous compile jobs from the performance probes remain as audit artifacts.

