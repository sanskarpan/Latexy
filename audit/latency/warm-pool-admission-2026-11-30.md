# Compile warm pool + admission control

**Issue:** #2337 — Opus decision 4 (warm pool paired with admission).
**Branch:** `perf/2337-warm-pool-admission`
**Date:** 2026-11-30
**Production impact:** none. No production Modal app, database, R2 bucket,
billing configuration or traffic rule was changed. No secrets or customer data
were used.

---

## 1. Warm pool contract

`backend/modal_app.py` now expands `compile_pool_options()` for
`run_latex_task`. The same non-secret snapshot is baked into the API and LaTeX
images, and rebound by the deployment-hold secret, so admission reads the exact
ceiling the worker decorator received. The FastAPI service keeps its own
literal `min_containers=1`; compile settings cannot warm API containers.

| Setting | Default | Bounds |
|---|---:|---|
| `MODAL_LATEX_MIN_CONTAINERS` | 2 | 0–20 |
| `MODAL_LATEX_BUFFER_CONTAINERS` | 2 | 0–20 |
| `MODAL_LATEX_MAX_CONTAINERS` | 10 | 1–50 |
| `MODAL_LATEX_SCALEDOWN_SECONDS` | 120 | 2–1200 |
| `MODAL_LATEX_CPU` | unset (Modal default) | 0.25–16, finite |
| `MODAL_ENGINE_REGION` | unset | `xx` / `xx-region` / `xx-region-zone` |

Validation rejects negative values, a ceiling below the warm minimum, a
warm-plus-buffer total above the ceiling, non-finite CPU, and unsafe region
strings. `min + buffer <= max` is enforced because Modal cannot keep more
containers warm than the hard ceiling permits.

The idle-cost implication was not re-measured at `cpu=1.0`; the audit already
flags that the earlier `$0.75/mo` figure assumed a 0.125-core container. The
defaults here are the Opus recommendation, not a production deploy.

## 2. Admission behavior

`backend/app/services/compile_admission.py` keeps two bounded Redis sorted sets:

- `latexy:compile:admission:queue` — accepted jobs that have not started.
- `latexy:compile:admission:active` — started jobs that have not released.

The accepted ceiling is `max_containers + COMPILE_ADMISSION_MAX_QUEUE_DEPTH`.
With the defaults that is `10 + 8 = 18` outstanding compile jobs.

| Setting | Default | Meaning |
|---|---:|---|
| `COMPILE_ADMISSION_ENABLED` | true | Kill switch |
| `COMPILE_ADMISSION_MAX_QUEUE_DEPTH` | 8 | Waiting backlog bound |
| `COMPILE_ADMISSION_RETRY_AFTER_SECONDS` | 10 | `Retry-After` |
| `COMPILE_ADMISSION_RESERVATION_TTL_SECONDS` | 1800 | Abandoned-entry TTL |

An admitted submit returns `queue_position`, `queue_depth` and `in_flight`.
`POST /jobs/submit`, `POST /jobs/compile-watermarked` and
`POST /api/v1/compile` reserve before dispatch. Over the ceiling they return a
typed `429` with `code=compile_capacity_exceeded` and `Retry-After`.
Rejections happen before quota consumption (watermarked and developer API) or
are refunded with their pre-dispatch rows deleted (`/jobs/submit`), so a full
pool does not consume an allowance.

Reservations are idempotent per job id. A duplicate worker delivery cannot move
another job's slot, and only the winning lifecycle owner marks a job in-flight.
Release is idempotent and only affects advisory backpressure; it never changes
the `JobFinalization` arbiter, refund receipts, lock order or terminal events.
Redis errors fail open for admission because the lifecycle path already fails
closed; a lost reservation is pruned by its TTL.

Cache hits do not reserve a slot and never spawn a worker.

## 3. Idempotent resubmits

`POST /jobs/submit` and `POST /api/v1/compile` accept an optional
`Idempotency-Key` (1–128 characters of letters, digits, dot, colon, underscore
or hyphen). The claim is scoped to the authenticated user (or anonymous
device/IP) and compared with a hash of the request body.

- First request: claims the key, charges once, dispatches once.
- Same body + same key: returns the original job id with no charge and no
  dispatch, including while the first request is still in flight.
- Different body + same key: typed `409 idempotency_key_reused`.
- Pre-dispatch failure: releases the claim so a genuine retry can proceed.
- Ambiguous/accepted dispatch: retains the claim so a retry cannot duplicate
  the job.

Claims are held for 60 seconds while in progress and 24 hours after acceptance
(`JOB_IDEMPOTENCY_CLAIM_TTL_SECONDS` / `JOB_IDEMPOTENCY_RESULT_TTL_SECONDS`).
Only job id, body hash and the already-public response fields are stored.

## 4. Health and metrics

`GET /jobs/health` now includes `compile_capacity`:

- `queue_depth`, `in_flight`, `spawn_backlog` (waiting jobs with no free slot
  within `max_containers`);
- `oldest_queue_wait_seconds`, `acquisitions.warm`, `acquisitions.cold`;
- `max_queue_depth`, `max_in_flight`, `max_pending`, `retry_after_seconds`;
- the effective `pool` values.

Warm/cold is the observable proxy available inside a worker: the first task in
a process/container is `cold`, every later task is `warm`. It is not a Modal
scheduler trace.

Prometheus additions use fixed labels only:
`latexy_compile_admission_decisions_total{decision}`,
`latexy_compile_admission_queue_depth`,
`latexy_compile_admission_in_flight`,
`latexy_compile_admission_spawn_backlog`,
`latexy_compile_admission_queue_wait_seconds`, and
`latexy_compile_acquisitions_total{kind}`. No job, user, document, source,
provider or credential value is a label or log field.

## 5. Invariants preserved

- No change to `JobFinalization`, `FOR UPDATE`, advisory locks, refund once or
  terminal publication ordering.
- Duplicate worker delivery still cannot publish a second terminal event; the
  existing replay/arbiter tests pass.
- Admission is advisory and cannot turn a successful compile into a failure.
- Cache hits avoid both the admission slot and the spawn.
- An accepted job is released exactly once from the advisory registry; a
  duplicate release is a no-op.

## 6. Tests

New targeted coverage:

- `backend/test/test_engine_capacity.py`: compile pool defaults, overrides,
  API/compile separation, invalid values, decorator expansion.
- `backend/test/test_compile_admission.py`: boundary admission, queue position,
  typed 429, idempotent reserve/start/release, cache-hit bypass, duplicate
  worker dispatch with no terminal publish, idempotency replay/conflict,
  public API replay, health payload and acquisition counters.

Regression suites also run: jobs, queue snapshots, job lifecycle, finalization
arbiter/replay, typed finalization, compile spans, latex worker, Modal
deployment parity/hold, compile quota refunds and compile latency attribution.

Lint: `ruff check` on every changed file.

## 7. Limits / blockers

1. **No staging Modal deploy.** The production `latexy-backend` app was not
   deployed; a staging copy is outside the approved scope. Decorator values and
   admission behavior are proven by unit/static tests, not by a live Modal
   scheduler run.
2. **No burst benchmark.** Cold/warm acquisition counts and spawn backlog are
   now emitted, but the audit's 5-concurrent and cold-start gates still need a
   deployed staging pool and n≥30 bursts.
3. **Warm/cold is a proxy.** Modal does not expose a per-task "cold acquisition"
   flag to the application; first-task-in-process is the honest observable.
4. **Idle cost at explicit CPU remains unmeasured.** Defaults follow the Opus
   recommendation; recompute cost before enabling `MODAL_LATEX_CPU=1.0`.
