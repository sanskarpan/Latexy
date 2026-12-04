# Edge floor vs application time (#2321)

The API now returns `Server-Timing: app;dur=<milliseconds>` on HTTP responses.
`app;dur` starts when the request reaches the FastAPI container and stops when
the response starts. It excludes:

- client → Vercel/Modal edge network time,
- Modal edge → container scheduling,
- response body transfer time.

## Measurement

For each probe region, issue repeated keep-alive requests to `/health`,
`/readyz` and `/jobs/health`, and record:

1. client TTFB (`time_starttransfer`),
2. the `app;dur` value from `Server-Timing`,
3. the difference: `edge_floor_ms = TTFB_ms - app_dur_ms`.

Report p50/p95 for both values and the edge floor. Compile endpoints are
excluded from the handler SLO because they enqueue work rather than render it.

## Measured results (production `8cd47ffa`, 2026-12-04)

IST keep-alive, six requests per endpoint; first request is a fresh TLS
connection, the rest reuse it:

| Endpoint | Warm TTFB | App `app;dur` | Edge floor | Fresh TTFB |
| --- | ---: | ---: | ---: | ---: |
| `/health` | 831-845 ms | 545-557 ms | 285-291 ms | 1,982 ms |
| `/readyz` | 813-818 ms | 520-523 ms | 290 ms | 1,391 ms |
| `/developer/usage` (401) | 497 ms | 220 ms | 275 ms | 1,014 ms |
| `/jobs/health` | 4.53 s | 4.23 s | 292 ms | 5.05 s |

Fresh connections add ~0.8-0.9 s of TLS/edge setup. The warm edge floor is
~0.29 s; the application cost is the difference. `/jobs/health` is dominated by
its own diagnostic work (Celery ping plus DB/Redis snapshots), not the edge.

## Targets

These are the operator targets after the `Server-Timing` release:

| Region / path | Metric | Target | Measured |
| --- | --- | ---: | ---: |
| IST, user reads (`/developer/usage`) | app p95 | < 500 ms | 220 ms |
| IST, liveness (`/health`, `/readyz`) | app p95 | < 750 ms | 557 ms |
| IST, diagnostics (`/jobs/health`) | app p95 | < 5 s | 4.23 s |
| IST, warm keep-alive | TTFB p95 | < 1.2 s | 845 ms |
| IST, fresh connection | TTFB p95 | < 2.5 s | ~2.0 s |
| us-east client | app p95 | < 500 ms | not separately probed |
| us-east client | TTFB p95 | < 1.5 s | not separately probed |

The absolute p95 target for `/developer/usage` is network-bound; the
incremental handler target is the `app;dur` p95 above. A us-east client probe
is still required to complete the per-region comparison.
