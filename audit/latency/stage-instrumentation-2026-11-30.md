# Compile stage instrumentation + finalization Stage A

**Issue:** #2337 — implement the first two Opus 5.5 latency decisions.
**Branch:** `perf/2337-instrumentation-finalize-a`
**Date:** 2026-11-30
**Environment:** local targeted suite + a new standalone Modal benchmark app.
**Production impact:** none. The production `latexy-backend` app was not deployed,
modified, or invoked. No migrations, billing, production DB, or production R2
credentials were used.

---

## 1. What changed

### 1.1 Per-compile stage spans (every compile job)

`backend/app/core/compile_spans.py` adds a bounded, thread-safe collector that
emits one `compile_job_spans` line at the terminal boundary, on success **and**
failure. It is deliberately independent of OpenTelemetry so it still works when
tracing is disabled in a Modal container.

| Span | Covers |
|---|---|
| `queue_wait` | API `meta.submitted_at` → worker task start |
| `worker_start` | process import → first task (cold-start proxy) |
| `worker_claim` | Redis admission/claim plus durable ownership check |
| `validation` | LaTeX structure validation |
| `source_prepare_stage` | settings, package/watermark injection, auto-fit, cache key |
| `cache_lookup` / `cache_coalesce_wait` | hit/miss and coalescing wait |
| `pdflatex_pass` / `bibtex_pass` | each pass, with `pass_number` and `returncode` |
| `pdftotext` | ATS extraction |
| `geometry` | Poppler geometry projection |
| `r2_put` | PDF, SyncTeX, geometry, manifest, compilation-PDF, DB marker PUTs |
| `r2_head` | every registration HEAD, with object kind and size |
| `finalize_db_connect` | DB connection acquisition, separate from query time |
| `finalize_query` | authorization / compilation-existence queries |
| `finalize_authority_lock_wait` | `JobFinalization ... FOR UPDATE` wait |
| `finalize_advisory_lock_wait` | `pg_advisory_xact_lock` registration locks |
| `finalize_manifest_commit` | manifest DB commit |
| `finalize_durable_commit` | final arbiter/Compilation commit |
| `finalize_storage_failure` | failure linearization commit |
| `finalization_total` | worker's whole `commit_latex_finalization` call |
| `terminal_publish` | `job.completed` / `job.failed` / `job.cancelled` publish |

Emitted context includes `queue_wait_seconds`, `cold_start_seconds`,
`pdflatex_passes`, `cache_hit`, `total_task_seconds` and
`submit_to_terminal_seconds` (queue wait + task wall time). The existing
`compile_task_timing` line is unchanged.

**Privacy contract:** only fixed span names and bounded scalar attributes are
accepted. Keys containing `user`, `email`, `token`, `secret`, `password`, `url`,
`source`, `prompt`, `device`, `resume`, `credential`, or `authorization` are
dropped, as are free-form strings. Tests assert resume source, presigned URLs,
and user identifiers cannot reach the span line.

### 1.2 Finalization Stage A (safe subset)

**Parallel pdftotext and publication.** `_persist_output_and_extract()` starts
pdftotext on a worker thread while the main thread runs `cache_compile_output`
(Redis + R2 PUTs + manifest registration). Both branches are joined before the
caller finalizes. A publication error still joins extraction before re-raising.

**Parallel geometry and binary PUTs.** `persist_render()` starts geometry
projection (`pdfinfo` + `pdftotext -bbox-layout`) concurrently with the PDF and
SyncTeX immutable PUTs. Both are joined before `bind_manifest`, so the manifest
never points at a partial object set. The PDF digest is computed before the PUTs
so geometry can run without waiting for the PDF ObjectRef.

**One redundant HEAD removed.** Manifest registration no longer HEADs the
manifest object it just created with a synchronous PUT. The manifest key is
unique per finalization and newly timestamped, and retention's existing
`ORPHAN_GRACE_SECONDS = 3600` sweep cannot delete an object that new. PDF,
SyncTeX, and geometry objects retain their HEAD checks under the same
advisory locks because cached binary objects can be older than the grace window.
`registration_object_checks()` makes this contract explicit and testable.

**No success-path sleep was found to remove.** The 0.5s sleeps in
`_extract_pdf_text` only run between *failed* pdftotext attempts; the success
path has no sleep. This is documented rather than changed.

**Rollback switch:** `LATEXY_FINALIZE_STAGE_A=0` restores the serial ordering.
No Modal/production configuration was changed in this work.

### 1.3 Invariants preserved

- `JobFinalization` arbiter → `Compilation` → `Resume` lock order untouched.
- Terminal publication still happens only after artifact upload and durable
  commit; duplicate terminal/refund/replay tests pass unchanged.
