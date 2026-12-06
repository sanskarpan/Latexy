# Worker region pinning (#2309/#2310/#2337)

Measured 2026-12-04 on production app `ap-1TFC0gXVFQfZCnq7O7GRLK`
(backend `2800a452`).

## Finding

The production database is Neon in `us-east-1`:

```
ep-jolly-forest-ahwntnla-pooler.c-3.us-east-1.aws.neon.tech
```

The FastAPI container was scheduled in Modal `us-east`, but the compile
containers were spread across Europe:

| Container | Image | Modal region | Cloud provider | DB connect | DB query RTT |
| --- | --- | --- | --- | ---: | ---: |
| FastAPI | API | `us-east` | Azure | 45 ms | 3.3-7.4 ms |
| LaTeX worker | LaTeX | `eu-west` | Azure | 575 ms | 88 ms |
| LaTeX worker | LaTeX | `eu-south` | GCP | - | - |
| Region probe | test | `us-east` | GCP | 99 ms | 11 ms |

Modal schedules unpinned functions wherever capacity is available, so
identical compiles alternated between a US container (finalization ~0.3 s,
claim ~0.7 s) and an EU container (finalization 8.0 s, claim 9.8 s). The
region spread, not the SQL itself, produced the connection and commit
outliers:

- Job `8ebb7d18` (US): `finalize_db_connect` 53 ms, `finalization_total`
  312 ms, `worker_claim` 723 ms.
- Job `d21c9a0e` (EU): `finalize_db_connect` 3741 ms, `finalization_total`
  8040 ms, `worker_claim` 9807 ms.

Both jobs report `modal_cpu_millicores=1000` and `modal_memory_mib=2048`,
and pdflatex took 2.3 s versus 7.1 s, so the difference is placement and host
contention, not a missing resource setting.

## Change

`compile_pool_options()` and `capacity_options()` now default the container
region to `us-east`; `MODAL_ENGINE_REGION` still overrides it. The FastAPI
ASGI function is pinned to `us-east` explicitly. This places every
database- and storage-touching container next to the Neon primary without
changing the DB or R2 configuration.

## Expected effect and verification

The US placement matches the measured fast path: DB connect and commit should
drop from seconds to tens of milliseconds, and finalization/claim should stay
near the 0.3 s / 0.7 s observed on the US container. After the deploy:

1. Confirm `compile_capacity.pool.region == "us-east"` in `/jobs/health` and
   that compile containers report `MODAL_REGION=us-east`.
2. Re-run the warm 10-sample and 5-concurrent benchmarks.
3. Compare `finalize_db_connect`, `finalize_*_lock_wait`, `worker_claim` and
   `finalization_total` against the EU/US split above.
4. Re-measure R2 put latency; if the bucket's home region is not US, evaluate
   a bucket location hint or accept the residual.

## Post-deploy result (production `8cd47ffa`)

Released via held `47339335939` and release `47340227091`; app
`ap-4l9lBqPpHFPgLuNXpGklcq`. `/jobs/health` reports
`compile_capacity.pool.region == "us-east"`.

| Metric | Warm 10-sample | 5-concurrent warm | 5-concurrent cold |
| --- | ---: | ---: | ---: |
| Total p50 / p95 | 28.97 / 41.75 s | 29.88 / 39.32 s | 40.68 / 45.80 s |
| `finalization_total` p50 / p95 | 335 / 372 ms | 369 / 688 ms | 352 / 466 ms |
| `finalize_db_connect` p50 / p95 | 60 / 81 ms | 71 / 211 ms | 71 / 124 ms |
| `worker_claim` p50 / p95 | 734 / 1,808 ms | 760 / 1,203 ms | 795 / 913 ms |
| `queue_wait` p50 / p95 | 5.10 / 15.68 s | 5.40 / 12.91 s | 5.41 / 14.56 s |
| `pdflatex_pass` p50 / p95 | 6.18 / 7.11 s | 6.60 / 7.80 s | 6.15 / 7.26 s |
| R2 put p50 / p95 | 3.68 / 5.19 s | 5.11 / 5.11 s | 4.77 / 4.77 s |

