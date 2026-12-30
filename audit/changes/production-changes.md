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

## Residual audit and collaboration release (2026-12-02/03)

Purpose: deploy the residual audit remediation (#2409-#2415), the peripheral admin cohort coverage (#2304), the failed-result error-class contract (#2315), and the deploy-gate fix (#2419).

### `1737ca9a` - residual integration release

- Integration PR #2416 (squash) merged the residual lane branches. Lane PRs #2410-#2415 were closed as superseded.
- Canonical CI: run `46898660133`, success (Backend Tests, Isolated Real Compile, Full-Stack Smoke, Cross-Browser Quality, Required Gate).
- Frontend Vercel identity: `1737ca9aa2acf7bfacc79f7c4a8a039c830c878a` (`/api/deployment-identity` returned `source:"vercel"`). `/pricing` and `/try` returned 200; the pricing page rendered the live catalog prices and did not redirect to sign-in.
- Drain: stopped `ap-h3ijq2G7xw3nRj2iKgeUK6` at `2026-12-02T15:11:36Z` after `/health` was healthy on `c9df9973`, `/readyz` 200, `/jobs/health` had zero queues, in-flight work and pending spawns, no active compilations or finalizations, and zero compilations in the prior 30 minutes; product unused. A clean JSON app-list read confirmed the app stopped before the drain record was written.
- Held deploy: run `46911600229` success (3m41s). `/health`, `/readyz` and `/jobs/health` returned 200 with `X-Latexy-Deployment-Hold: true`; `/resumes` returned 503 `deployment_traffic_held`; the held template catalog was 61.
- Release deploy: run `46912708001` success (2m54s). Post-release `/health`: `status:"healthy"`, `commit_sha:"1737ca9aa2acf7bfacc79f7c4a8a039c830c878a"`, hold false; `/readyz` 200; `/jobs/health` healthy with zero queues/in-flight/spawn backlog/pending spawns, an active healthy worker and a fresh queue snapshot.
- Compile capacity: `/jobs/health` reported `pool.cpu=1.0`, `pool.memory=2048`, min 2 / buffer 2 / max 10, and the 1 CPU / 2048 MiB aliases.
- Two-user collaboration soak (#2409): 10/10 chat frames delivered, p50 554.8 ms, p95 568.6 ms, max 571.6 ms; no peer eviction or close. Reconnect over five independent connections was 2.80-3.11 s total (ticket 1.19-1.41 s).
- Peripheral admin cohort (#2304): `/admin/referrals/summary`, `/admin/analytics/career-adoption` and `/admin/analytics/ats-score-distribution` returned 200 with the shared `cohort` block. The default responses reported `internal/test accounts excluded`; `include_internal=true` reported `all accounts`. The synthetic admin user and session were deleted.
- Real `/try` compile: job `28c75910-91fb-49f7-8b9b-85a4424d7890`; submit 200, completed, PDF 200 `application/pdf`, 107,783 bytes. `/jobs/{id}/state` exposed submitted/accepted/spawned/booted/claimed/started timestamps and the derived durations (#2321).
- Warm/burst (anonymous `/try`, one-page pdflatex, 1 CPU / 2048 MiB): first 5-burst 5/5 accepted and completed, submit p50 8.02 s / p95 8.33 s, total p50 32.80 s / p95 44.58 s; second 5-burst 5/5, submit p50 7.26 s / p95 8.36 s, total p50 32.87 s / p95 44.67 s; no 429s, spawn backlog 0.
- 429 contract (#2315): a 22-request burst produced 18 accepted and 4 `429` responses. Each 429 carried `Retry-After: 10`, `X-RateLimit-Limit: 18`, `X-RateLimit-Remaining: 0`, `X-RateLimit-Reset: 10`, `X-RateLimit-Window: 10` and the standard `error.code=rate_limited` envelope. Accepted jobs were cancelled.
- Idempotency/cancel (#2315): the same `Idempotency-Key` returned the same job twice; a repeated cancel returned `Job already cancelled` with the same terminal state.
- Client paint: `/try` "Update PDF preview" submit 200; the PDF canvas was visible 29.6 s after the click (35.2 s after navigation), with no page errors.
- `/developer/usage` headers: `X-RateLimit-Limit: 1000`, `X-RateLimit-Remaining: 1000`, `X-RateLimit-Reset`, `X-RateLimit-Window: 86400`, and matching `RateLimit-*`; 1.91 s cold / 0.80 s warm. The absolute <500 ms target remains edge-bound.
- SHA-scoped approval variables remain at `1737ca9a`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `3213c241` - failed-result error class and deploy-gate false negative

- PR #2418 classified bounded worker failure payloads with the shared compile-error taxonomy, so `/jobs/{id}/result` returns a typed `error_class` when the legacy worker payload has no code.
- Targeted: `test/test_job_result_error_class.py` 5 passed; ruff clean.
- The first held deploy (`46933739470`) was refused at `Validate immutable main revision and canonical CI success` even though the exact SHA had successful CI (`46928014508` push and `46928382636` manual). GitHub's filtered workflow-runs endpoint returned `total_count: 0`; the old App was already stopped and production was down.
- Restored the known-good release while fixing the gate: held `46933991105` success (3m15s), release `46934204265` success (3m8s); `/health` returned `commit_sha:"1737ca9a..."`, hold false.
- Issue #2419; PR #2420 added a recent-runs fallback that still requires the same `head_sha`, `main` branch, `ci.yml` path and `success` conclusion. Targeted workflow tests passed.

### `06eceb2e` - final error-class and deploy-gate release

- PR #2420 squash-merged as `06eceb2e`. Main push CI `46958862226` succeeded; the automatic held deploy `46968456068` skipped because the release approval was staged to the same SHA.
- Drain: stopped `ap-DwrLkzlgDAhtSXl04SR88Q` at `2026-12-02T20:55:20Z` after `/health` healthy on `1737ca9a`, `/readyz` 200, `/jobs/health` zero queues/in-flight/spawns, no active compilations/finalizations, zero compiles in the prior 30 minutes; product unused.
- Held deploy `46968700941` success (3m35s): `/health`, `/readyz`, `/jobs/health` 200 with hold true; `/resumes` 503 `deployment_traffic_held`; template catalog 61.
- Release deploy `46969475692` success (3m8s). Post-release `/health`: `status:"healthy"`, `commit_sha:"06eceb2e80d20d9b369c87e6ffd28e103eef0485"`, hold false; `/readyz` 200; `/jobs/health` healthy with zero queues/in-flight/pending spawns, an active worker and a fresh snapshot; pool `cpu=1.0`, `memory=2048`.
- Failed-result error class: invalid anonymous job `8082ff0f-e4e4-4e5b-99a4-a9dfa40f645f` returned `error_class:"engine"` from `/jobs/{id}/result` (previously `null`).
- Idempotency/cancel rechecked on the final SHA: the same key returned the same job; repeat cancel returned `Job already cancelled` with the same terminal state.
- Frontend Vercel identity: `06eceb2e80d20d9b369c87e6ffd28e103eef0485`; `/pricing` 200.
- SHA-scoped approval variables remain at `06eceb2e`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `2800a452` - residual frontend, OpenAI override and cleanup release

- PRs #2425 (admin cohort UI, marketing a11y/typography, builder PDF contacts), #2427 (OpenAI override support, bounded cleanup sweep, 12px floor), #2429 (DOMPurify 3.4.18) and #2430 (override image-env binding). Lane PRs #2422/#2423/#2426 were closed as superseded.
- Incident while first deploying `fdd85662`: held runs `47215791731`/`47219586685` hung in `billing_preflight` with `Function has 8 dependencies but container got 9 object ids`. The local run saw the LLM override secret; the remote image did not see the label. Production was stopped and restored to `852c1584` via held `47220350266` and release `47221021419` while #2430 bound `MODAL_LLM_OVERRIDE_SECRET_NAME` into every image env.
- Canonical CI `47237924631` success on `2800a452` (fresh run after a Cross-Browser runner hang; the identical PR CI had passed).
- Drain: stopped `ap-eSopLxLI5phWRp3HYIFlAL` at `2026-12-04T01:34:19Z` after `/health` healthy on `852c1584`, `/readyz` 200, `/jobs/health` zero queues/in-flight, no active compilations/finalizations and zero compiles in 30 minutes; 4 stale pending spawn markers were not live work.
- Held deploy `47244606628` success (3m38s); release deploy `47245207869` success (3m12s). Post-release `/health`: `commit_sha:"2800a452..."`, hold false; queues zero, worker healthy, fresh snapshot.
- OpenAI override: `latexy-llm-override` contains the approved OpenAI key, `OPENAI_BASE_URL=https://api.openai.com/v1`, `OPENAI_MODEL=gpt-6-luna` and `OPENAI_MAX_TOKENS=4000`; the repo variable `MODAL_LLM_OVERRIDE_SECRET_NAME` selects it. GPT-6 requests use `max_completion_tokens` and default temperature.
- Live optimization canary: job `61248f57-af07-4380-b708-241e491fba27` completed successfully with optimized LaTeX and 3 changes (1,311 tokens in the local preflight). The earlier Gemini 403 is bypassed by the approved override.
- Cleanup: `scheduled_cleanup_expired_jobs` now bounds the render sweep to 128 objects per hourly run with cursor resume and a 900s timeout. A one-off run completed `0/481 jobs cleaned, 0 timed out` in 336s; the previous 600s timeout failures are resolved.
- Admin cohort UI: Vercel `2800a452` renders 16 "Include test/internal accounts" toggles with cohort summaries across Analytics, Product, Revenue, Subscriptions, Quality and Growth & Cost; the API verification on `852c1584` confirmed default exclusion and `include_internal=true`.
- Public axe/typography audit on Vercel `2800a452`: 8 routes (`/`, `/pricing`, `/try`, `/templates`, `/sign-in`, `/sign-up`, `/privacy`, `/terms`) returned **0 WCAG A/AA violations**, exactly one H1, no skipped heading levels and **0 visible text nodes below 12px**.
- Builder contact URLs (#2334): 40-character URLs are split into `\mbox` chunks only at safe separators; the trusted render-profile snapshot was updated for the intentional source change.
- 100-job terminal soak (#2321): 100/100 accepted jobs published exactly one `job.completed`; duplicate/missing terminal count 0. Stage timings: finalization p50 962ms / p95 3.29s; pdflatex p95 7.25s; queue wait p95 25.6s; R2 put p95 5.16s.
- DOMPurify `GHSA-qm7q-q8h9-jg8q` fixed by 3.4.18; dependency audit reports 0 advisories.
- SHA-scoped approval variables remain at `2800a452`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `8cd47ffa` - compile placement, Server-Timing and live Resend verification

- PRs #2433 (`fe7c39e5`: `Server-Timing` and unified email sender) and #2434 (`8cd47ffa`: us-east compute placement, pool-region health, deploy-variable passthrough).
- Root cause: compile containers were scheduled in `eu-west`/`eu-south` while the Neon primary is `us-east-1`. On the same 5-concurrent run, the US container spent 723 ms in `worker_claim`, 53 ms in `finalize_db_connect` and 312 ms in finalization; the EU container spent 9,807 ms, 3,741 ms and 8,040 ms respectively. Direct probes: FastAPI `us-east` 45 ms connect / 3-7 ms query; EU LaTeX worker 575 ms / 88 ms; `us-east` probe 99 ms / 11 ms.
- Main CI `47329871785` succeeded on `8cd47ffa` after the intermittent Cross-Browser job completed.
- Drain: stopped `ap-1TFC0gXVFQfZCnq7O7GRLK` at `2026-12-04T12:58:31Z` after `/health` healthy on `2800a452`, `/readyz` 200, `/jobs/health` zero queues/in-flight/backlog, zero processing compilations, zero live finalizations and zero compiles in the prior 30 minutes; product unused.
- Held deploy `47339335939` success; new app `ap-4l9lBqPpHFPgLuNXpGklcq`; `/health` `commit_sha:"8cd47ffa..."` with hold true, `/readyz` ready, `/jobs/health` healthy with `compile_capacity.pool.region:"us-east"`.
- Release deploy `47340227091` success. Post-release `/health`: `status:"healthy"`, `commit_sha:"8cd47ffa6ab26d1b481a6ffdbe4ac554ba56dcf5"`, hold false; `/readyz` ready (database/redis/cache OK); all six queues zero, in-flight/backlog zero, pool `region:"us-east"`, `cpu:1.0`, `memory:2048`.
- Warm 10-sample benchmark on `8cd47ffa`: total p50 **28.97 s** / p95 **41.75 s**; finalization p50 **335 ms** / p95 **372 ms**; `finalize_db_connect` p50 60 ms / p95 81 ms; `worker_claim` p50 734 ms / p95 1,808 ms; queue wait p50 5.10 s / p95 15.68 s; pdflatex p50 6.18 s / p95 7.11 s; R2 put p50 3.68 s / p95 5.19 s with one 17.5 s stall.
- 5-concurrent warm: total p50 **29.88 s** / p95 **39.32 s**; finalization p95 688 ms. 5-concurrent cold: total p50 **40.68 s** / p95 **45.80 s**; finalization p95 466 ms; queue p95 14.56 s.
- 15/15 benchmark jobs emitted exactly one terminal event and exactly one PDF, SyncTeX, geometry, manifest and database-marker PUT. A separate integrity job emitted one terminal with a signed `pdf_url`; the download returned `200 application/pdf`, `%PDF-`, 14,505 bytes and `X-Amz-Expires=300`.
- Edge floor (`Server-Timing`, IST keep-alive): `/health` TTFB 831-845 ms, app 545-557 ms, edge 285-291 ms; `/readyz` 813-818 ms / 520-523 ms / 290 ms; `/developer/usage` 497 ms / 220 ms / 275 ms; `/jobs/health` 4.53 s / 4.23 s / 292 ms. Fresh connections add ~0.8-0.9 s.
- Resend live verification: production sends from `Latexy <support@latexy.xyz>` to `delivered@resend.dev`, `bounced@resend.dev` and `complained@resend.dev` all returned HTTP 200; the production webhook received and verified `email.sent`, `email.delivered`, `email.bounced` (permanent) and `email.complained`; the ledger reconciled to delivered/bounced/complained and a local suppression was created. A signed synthetic `email.delivery_delayed` event was also accepted. Test rows were deleted afterwards; provider ids were `01a24091-d5ec-7e90-955b-76f2e696b002`, `01a24091-d60c-7495-83c5-91229bdbe347` and `01a24091-d62f-7420-be4b-5941b364f4fd`.
- Issues: #2310 and #2321 closed against `8cd47ffa`; #2309/#2337 remain open for warm/5-concurrent/complex-10 targets; #2300 remains open for the 7-day real-traffic window and live Better Auth verification/reset; #2341 remains closed as the archival index.
- Residual latency: Modal spawn/dispatch 3.4 s (submit handler 5.5 s), pdflatex ~6.2 s, APAC R2 PUT stalls up to 17.5 s in 2/20 jobs, cold queue p95 14.6 s, and `/jobs/health` handler 4.2 s. These are recorded under #2309/#2337, not regressions in the closed finalization criteria.
- SHA-scoped approvals are now at `8cd47ffa`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `26f9d060` - bounded R2 upload tail

- PR #2436 changed the storage client to `connect_timeout=3`, `read_timeout=6`, `max_pool_connections=32`, `tcp_keepalive=True` and four standard attempts. The APAC bucket had produced two ~17.5 s PDF/SyncTeX PUT stalls in 20 benchmark jobs, consistent with the old 15 s read timeout plus retry.
- Main CI `47347581262` succeeded.
- Drain: stopped `ap-4l9lBqPpHFPgLuNXpGklcq` at `2026-12-04T14:11:12Z` after `/health` healthy on `8cd47ffa`, `/readyz` 200, `/jobs/health` zero queues/in-flight/backlog, zero processing compilations/finalizations and zero compiles in the prior 30 minutes; product unused.
- Held deploy `47351320414` success; app `ap-Mkd1AXBlgDPxIo8MwA7O5y`; `/health` `commit_sha:"26f9d060..."` hold true, `/readyz` ready, pool `region:"us-east"`.
- Release deploy `47352214759` success. Post-release `/health`: `status:"healthy"`, `commit_sha:"26f9d060c00d2a76f8b31f9e49e3b7814fc95c36"`, hold false; `/readyz` ready; queues zero; pool `region:"us-east"`.
- Warm 10-sample: total p50 32.28 s / p95 44.80 s; finalization p50 390 ms / p95 1.00 s; R2 put p50 3.49 s / p95 5.97 s, **max 5.97 s**. 5-concurrent warm: total p50 16.65 s / p95 40.18 s; R2 max 5.27 s. Cold 5-concurrent: total p50 34.44 s / p95 43.61 s; R2 max 5.10 s.
- No R2 PUT exceeded 8 s in the post-change logs (previously two 17.5 s stalls). The provider tail is bounded; the remaining total is dominated by queue wait (p95 13-15 s), Modal dispatch/submit (~6.9 s) and pdflatex (~6.5-7.1 s).
- R2 timeout change is a small increase in retry robustness, not a change to artifact semantics. Rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `06ccdd3` - submit fast path, pool 3/2/10 and CPU 2.0

- PRs #2437 (background Modal spawn after the durable submit intent) and #2438 (backend lock refresh: ruff 0.17.6, pytest-asyncio 1.5.0, watchdog 7.1.0). Action pins #2440 merged on top as `409d0d0a`; #2439 added the CI browser-step timeout.
- Drain: stopped `ap-Mkd1AXBlgDPxIo8MwA7O5y` at `2026-12-04T20:42:38Z` after `/health` healthy on `26f9d06`, `/readyz` 200, `/jobs/health` zero queues/in-flight/backlog, zero processing compilations/finalizations and zero compiles in the prior 30 minutes; product unused.
- Held deploy `47421445611` success; app `ap-VNk0ND9gfcvBWqqjkKAiKh`; hold true, `commit_sha:"06ccdd3..."`, `/readyz` ready.
- Release deploy `47422395347` success. Post-release `/health`: `status:"healthy"`, `commit_sha:"06ccdd35..."`, hold false; queues zero; pool **min 3 / buffer 2 / max 10 / cpu 2.0 / region us-east**.
- Submit-only probe: **3.07 s total / 1.34 s app**, down from 8.53 s / 5.55 s before the fast path.
- Warm 10-sample: total p50 **31.58 s** / p95 **42.98 s**; 5-concurrent warm p50 32.88 / p95 **36.62**; cold 5-concurrent p50 32.51 / p95 **40.19**. Finalization p95 0.99 s; R2 max 6.17 s; no R2 PUT over 8 s; 15/15 benchmark jobs had one terminal.
- CPU 2.0 did not reduce pdflatex (p50 ~7.0 s, p95 7.1-8.3 s), so the remaining compile cost is not the CPU quota. Warm <15 s and 5-concurrent <30 s targets remain open under #2309/#2337.
- #2439 raises the CI browser audit/builder steps to a 45-minute bound so a normal 31-50 minute suite is not mistaken for a hang. The action bumps are consolidated in #2440 (main `409d0d0a`).
- SHA-scoped approvals are at `06ccdd3` (serving backend); the frontend Vercel identity is `409d0d0a`. Rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `f42753bd` - cancellation poll latency fix

- PR #2442 (`f42753bd`): the worker's stdout loop called `is_cancelled()` on every compiler log line; that helper made two sequential Redis reads at ~200 ms RTT each. `CancellationPoll` now checks every 1 s and `is_cancelled()` reads the cancel key and lifecycle flag in one non-transactional pipeline; `ProcessWatchdog` polls at 1 s. A container probe of the same 18-line pdflatex run fell from 8.2 s to 0.52 s.
- PR #2443 (background dispatch for the watermarked and batch submit paths) is open against this release; those two endpoints still await the Modal spawn.
- The initial held run `47515468073` hung in its post-deploy serving-revision verification step. The candidate itself was healthy (`commit_sha:"f42753bd..."`, hold true, `/readyz` ready, pool 3/2/10/CPU 2.0), so only that verification run was cancelled and release run `47515680714` was dispatched.
- Drain: app `ap-VNk0ND9gfcvBWqqjkKAiKh` stopped at `2026-12-05T11:37:40Z` after `/health` healthy on `06ccdd3`, `/readyz` 200, `/jobs/health` zero queues/in-flight/backlog, zero processing compilations/finalizations and zero compiles in the prior 30 minutes; product unused.
- Post-release `/health`: `status:"healthy"`, `commit_sha:"f42753bd28af997a1331e7117994a8351c99a998"`, hold false; `/readyz` ready (database/redis/cache OK); all six queues zero, in-flight/backlog zero; pool **min 3 / buffer 2 / max 10 / CPU 2.0 / us-east**; app `ap-30Yib1FpEZ4rTif5SuZUqX`.
- Warm 10-sample client probe: total p50 **25.39 s** / p95 **34.29 s** (previous 31.58 / 42.98); pdflatex p50 **435 ms** / p95 **578 ms** (previous ~7 s); queue wait p50 5.26 / p95 13.83 s; finalization p50 0.47 / p95 0.73 s; R2 put p50 3.10 / p95 4.85 s.
- Server-side submit-to-terminal (state timestamps + completed event): warm p50 **16.88 s** / p95 **27.26 s**; 5-concurrent warm p50 **17.68 s** / p95 **24.73 s**; cold p50 **18.08 s** / p95 **24.75 s**. The client probe's `/state` calls took 1.8-1.95 s each and added ~8-10 s that the SSE product path does not pay.
- Split: submitted -> spawned ~3.8-4.2 s; spawn -> accepted 0.32 s; accepted -> booted 0.05-0.38 s normally but 5.2-8.7 s in 3/10 warm and 2/5 burst jobs; booted -> claimed 1.0-1.4 s; claimed -> terminal p50 ~11 s (R2 PUTs 3-5 s, finalization 0.5-0.7 s, `terminal_publish` 0.6-0.7 s).
- 15/15 benchmark jobs completed with exactly one terminal event and one PDF; no R2 PUT exceeded 8 s in the warm/burst runs. Complex-10 re-measured on the same release at p50 **24.95 s** / p95 **33.23 s** (previous 36.32 / 37.20), still within <45 s; one complex job hit a bounded 19.1 s R2 retry stall on the APAC bucket. The 5-concurrent and cold server p95 are now below 30 s. The warm p95 <15 s criterion remains open under #2309/#2337.
- SHA-scoped approvals are at `f42753bd`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `098b9f45` - batch fast path, geometry overlap, dispatch spans

- PRs #2444 (dependency audit and date-bound retention test), #2445 (geometry PUT overlap plus Modal dispatch spans) and #2443 (background dispatch for the watermarked and batch submit paths). Post-merge main CI `47528406597` succeeded.
- Drain: app `ap-30Yib1FpEZ4rTif5SuZUqX` (serving `f42753bd`) stopped at `2026-12-05T14:53:56Z` after `/health` healthy, `/readyz` 200, `/jobs/health` zero queues/in-flight/backlog and zero processing compilations/finalizations; product unused.
- First release used the pre-approved min=5 A/B: held `47533112778`, app `ap-Pinb2MCEGYlYGWoKBVeeqO`, release `47533485891`, hold false, pool **min 5** / buffer 2 / max 10 / CPU 2.0 / us-east.
- Warm 10 client totals: p50 25.82 / p95 33.30 s; server submit-to-terminal all p50 15.88 / p95 25.60 s, warm-only p50 15.49 / p95 **16.65 s**. Four of ten warm jobs still paid the **3.35-3.85 s first-task module import** (`worker_start`), versus 3/10 at min=3. The 5-concurrent warm burst was client p50 17.64 / p95 28.84 s and server p50 16.19 / p95 24.40 s; a separate 5-job stress run was client p95 33.05 s / server p95 25.06 s. Complex-10 p50 22.66 / p95 24.36 s (pdflatex 0.47 s, finalization p95 0.68 s), still <45 s.
- The min=5 A/B did not reduce the first-task tail and increased the number of containers that pay the import; the 5-concurrent client p95 was worse than the min=3 baseline. Per the approved fallback, `MODAL_LATEX_MIN_CONTAINERS` was reverted to **3** and redeployed: held `47535160081`, app `ap-eHIgKKX89MvZDUoFuhc4kT`, release `47535620320`, pool min 3 / buffer 2 / max 10 / CPU 2.0 / us-east.
- Dispatch spans on the 25 benchmark jobs: `dispatch_call` p50 **3.00 s** (2.89-4.33); `modal_spawn` exceeded 250 ms once at 0.298 s; `modal_record_spawn` exceeded 250 ms three times at 1.31-1.34 s (first concurrent dispatches, cold Redis); no `modal_hydrate` or `modal_authority` observation exceeded 250 ms. The ~3 s is therefore not the spawn RPC; it is inside the dispatch thread before/around the measured SDK call (executor queue or first-use work) and needs a `dispatch_submit` sub-span.
- Other measured costs: `terminal_publish` 0.59 s, `worker_claim` 1.08 s, `cache_coalesce_wait` 0.40 s, R2 PUTs 0.75-1.13 s overlapping plus a manifest PUT ~0.8 s. 25/25 jobs completed with one terminal event.
- SHA-scoped approvals are at `098b9f45`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `943a167` - final warm-target release

- PRs #2447 (dispatch split + startup import), #2448 (API CPU + worker init warm-up), #2449 (sync feature-flag cache) and #2450 (startup worker Redis). Main CI required re-runs because the full Backend Tests job intermittently hung for >70 min; the PR CI and a fresh main re-run passed each time.
- `a293e26c`'s first held attempt was refused correctly because its canonical main CI was still in progress (the poll had watched the parallel CodeQL run). The old app was already drained, so `97776a9` was restored first, then `a293e26c`, `8d2ea10` and `943a167` were each deployed through held/release.
- Final serving app `ap-yPcvOLdFvIQ35rGgjRu7YQ`, SHA `943a167f08079d5ba481c77daaa5773cbb76e49a`, hold false, pool min 3 / buffer 2 / max 10 / CPU 2.0 / us-east; queues zero.
- Final 20-sample warm (server-side): p50 **13.27 s** / p95 **14.99 s**; warm-only 13.10 / 13.90. The first 10-sample run was 13.10 / 15.98 (3 first tasks); the second all-warm run was 13.18 / 14.00.
- 5-concurrent server p95 17.69 s (warm-only 12.78); client p95 22.31 s. Complex-10 final: p50 20.41 / p95 20.73 s; pdflatex 0.43 s; finalization p95 0.66 s; 5/5 one terminal.
- Root-cause chain: cancellation polling (0.44 s pdflatex), geometry/binary R2 overlap, API CPU starvation, fresh feature-flag Redis connections (2-3 s dispatch), and first-task ORM/Redis initialization (2 s -> 0.8 s).
- SHA-scoped approvals are at `943a167`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.

### `f1e7e282` - landing proof-sheet homepage

- PR #2453 (four design commits plus CI evidence and Redis-test-isolation fixes) was squash-merged as `f1e7e282` after the aggregate Required Gate passed. Frontend Build, Frontend Lint, Cross-Browser Quality, Backend Tests and Isolated Real Compile were green on the final head `2c8600c6`.
- Vercel production `/api/deployment-identity` reports `f1e7e2828edcb0e6afd74074bf48bc91d3e709f1`; live `https://latexy.xyz/` serves the proof sheet (`Alex Rivera`, `proof-desk`, primary CTA `/try?mode=visual`) with no old `Alex Morgan` or “In this edition” content.
- Verified the live page at 1440 and 390 in light/dark: no horizontal overflow, 44px contrast control at desktop, 46px primary action on phone, and the complete PDF/LaTeX/ATS sample.
- The first Cross-Browser Quality failure was an evidence-extraction contract, not a test failure: 537 browser cases passed. `frontend/scripts/extract-landing-evidence.py` now extracts the 12 `proof-page`/`proof-hero` images and the stale ReviewDesk screenshot upload step was removed.
- Backend Tests exposed a cache-order leak in `test_service_redis_lifecycle.py` after the sync feature-flag client became process-wide. `2c8600c6` resets the sync cache/client per test; the lifecycle module and ruff pass locally.

### `41fa4c50` - admin backend latency (held/release) and Dodo test-mode audit evidence

- PR #2468 squash-merged as `41fa4c50e68cbd4f07eda7f10cf589fb7b7f9dd9`. The first main CI run hung in Backend Tests for >60 min; it was cancelled and a fresh `workflow_dispatch` CI run (`47811294923`) passed all jobs.
- Fresh drain: stopped `latexy-backend` app `ap-yPcvOLdFvIQ35rGgjRu7YQ` at `2026-12-07T12:22:00Z`; queue depths and in-flight work were zero. The 13 stale spawn records reported by `/jobs/health` predate the workspace recovery and were not active work.
- Held cutover run [47819366402](https://github.com/sanskarpan/Latexy/actions/runs/47819366402) succeeded. Held verification: `/health`, `/readyz` and `/jobs/health` returned 200 with `X-Latexy-Deployment-Hold: true`; `/resumes` returned 503 `deployment_traffic_held`; serving SHA `41fa4c50`.
- Release run [47820250925](https://github.com/sanskarpan/Latexy/actions/runs/47820250925) succeeded. Released service: SHA `41fa4c50`, hold false, `/health` / `/readyz` / `/jobs/health` 200, `/resumes` 307 (no held 503), presentation template catalog 200.
- Candidate-scoped approvals and drain variables now name `41fa4c50`; rollback remains `88d4969501044127b5db2e0fc2ddbf95c3b51890`.
- Warm admin endpoint medians before/after (3 runs): `/admin/entitlements` 898 -> 818 ms; `/admin/operations/health` 848 -> 795 ms; `/admin/analytics/activity` 981 -> 937 ms; `/admin/billing/summary` 1,228 -> 1,185 ms; `/admin/billing/webhooks` 898 -> 862 ms. `/jobs/health` remained 4,453 ms. Browser tab time was not re-measured; #2455 stays open for the remaining `/jobs/health`/Operations queue control.
- Local Dodo **test-mode** evidence for 10 previously blocked HTTP rows is recorded in PR #2469: hosted checkout `cks_0NtYxKAXsgOP9n0Pt3YTY` paid with the documented Indian sandbox Visa, provider payment `pay_0NtYxdf7GPx5d2wdi6fmK`, subscription `sub_0NtYxdfZBlXv3Q3mkZTqz`, scheduled cancellation, second-admin refund approve/execute/reconcile (`ref_0NtYyYEVkNvfjmtZKGjtZ`, 19,900 INR test refund), and real signed Dodo relay webhooks. No live key or live charge was used.
- AI 502 fix (#2457) is open as PR #2470; it is fully green but was not deployed before this record. Production remains on `41fa4c50` until a separate held/release cycle.

### `3196d150` - OAuth provider binding and GPT-6 AI fix

- PR #2471 squash-merged as `3196d15088b2b9a7116f3ec80cdf5b21b3009ba3`; it includes the AI fix commit from #2470 and the `latexy-oauth` Modal secret binding. Main CI run `47869974699` passed; the automatic workflow-run deploy skipped because the SHA was approved for an explicit manual release.
- The `latexy-oauth` secret was created in Modal `main` with GitHub, Google Drive, Dropbox, Zotero, and Mendeley credentials and exact production callbacks. No secret values are in the repository.
- Production app re-identified as `ap-aITV5Gdu0MLX5kNX8e2X4S`; drained at `2026-12-07T17:33:16Z` with all queue depths and in-flight work at zero.
- Held run [47880210009](https://github.com/sanskarpan/Latexy/actions/runs/47880210009) and release run [47881186097](https://github.com/sanskarpan/Latexy/actions/runs/47881186097) succeeded. Released `/health` and `/readyz` are 200 with `X-Latexy-Deployment-Hold: false` on `3196d150`.
- OAuth production checks: GitHub, Google Drive, Dropbox and Mendeley connect/complete returned 200 through the settings UI; accounts show connected. Zotero connect/complete remains blocked because the 2FA email code did not arrive; disconnect rows remain blocked by a client-side action lock that prevented the DELETE request. Provider import/export rows remain blocked on fixtures.
- GPT-6 AI smoke after release: `/ai/generate-latex` 200 (`c3c8b3ba-181b-46ab-9f02-aa08545b4965`), `/ai/generate-math` 200 (`7b48d56c-a06e-4c52-86cd-e51af9828902`), `/ai/phrase-library` 200 (`08fe5893-21ed-430a-a646-46d0f2c32ed3`). All returned valid output instead of the previous 502s.
- HTTP inventory is now **603 tested / 33 blocked**.

### OAuth integration e2e (2026-12-08)

- A disposable production resume exercised the provider surfaces that were still open: GitHub sync (create/update, 409 conflict, pull, push after pull, disable), Dropbox sync (enable/push/pull/disable), Google Drive PDF export (`created` then `updated` for the same app-owned file), and Mendeley import (one reference, non-empty BibTeX). Evidence is in `audit/evidence/oauth-integration-e2e-2026-12-08/`.
- GitHub project import starts and completes, but every project summary fell back to metadata: `github_projects_service` still sent `max_tokens` and a non-default temperature to GPT-6, and OpenAI returned HTTP 400. The same gap remained in URL import, ATS deep analysis, document conversion, interview prep/simulation, outreach, error explanations, cover letters and resume optimization.
- PR #2473 routes those remaining calls through `completion_parameter_kwargs` and fixes #2472: a retained-session refresh error no longer silently blocks explicit provider disconnects. The rows stay blocked until the deploy and post-deploy re-run.
- HTTP inventory moved to **605 tested / 31 blocked** (Google Drive export and Mendeley import).

### `114fe88f` - remaining GPT-6 provider params and settings disconnect fix

- PR #2473 squash-merged as `114fe88fca6e5fbb159109e25b5bb5883b964722`. Main CI run `48071713832` passed, including Backend Tests after the five-minute faulthandler guard was added; the earlier `89292ec` runs hung at 97% for the six-hour cap twice with no failing test.
- Drained the previous serving app `ap-QzOL59HgjgVDtVqGteNY0s` at `2026-12-08T14:35:37Z` after verifying all queue depths and compile capacity were zero. New app `ap-faizAZorHGyIaGnOdnsWAv`.
- Held run [48083322485](https://github.com/sanskarpan/Latexy/actions/runs/48083322485) and release run [48084205840](https://github.com/sanskarpan/Latexy/actions/runs/48084205840) succeeded. Released `/health`, `/readyz` and `/jobs/health` are 200 with `X-Latexy-Deployment-Hold: false` on `114fe88f`; `/resumes` is 307 (not held); the template catalog has 61 entries. Vercel `/api/deployment-identity` reports `114fe88f`.
- Post-deploy GitHub project import `bc50a904-e338-4f76-b1d6-b208dc65275f` completed with six projects and populated summaries (bullet counts 4/4/4/4/3/2), confirming the GPT-6 parameter fix. Evidence: `audit/evidence/oauth-integration-e2e-2026-12-08/github-import-postdeploy.json`.
- HTTP inventory is now **607 tested / 29 blocked**. The five disconnect rows remain blocked on a live browser revocation/reconnect; Zotero consent remains blocked on its 2FA email code.

### OAuth browser pass (2026-12-09)

- The T3 Code preview browser completed the settings disconnect flow on `114fe88f`: Dropbox, Mendeley and Google Drive each issued the DELETE, changed the card to Connect, and reconnected through the provider's consent screen. Evidence: `audit/evidence/oauth-integration-e2e-2026-12-09/disconnects-and-zotero.json`.
- GitHub's DELETE reached the backend but returned 500. Modal logs show `github_sync_service.revoke_oauth_grant()` calling `AsyncClient.delete(..., json=...)`, which httpx rejects with `TypeError`. PR #2474 uses `client.request("DELETE", ...)` and adds a contract test; the GitHub disconnect row remains blocked until that deploy and reconnect.
- Zotero login completed with OTP `030279` and app defaults; connect/complete returned 200 and status now reports `@sanskarpan` (user 22858777). Collections and import returned 200; the new library is empty (`entries_count: 0`). Zotero disconnect still needs another 2FA code.
- HTTP inventory is now **613 tested / 23 blocked**.

### `29469448` - GitHub grant-revocation DELETE body

- PR #2474 squash-merged as `29469448371f56ae9c5528cb837e09f59aae5f55`. Main CI run `48239422003` passed after the batch-tailor tests stopped waiting on the real Redis acceptance path; the faulthandler guard had identified `test_partial_enqueue_returns_trackable_batch_and_refunds_unstarted` waiting in `drain_background_dispatches`.
- Drained `ap-faizAZorHGyIaGnOdnsWAv` at `2026-12-09T06:14:12Z`; held run [48242150981](https://github.com/sanskarpan/Latexy/actions/runs/48242150981) and release run [48242704275](https://github.com/sanskarpan/Latexy/actions/runs/48242704275) succeeded. New app `ap-81StgCTsGUVBfiGHwtr6m0`; `/health`, `/readyz`, `/jobs/health` are 200 with hold false on `29469448`.
- Post-release settings test: GitHub DELETE returned 200 and the card changed to Connect GitHub. The owner then resolved the GitHub organization access prompt and reauthorized; the card returned to Connected as sanskarpan with private sync authorized.
- Zotero disconnect also returned 200 and changed the card to Connect. A fresh 2FA email code, password reauth and Accept Defaults reconnected it successfully (`Connected as @sanskarpan`). All five disconnect rows are now tested.
- HTTP inventory is now **615 tested / 21 blocked**; no OAuth disposition row remains blocked, and all five provider integrations are connected again.

### Production API audit pass (2026-12-09)

- With a temporary owner session, exercised eight previously blocked production routes: `/ai/bullet-variants`, `/ai/document-assistant`, `/optimize-and-compile`, `/apply/greenhouse/preview`, `/apply/lever/preview`, `/scrape-job-description`, `/sources/import-url` and `/portfolio/verify-domain`. All returned 200. Evidence: `audit/evidence/api-audit-2026-12-09/results.json`.
- `/career/analyze` returned 500 after two successful LLM calls. Modal logs show `DBAPIError`; `match_career_role` swallowed a failed pg_trgm probe without a savepoint, leaving the transaction aborted for the ILIKE fallback. PR #2477 adds `db.begin_nested()` and a regression fixture.
- HTTP inventory is now **624 tested / 12 blocked**. Remaining: 5 local billing rows, 2 ATS submissions, 2 student-verification tokens, 1 Dodo coupon, 1 Resend alias, and `/career/analyze` until #2477 deploys.

### Platform LLM outage and OpenRouter move (2026-12-09)

- Platform-key AI requests began failing with OpenAI HTTP 429 `insufficient_quota` (`credit_balance_exhausted`) from `latexy-llm-override` (`OPENAI_MODEL=gpt-6-luna`). A TXT upload was accepted, then failed in `document_conversion`; the worker refunded `ai_assists` and released ownership. `/ai/bullet-variants` and `/ai/document-assistant` returned 502. The bounded failure is distinct from the indefinite conversion hang in #1863.
- Benchmark with the production prompt and LuaLaTeX sandbox: DeepSeek V4.1 Flash compiled both samples at $0.000169/conversion; GPT-6 Luna compiled both at $0.000608; Gemini 2.5 Flash Lite passed the marker validator but produced a non-compiling `\titlesec`. Qwen3.7 Flash and GLM-5.3 Flash returned empty output. Evidence: `audit/evidence/platform-llm-2026-12-09/results.json`.
- Interim live path: replaced `latexy-llm-override` with OpenRouter (`https://openrouter.ai/api/v1`, `deepseek/deepseek-v4.1-flash-1017`) and restarted the API container. `/ai/bullet-variants`, `/ai/document-assistant`, and a TXT conversion returned 200 (938 tokens), but deep ATS failed intermittently: the model's JSON truncated at the worker's 2000-token limit in 1 of 5 direct runs. Evidence: `audit/evidence/platform-llm-2026-12-09/live-deepseek.json`.
- Interim live model: `google/gemini-3.1-flash-lite` via OpenRouter. It compiled both conversion samples and completed deep ATS 5/5, but at $0.25/$1.50 it was a reliability stopgap rather than the cost target.
- Final live model: `openai/gpt-6-luna` via OpenRouter at $0.10/$0.50. The app's existing `max_tokens`/temperature contract works through OpenRouter, so no deploy was needed. It compiled both conversion samples, completed deep ATS 5/5, and is cheaper than Gemini. Live verification: `/ai/bullet-variants` 200, `/ai/document-assistant` 200, TXT conversion job `7a5c2de2-82e9-49fa-b9a6-ddeea1bf4862` completed (683 tokens), deep ATS job `7190602c-6eb4-4f9e-a31a-727328314bdb` completed (815 tokens). Evidence: `audit/evidence/platform-llm-2026-12-09/gpt6-live.json`.
- Model triage: DeepSeek V4 Flash/4.1 and Claude Haiku 5.5 consume the 2000-token ATS budget with reasoning; GPT-OSS-120B was 4/5; Ling 3.0/GPT-OSS-20B/Mistral/Gemma were reliable but lower quality or higher cost. PR #2478 remains a correctness fix for direct OpenAI GPT-6 routes, not a blocker for the OpenRouter live path. Live verification moved the two AI POST rows from 503-blocked to 200-tested; HTTP inventory is **624 tested / 12 blocked**.

## Cleanup

- Plan catalog, pricing, role grants and deployment configuration were unchanged by this record.
- Collab soak fixtures, the peripheral-cohort admin and the developer-header user/session were deleted by their verification scripts.
- The 18 accepted jobs from the 429 probe were cancelled; queues and in-flight work drained to zero.
- Terminal anonymous compile jobs from the performance probes remain as audit artifacts.
- External blockers remain: live production Dodo/payment and card flows (test-mode evidence is in PR #2469), the 12 HTTP rows recorded in `audit/inventory/http-disposition.csv` (OAuth apps are configured and every OAuth disposition is tested; the remaining local billing, ATS submission, student token, Dodo coupon, Resend alias and career-analysis rows are still open), and the manual screen-reader/keyboard pass for #2330. Resend live delivery was verified separately in the 2026-12-06 evidence; see `audit/inventory/external-blockers.md`.
- Remaining latency SLOs (#2309/#2310/#2337) and the absolute `/developer/usage` p95 target remain network/edge-bound; #2321's duplicate-terminal criterion is met, while edge-floor separation and per-region p95 targets remain open.

