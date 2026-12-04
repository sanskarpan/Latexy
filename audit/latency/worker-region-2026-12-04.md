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