- Artifact-before-terminal is explicit: parallel branches are joined before
  `bind_manifest` / finalization.
- The manifest HEAD removal has an equivalent GC guarantee (1h grace for a
  freshly written manifest object) and keeps all binary HEADs.
- Stage A only overlaps independent work; it does not restructure transactions
  or advisory locks.
- Span emission can never change a compile outcome: emit is wrapped in a
  `try/except` in the task `finally`, and a collector failure is ignored.

---

## 2. Benchmark: Modal default vs explicit 1.0 CPU / 2048 MiB

### 2.1 Setup

- New standalone app: `backend/modal_latency_bench.py`
- Deployed app: `latexy-latency-bench-20261130`
  - https://modal.com/apps/sanskarpandey2004/main/deployed/latexy-latency-bench-20261130
- Benchmark run: https://modal.com/apps/sanskarpandey2004/main/ap-StRLGdJzS4mSlgmG16MIsW
- Image: Debian 3.12 + `texlive-latex-base/recommended/extra` + recommended fonts.
- Workloads:
  - `resume`: representative 1-page resume (fonts, hyperref, microtype, lists).
  - `ten_page`: 10-page technical document; benchmark confirms **10 rendered pages**.
- Passes: product-style first pass + rerun only when the log asks for it. Every
  sample took **2 passes**.
- Resource configurations:
  - `default`: no `cpu`/`memory` argument (Modal default request).
  - `explicit`: `cpu=1.0`, `memory=2048`.
- Evicted-cache samples call `POSIX_FADV_DONTNEED` on TeX/font files before the
  first pass to approximate a cold page cache. They are reported separately.
- **Honest sample sizes:** `n=1` for each evicted-cache cell; `n=5` warm runs
  per config/case. A p95 with n=5 is a nearest-order statistic, not a
  high-confidence tail estimate.

### 2.2 Results (wall seconds, submit-independent)

| Config | Case | n | p50 | p95 | Passes | Pages |
|---|---|---:|---:|---:|---|---:|
| default, evicted cache | resume | 1 | 0.902 | 0.902 | 2 | 1 |
| default, warm | resume | 5 | **0.857** | 0.871 | 2 | 1 |
| explicit 1.0/2048, evicted cache | resume | 1 | 0.803 | 0.803 | 2 | 1 |
| explicit 1.0/2048, warm | resume | 5 | **0.783** | 0.788 | 2 | 1 |
| default, evicted cache | ten_page | 1 | 0.898 | 0.898 | 2 | 10 |
| default, warm | ten_page | 5 | **0.859** | 0.869 | 2 | 10 |
| explicit 1.0/2048, evicted cache | ten_page | 1 | 0.781 | 0.781 | 2 | 10 |
| explicit 1.0/2048, warm | ten_page | 5 | **0.781** | 0.793 | 2 | 10 |

Warm p50 change from default to explicit: **-8.6%** (resume) and **-9.1%**
(ten-page). With n=5 this is a directional observation, not a proven effect.

### 2.3 cgroup CPU evidence

`cpu.stat` was not readable in the Modal sandbox: both
`/sys/fs/cgroup/cpu.stat` and `/sys/fs/cgroup/cpu/cpu.stat` produced empty
counters. The benchmark records `cpu_stat_available=false` and reports
`nr_throttled` / `throttled_usec` as `n/a` instead of claiming zeros. Therefore
this run **cannot** confirm or refute CPU throttling as the cause of the
production 1.2–21.1s pdflatex spread. That remains a blocker for the Opus
decision-2 proof metric.

### 2.4 Before/after configuration table

| Item | Before | After (proposed, not production-deployed) |
|---|---|---|
| Modal compile resources | no explicit `cpu`/`memory` in `run_latex_task`; Modal default request | Benchmark compares explicit `cpu=1.0`, `memory=2048` |
| Production warm 1-page pdflatex p50 (2026-11-27) | 9.16 s | Benchmark warm p50 0.78–0.86 s under a new, warm image |
| Production warm 1-page server total p50 | 20.73 s | Not re-measured end-to-end; no production/staging deploy |
| Production finalize/upload p50 | 6.7 s | Not re-measured end-to-end; overlap is proven by unit tests only |
| Finalization ordering | pdftotext then uploads; geometry after binary PUTs | pdftotext ∥ uploads; geometry ∥ binary PUTs, joined before manifest |
| Registration HEADs | manifest + all binary objects | binary objects only (manifest HEAD removed with 1h GC grace) |
| Rollback | — | `LATEXY_FINALIZE_STAGE_A=0` restores serial ordering |

