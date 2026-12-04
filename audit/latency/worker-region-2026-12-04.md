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