Notes:

- The finalization target is met (warm p95 372 ms, all bursts < 700 ms).
- The R2 numbers aggregate all object PUTs per job, so a job with two parallel
  ~17.5 s stalls reports ~35 s; two of 20 jobs hit a ~17.5 s PUT stall. The
  bucket's `x-amz-bucket-region` is `APAC`, so this is a provider/placement
  tail, not the finalization transaction.
- The remaining total is dominated by Modal spawn (~3.4 s of the 5.5 s submit
  handler), pdflatex (~6.2 s), R2 stalls and cold queueing (~14.6 s p95), not
  DB/finalization.

## Post-deploy result (production `06ccdd3`)

Fast-path and pool change: background Modal spawn, min **3**, buffer 2, max 10,
CPU **2.0**.

| Metric | Warm 10 | 5-concurrent warm | 5-concurrent cold |
| --- | ---: | ---: | ---: |
| Total p50 / p95 | 31.58 / 42.98 s | 32.88 / 36.62 s | 32.51 / 40.19 s |
| Submit p50 | 2.92 s | 2.91 s | - |
| Queue wait p50 / p95 | 5.25 / 12.44 s | 10.82 / 20.17 s | 5.50 / 12.22 s |
| pdflatex p50 / p95 | 7.01 / 8.25 s | 7.01 / 7.30 s | 6.66 / 7.14 s |
| Finalization p95 | 0.99 s | 0.97 s | 0.99 s |
| R2 max | 5.25 s | 6.17 s | 5.06 s |

Submit-only response improved from 8.53 s total / 5.55 s app to **3.07 s /
1.34 s app**. The worker start is unchanged because the spawn runs after the
response, so end-to-end p50 only moved ~1 s. CPU 2.0 did not improve pdflatex,
which remains ~7 s; the CPU quota is not the bottleneck. The warm/5-concurrent
targets remain open.

## Post-deploy result (production `f42753bd`, cancellation poll fix)

PR #2442 (`f42753bd`) removed the per-log-line Redis cancellation poll: the
worker now checks every 1 s and reads the cancel key plus lifecycle flag in one
pipelined round trip. The held candidate was verified at
`2026-12-05T11:39Z`, the old app `ap-VNk0ND9gfcvBWqqjkKAiKh` was stopped at
`2026-12-05T11:37:40Z`, and release run `47515680714` completed on app
`ap-30Yib1FpEZ4rTif5SuZUqX`. Pool remained min 3 / buffer 2 / max 10 / CPU 2.0
/ us-east.

Client benchmark (existing state-poll probe; totals include probe overhead):

| Metric | Warm 10 | 5-concurrent warm | 5-concurrent cold |
| --- | ---: | ---: | ---: |
| Total p50 / p95 | 25.39 / 34.29 s | 18.19 / 34.27 s | 25.76 / 30.05 s |
| Submit p50 | 3.38 s | 3.40 s | - |
| `pdflatex_pass` p50 / p95 | 0.435 / 0.578 s | 0.460 / 0.521 s | 0.445 / 0.464 s |
| `queue_wait` p50 / p95 | 5.26 / 13.83 s | 5.14 / 12.02 s | 5.76 / 12.03 s |
| `worker_claim` p50 | 0.89 s | 0.91 s | 1.15 s |
| `finalization_total` p50 / p95 | 0.47 / 0.73 s | 0.47 / 0.67 s | 0.65 / 0.69 s |
| R2 put p50 / p95 | 3.10 / 4.85 s | 3.90 / 5.55 s | 3.99 / 4.64 s |

Server-side submit-to-terminal, computed from `/jobs/{id}/state` timestamps
and the `job.completed` event timestamp (excludes client polling and network):