The benchmark is **not** a 9.2s → 3s proof. Its image is warm, has no concurrent
compile load, and cgroup counters are unavailable. It does show that the
resource argument alone is not demonstrated by a quiet single-container run; the
production spread needs concurrent-load and cold-acquisition measurement.

### 2.5 Raw evidence

- Parsed samples: `audit/latency/modal-bench-2026-11-30.json`
- Local run log: `audit/latency/modal-bench-run.log` (not committed; contains CLI
  build output)
- Deploy log: `audit/latency/modal-bench-deploy.log` (not committed)

---

## 3. Tests run

Targeted suite (Postgres on `localhost:5435`, Redis on `localhost:6380`):

```text
234 tests, 0 failures, 0 errors, 4 skipped, 37.7s
```

Files:

- `test/test_compile_spans.py` (new: emission on success/failure, privacy,
  thread propagation, formatter)
- `test/test_finalization_stage_a.py` (new: overlap, rollback flag, failure
  join, geometry/PUT overlap, manifest HEAD contract)
- `test/test_modal_latency_bench.py` (new: app-name guard, cpu.stat parser,
  percentile math, source fixtures)
- `test/test_render_storage_latency.py`
- `test/test_render_artifacts.py`
- `test/test_finalization_arbiter.py`
- `test/test_finalization_terminal_replay.py`
- `test/test_worker_typed_finalization.py`
- `test/test_job_timing_instrumentation.py`
- `test/test_engine_observability.py`
- `test/test_latex_worker.py`
- `test/test_latex_worker_convergence_terminal.py`
- `test/test_render_passes.py`
- `test/test_compile_quota_refunds.py`

Lint:

```text
ruff check <all changed files>  → All checks passed!
```

The skipped tests are environment-gated (no local `pdflatex` / optional
integration fixtures), not failures.

Environment note: a broader Windows run also hits pre-existing, platform-only
failures in `test_deploy_manifests.py` (requires `bash`) and
`test_renderer_callsites.py` (VM `\workspace\...` path confinement differs on
Windows). The same renderer-callsite failures reproduce on the clean main
checkout, so they are not caused by this branch. CI runs on Linux.

---

## 4. Risks and rollback

| Risk | Mitigation |
|---|---|
| Span logging adds per-compile overhead | Bounded to 64 spans, 8 scalar attributes each, one log line at terminal; no per-line Redis/OTel work |
| A span attribute leaks content | Fixed names + scalar allowlist + forbidden-key filter; privacy tests |
| Parallel extraction races artifact finalization | Both branches joined before the caller finalizes; publication error joins extraction before raising |
| Geometry sees a partial PDF upload | Geometry reads the local validated PDF, not the object store; PUTs and geometry are joined before manifest binding |
| Manifest HEAD removal points at a missing object | Manifest object is freshly PUT with a synchronous success; 1h GC grace protects it; binary HEADs and advisory locks retained |
| Stage A changes behavior unexpectedly | `LATEXY_FINALIZE_STAGE_A=0` restores serial order without a code rollback |
| Duplicate terminal/refund regression | Existing arbiter/replay/refund tests pass; no transaction or lock-order change |

Production rollback for the code itself is a normal revert of this branch. No
production resource/config was deployed.

---

## 5. Blockers / not measured

1. **cgroup `cpu.stat` is unavailable in the Modal sandbox.** `usage_usec`,
   `nr_throttled`, and `throttled_usec` were recorded as unavailable, not zero.
   This blocks the Opus decision-2 proof metric ("`nr_throttled` ≈ 0").
2. **No end-to-end finalization benchmark.** Deploying a staging copy of the
   production backend is outside the approved scope (only the new benchmark app
   was deployed), so the 6.7s → 2.5–3s finalization estimate is not re-measured.
   Unit tests prove overlap and ordering, not production wall time.
3. **Cold acquisition is not benchmarked.** The standalone app does not model
   Modal spawn queueing or container acquisition; production `accepted_at →
   started_at` remains the only evidence for that stage.
4. **Warm-image benchmark is not a production reproduction.** Production
   pdflatex p50 was 9.16s; this benchmark's warm p50 is sub-second. That gap is
   itself evidence that page cache/contention, not the decorator resource value
   alone, needs measurement under concurrent load.

---

## 6. Evidence links

- Issue: #2337
- Benchmark app: https://modal.com/apps/sanskarpandey2004/main/deployed/latexy-latency-bench-20261130
- Benchmark run: https://modal.com/apps/sanskarpandey2004/main/ap-StRLGdJzS4mSlgmG16MIsW
- Prior production baseline: `audit/latency/compile-stages.md`
- Architecture decisions: `audit/architecture/latency-advisor-opus.md`
