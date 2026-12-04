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

## Initial targets

These are operator targets, measured after the `Server-Timing` release:

| Probe region | Client TTFB p95 | App handler p95 |
| --- | ---: | ---: |
| IST (client) | < 2500 ms | < 500 ms |
| us-east (client) | < 1500 ms | < 500 ms |

The absolute p95 target for `/developer/usage` remains network-bound; the
incremental handler target is the `app;dur` p95 above.

## Current evidence

- IST `/developer/usage` was ~1.9 s cold and ~0.8 s warm; `/health` p95 was
  ~1.54 s on the same keep-alive path, leaving ~0.49 s incremental handler cost.
- The `Server-Timing` header is the authoritative post-release split.