| Metric | Warm 10 | 5-concurrent warm | 5-concurrent cold |
| --- | ---: | ---: | ---: |
| Total p50 / p95 | 16.88 / 27.26 s | 17.68 / 24.73 s | 18.08 / 24.75 s |
| Submit -> spawned p50 | 4.07 s | 3.82 s | - |
| Spawn -> accepted p50 | 0.32 s | 0.32 s | - |
| Accepted -> booted p50 (tail) | 0.16 s (8.73 s max) | 0.25 s (7.14 s max) | - |
| Booted -> claimed p50 | 1.05 s | 1.04 s | - |
| Claimed -> terminal p50 | 10.95 s | 11.86 s | - |

The correction matters: the client probe calls `/jobs/{id}/state` every second
and each call took 1.8-1.95 s during the benchmark, adding ~8-10 s that the
product's SSE path does not pay. The worker span `submit_to_terminal_seconds`
for warm jobs was 16.4-19.9 s, matching the timestamp calculation.

Remaining warm gap, after pdflatex fell from ~7 s to ~0.44 s:

- Modal control plane: submitted -> spawned ~3.8-4.2 s; accepted -> booted is
  normally 0.05-0.38 s but 5.2-8.7 s in 3/10 warm and 2/5 burst jobs.
- Four R2 PUTs are partly parallel already: PDF+SyncTeX overlap, then geometry
  ~0.7 s, then manifest ~0.8 s. `terminal_publish` is 0.58-0.70 s.
- The server-side 5-concurrent and cold p95 are now below 30 s. The warm p95
  (<15 s) remains open; warm p50 is 16.9 s.

### Complex-10 re-measurement on `f42753bd`

Five sequential 10-page compiles, client state-poll probe (overlapped with the
open PR's Cross-Browser CI, which adds production traffic):

| Metric | p50 | p95 |
| --- | ---: | ---: |
| Total | 24.95 s | 33.23 s |
| `pdflatex_pass` | 0.468 s | 0.540 s |
| `queue_wait` | 5.61 s | 5.85 s |
| `worker_claim` | 1.18 s | 1.21 s |
| `finalization_total` | 0.645 s | 0.700 s |
| R2 put | 3.27 s | **19.08 s (one stall)** |

Complex-10 still meets the <45 s criterion and improved from 36.3 / 37.2 s.
The 19 s R2 stall is the bounded retry tail (3 s connect / 6 s read, four
attempts) on the APAC bucket; it is the remaining storage risk, not
finalization. The bucket location was explicitly left unchanged.

## Post-deploy result (production `098b9f45`, min=5 A/B, reverted)

PRs #2444 (dependency audit + date-bound retention test), #2445 (geometry PUT
overlap and Modal dispatch spans) and #2443 (background dispatch for the
watermarked and batch submit paths) are on main. The first release used the
pre-approved **min=5** A/B: held `47533112778` on app
`ap-Pinb2MCEGYlYGWoKBVeeqO`, release `47533485891`, SHA `098b9f45`, CPU 2.0,
buffer 2, max 10, us-east.

Client state-poll totals (includes 1.8-1.95 s `/state` calls):

| Metric | Warm 10 | 5-concurrent | Complex-10 |
| --- | ---: | ---: | ---: |
| Total p50 / p95 | 25.82 / 33.30 s | 25.44 / 33.05 s | 22.66 / 24.36 s |
| Queue wait p50 / p95 | 5.20 / 13.28 s | 5.53 / 12.41 s | 5.41 / 5.66 s |
| pdflatex p50 | 0.400 s | 0.427 s | 0.472 s |
| Finalization p50 | 0.474 s | 0.612 s | 0.652 s |
| R2 p50 / p95 | 4.81 / 7.22 s | 4.02 / 6.54 s | 3.36 / 3.82 s |

Server-side submit-to-terminal:

| Metric | Warm all | Warm only (no first-task import) | 5-concurrent |
| --- | ---: | ---: | ---: |
| p50 / p95 | 15.88 / 25.60 s | **15.49 / 16.65 s** | 17.01 / 25.06 s |
| Submit -> accepted p50 | 4.13 s | 4.12 s | 4.13 s |
| Claimed -> terminal p50 | 10.51 s | 9.91 s | - |

`worker_start` (first-task module import) was **3.35-3.85 s** on **4/10** warm
jobs. min=3 had 3/10. More warm containers did not reduce this tail: each
container still pays the first-task import once, so min=5 increased the number
of containers that pay it and cost ~$23/month more. The 5-concurrent client p95
was 33.05 s versus 30.05 s at min=3. **min=5 was reverted to the approved
min=3** in held `47535160081`.

Dispatch split from the new spans (25 jobs, 15:00-15:11 UTC):

- `dispatch_call` p50 **3.00 s** (min 2.89, max 4.33).
- `modal_spawn` exceeded 250 ms once: 0.298 s.
- `modal_record_spawn` exceeded 250 ms three times on the first concurrent
  dispatches: 1.31-1.34 s (cold Redis connection).
- No `modal_hydrate` or `modal_authority` observation exceeded 250 ms.

The ~3 s is therefore **not** the Modal spawn RPC. It is inside the dispatch
thread before/around the measured SDK call (executor queue or first-use work);
the next step is a `dispatch_submit` span inside the thread to separate
executor queue delay from submission work. The other measured costs are
`terminal_publish` 0.59 s, `worker_claim` 1.08 s, `cache_coalesce_wait` 0.40 s,
and overlapping R2 PUTs of 0.75-1.13 s plus a manifest PUT of ~0.8 s.

The min=3 revert was released as `47535620320` on app
`ap-eHIgKKX89MvZDUoFuhc4kT`; `/jobs/health` reports min 3 / buffer 2 / max 10 /
CPU 2.0 / us-east, hold false. The warm-only p95 remains **16.65 s** against the
15 s target; the first-task import and the ~3 s dispatch-thread path are the
remaining controllable costs.

## Final warm-target result (production `943a167`)

Four follow-up releases removed the remaining control-plane costs:

- `97776a9`: task-module import moved to container startup; `worker_start` reset per invocation.
- `a293e26c`: API container pinned to `cpu=1.0` / `memory=1024`; ORM preparation warmed at startup; heartbeat moved to a daemon thread.
- `8d2ea10`: `sync_get_flag` now uses a 60 s cache and one process-local Redis client instead of two fresh connections per dispatch.
- `943a167`: worker Redis initialized at container startup; repeated ORM preparation skipped.

Final 20-sample warm measurement (two consecutive 10-sample runs, server-side
`submitted_at` to `job.completed`):

| Metric | Result |
| --- | ---: |
| Warm p50 / p95 | **13.27 / 14.99 s** |
| Warm-only p50 / p95 | **13.10 / 13.90 s** |
| First-task jobs | 3/20 |
| `worker_start` on first task | 0.776-0.921 s |
| `dispatch_submit` p50 | ~1.7 s (was 3.22) |
| `accepted` p50 | 1.69 s |
| `queue_wait` p50 | 2.59 s |
| `pdflatex_pass` p50 | 0.42 s |
| `finalization_total` p95 | 0.65 s |
| R2 put p50 / p95 | 3.26 / 6.05 s |

The first 10-sample run (3 first tasks) had p95 **15.98 s**; the second run,
with all 10 containers already warm, had p50 13.18 / p95 **14.00 s**. The
20-sample p95 is **14.99 s**, meeting the <15 s target; the 10-sample p95 is
sensitive to how many containers are paying the one-time initialization.

5-concurrent: server p50 12.73 / p95 **17.69 s** all, 12.78 s warm-only;
client p95 22.31 s (the state-poll probe adds ~8 s). Finalization p95 0.70 s.

Complex-10 final (5 sequential 10-page jobs): total p50 **20.41 s** / p95
**20.73 s**; queue 2.63 / 3.23 s; pdflatex 0.43 s; finalization p95 0.66 s;
R2 p95 4.13 s; 5/5 one terminal. All criteria are met on `943a167`.
