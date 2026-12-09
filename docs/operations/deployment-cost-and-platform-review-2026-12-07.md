# Deployment platform and cost review — Modal vs. alternatives

**Date:** 2026-12-07
**Scope:** production compute for the Latexy backend (FastAPI API, compile workers,
LLM/ATS/orchestrator workers, scheduled maintenance) plus the surrounding stack
(Neon Postgres, Upstash Redis, MinIO storage, Vercel frontend).
**Status:** research + recommendation. No production configuration was changed by this review.

---

## 1. Executive summary

1. **Modal is not expensive for this workload — the current configuration is.**
   Measured `modal billing` data shows a **$1.27/day (~$38/mo) baseline** for the
   entire production app through November, and **$0.735/hour (~$17.6/day, ~$530/mo)**
   after the compile warm pool was raised to `min_containers=3` with `cpu=2`.

2. **The cost is idle capacity, not workloads.** Production work is ~0.8 s per
   compiled PDF. At current prices that is **~$0.000012 per compile** — one million
   compiles would cost about **$12** of CPU. Nothing in the workload explains $530/mo.

3. **Pinning 24/7 warm containers on Modal is the worst of both pricing models.**
   Modal CPU is `$0.0473/core-hour` ≈ **$34.50 per core-month**, against roughly
   `$12–24` for a dedicated cloud vCPU. You pay the serverless premium and receive
   none of the serverless benefit, because the containers never scale to zero.

4. **At every realistic traffic level tested, a properly tuned Modal stays at or
   below the cost of an always-on VPS** — because compute is genuinely tiny and
   scales to zero. A VPS becomes cheaper only when sustained utilisation is high.

5. **Recommendation: do not migrate now.** Cut the config (≈90% saving, reversible,
   same day), add spend guardrails, enable memory snapshots, and revisit a hybrid
   "flat-rate VM for always-on + Modal for burst" *after* launch. Migrating the
   platform during final launch acceptance swaps a config problem for an
   availability problem.

6. **The real launch-blocking hosting cost is Vercel, not Modal.** Vercel Hobby is
   over its Fluid CPU allowance (4h 1m / 4h). That needs a decision this month
   (Pro at $20/mo, or move the frontend onto the same VM, where the repo already
   ships a production compose file).

---

## 2. What was measured

Source: `modal billing summary` / `modal billing report` on the production
workspace, plus `modal container list` and `Function.get_current_stats()`.
All figures are actual billed amounts, not estimates.

### 2.1 Month to date and previous month

| Period | Metered | Credits | Billed |
|---|---|---|---|
| This month (Dec 1–7) | $48.60 | −$30.00 | **$18.22** |
| Last month (Nov) | $41.57 | −$30.00 | **$10.27** |

The metered figure is deceptively low because the expensive configuration only
started in the last few days. The run-rate is what matters.

### 2.2 Daily spend, last 30 days

| Date | Total | Note |
|---|---|---|
| Nov 8–18 | $1.36–1.44/day | steady state |
| Nov 19–20 | $0.93 / $1.16 | deploy window |
| Nov 21–30 | $1.34–1.51/day | steady state |
| Dec 1 | $1.65 | |
| Dec 2 | $2.80 | ramp begins |
| Dec 3 | $4.49 | |
| Dec 4 | $7.02 | |
| **Dec 5** | **$15.79** | warm pools fully applied |
| **Dec 6** | **$11.74** | partial (deploy gap) |
| Dec 7 | $4.76 | partial day |

The step change is a **configuration change, not traffic**. Hourly data confirms it:

```
hour                 cpu$    mem$   cores    GiB
2026-11-15T12       0.041   0.009    0.87    1.11   <- API container only
2026-12-07T14       0.627   0.109   13.25   13.61   <- API + warm compile pool
```

Observed live containers at review time: **9** (`modal container list`), with
`fastapi_app=1`, `run_latex_task=3`, `run_orchestrator_task=1` runners
(`get_current_stats()`).

### 2.3 Current cost decomposition (measured run-rate)

| Component | Size | $/hour | $/month |
|---|---|---|---|
| API service (`min_containers=1`) | 1 core, 1 GiB | 0.0553 | **40** |
| Compile pool (`min_containers=3`) | 3 × (2 cores, 2 GiB) | 0.3318 | **239** |
| Compile buffer (`buffer_containers=2`) | 2 × (2 cores, 2 GiB) | 0.2212 | **159** |
| Orchestrator (`min_containers=1`) | 0.125 core, 128 MiB | 0.0069 | **5** |
| Sixth burst container (observed) | 2 cores, 2 GiB | 0.1106 | **80** |
| Scheduled crons + traffic | — | ~0.01 | ~7 |
| **Total** | **~13.2 cores, 13.6 GiB** | **$0.735** | **~$530** |

Modal rates used (from `modal billing rates`, 2026-12-07):
CPU `$0.0473/core-hour`, memory `$0.008/GiB-hour`, volumes `$0.09/GiB-month`,
egress `$0.04/GiB`.

### 2.4 What one unit of work costs

From `audit/latency/modal-bench-2026-11-30.json` (warm, 1 core / 2 GiB):

| Case | Warm wall time |
|---|---|
| 1-page resume | 0.78–0.87 s |
| 10-page document | 0.78–0.86 s |
| Same, default 0.125 CPU | 0.85–0.90 s |

| Unit | Cost |
|---|---|
| One compile (0.8 s, 1 core, 1 GiB) | **$0.0000120** |
| 1,000 compiles | $0.012 |
| 100,000 compiles | $1.20 |
| 1,000,000 compiles | $12.00 |
| One "optimize + compile" job (~45 s, mostly LLM-bound) | ~$0.0006 CPU |

Compute is effectively free. The bill is entirely the idle floor.

---

## 3. How Modal actually charges

| Resource | Rate | Notes |
|---|---|---|
| CPU | $0.0473 / core-hour | physical cores, not vCPU |
| Memory | $0.008 / GiB-hour | |
| GPU A100 40GB | $2.19 / hr | not used by Latexy |
| Volumes | $0.09 / GiB-month | |
| Egress | $0.04 / GiB | |
| Free credits | $30 / month | applied to metered usage |

Rules that matter:

- **Billing is `max(request, actual usage)` for both CPU and memory.** Requesting
  2 cores means paying for 2 cores even while idle.
- **Warm pools (`min_containers`, `buffer_containers`) bill continuously.** There is
  no idle discount. This is the entire cost problem.
- **Scale-to-zero containers cost nothing while stopped.** A cached image starts in
  seconds; a cold image can take tens of seconds.
- **Cron functions bill only while running**, so the 1-minute and 5-minute
  maintenance fan-outs are cheap (they largely match observed ~$7/mo).
- **Image builds bill CPU.** A full texlive `apt_install` rebuild is real money, and
  ad-hoc diagnostic apps (`latexy-paymentcheck`, `latexy-billingcheck`, … — 25 of
  them exist) each rebuild their own image. They are currently ~$0.00 each, but
  they are an avoidable pattern.

**Interpretation:** Modal is a premium-priced CPU with excellent elasticity. It is
cheap when utilisation is bursty and the fleet scales to zero, and expensive when
you pin capacity. `$0.0473/core-hour` = **$34.50/core-month**, versus
`$12–24/core-month` for a dedicated cloud vCPU. The premium buys gVisor isolation,
fast autoscaling, image caching, and zero operations.

---

## 4. Scale model

Assumptions: 3 compiles per active user session, 0.8 s each, 1 core; peak-hour
traffic ≈ 3× the daily average rate.

| Scenario | Compiles/day | Peak compiles/s | Modal CPU hours/mo | Modal cost (compute only) |
|---|---|---|---|---|
| Pre-launch | ~10 | 0.01 | 0.07 | $0.003 |
| 1,000 DAU | 3,000 | 0.1 | 20 | **$1** |
| 10,000 DAU | 30,000 | 1.0 | 200 | **$10** |
| 100,000 DAU | 300,000 | 10 | 2,000 | **$95** |

Sizing sanity check: one modern core sustains **~1.25 compiles/second** (0.8 s each),
so **8 cores ≈ 10 compiles/second ≈ 860k compiles/day**. A single 8-vCPU box is
already far beyond launch-scale demand. **Compute is not the scaling bottleneck**;
Postgres connections/queries, LLM provider rate limits, and storage will bind first.

Consequence: the platform decision should be made on **operational model and
predictability**, not on marginal compute cost.

---

## 5. Alternatives

Vendor prices as published on 2026-12-07. USD unless noted; EU VAT excluded.

### 5.1 Comparison at "one 1 vCPU / 2 GiB always-on instance"

| Platform | Always-on cost | Per extra core-hour | Idle cost | Isolation |
|---|---|---|---|---|
| **Modal** | $46/mo | $0.0473 | full price when warm | gVisor |
| **Cloud Run** (request-based) | ~$70/mo active | $0.0864/vCPU-hr | **$11/mo** min-instance | gVisor |
| **ECS Fargate** | $36/mo | $0.0405/vCPU-hr | full price | Firecracker |
| **Railway** | $40/mo | $0.0278/vCPU-hr | full price | container |
| **Fly.io** (`performance-1x`, 2 GB) | $33/mo | ~$0.045 | stopped: rootfs only | Firecracker |
| **DigitalOcean** basic 4 vCPU / 8 GB | $48/mo | ~$0.017 | full price | VM |
| **Hetzner** CPX32 4 vCPU / 8 GB (EU) | €30.49 (~$33) | ~$0.012 | full price | VM |
| **Hetzner** CPX31 4 vCPU / 8 GB (US) | €62.99 (~$68) | ~$0.024 | full price | VM |
| **Hetzner** CCX23 4 dedicated vCPU / 16 GB (EU) | €73.49 (~$79) | ~$0.030 | full price | VM |
| **AWS EC2** m7g.large (2 vCPU / 8 GB) | ~$60/mo | ~$0.020 | full price | VM |

### 5.2 Qualitatively

**Modal (tuned, keep)**
- Pro: no ops, gVisor for untrusted LuaLaTeX, autoscale 0→50, image cache, cron,
  volumes, per-second billing, dispatcher already wired.
- Con: premium CPU price; easy to misconfigure into bill shock; cold start if scaled
  to zero without memory snapshots; US-centric regions.
- Migration effort: **zero** (config only).

**Hybrid: flat VM for always-on + Modal for burst**
- Pro: predictable floor (~$33–68/mo for the API/workers), pay-per-use only for
  compile spikes, keeps the certified Modal renderer path, keeps Neon/Upstash.
- Con: two platforms to operate/monitor; needs the dispatcher to run from the VM
  (already supported — `modal_dispatch.spawn` is provider-agnostic and only needs
  Modal credentials).
- Migration effort: **medium** (compose file already exists; DNS/cutover).

**Full self-host (single VM, Docker Compose)**
- The repo already ships `docker-compose.prod.yml` (nginx, frontend ×2, backend ×3,
  celery-worker ×2, beat, flower, redis, minio, postgres+pgvector, prometheus,
  alertmanager, tempo, exporters, grafana) and `scripts/self-host-up.sh`.
- Pro: one flat bill (~$33–96/mo), full control, best per-core economics, removes
  both Modal and Vercel, GB-scale egress included.
- Con: you own patching, backups, TLS renewal, failover, and the compile sandbox.
  `local_engine_allowed()` already treats in-container execution as the production
  path, so compile can run there — but horizontal scaling becomes your problem.
- Migration effort: **high** (but well-supported by existing tooling).

**Cloud Run**
- Pro: request-based billing means idle is nearly free; scale to zero; gVisor.
- Con: per-vCPU-second is ~1.8× Modal; request model needs the Modal spawn/queue
  layer replaced with Cloud Tasks/PubSub or Cloud Run Jobs; 60-minute request cap.
- Migration effort: **high**.

**Fly.io**
- Pro: Firecracker VMs, per-second billing, cheap always-on ($6.70/mo per 1 GB
  machine), auto-stop/suspend, multi-region, $4 managed Postgres.
- Con: you run your own queue/orchestration; stateful services need volumes.
- Migration effort: **medium**.

**ECS Fargate / EKS**
- Fargate per-task economics are fine, but the surrounding stack (ALB ~$16/mo,
  NAT gateway ~$32/mo, CloudWatch, ECR) plus IAM/ops overhead makes this the most
  expensive and slowest-moving option at this stage. EKS adds ~$73/mo control plane.
- Verdict: **not now**.

---

## 6. Decision matrix

Scored 1 (worst) – 5 (best).

| Option | Cost now | Cost at 10k DAU | Latency | Ops burden | Elasticity | Untrusted-code isolation | Migration effort | Total |
|---|---|---|---|---|---|---|---|---|
| **Modal, tuned** | 5 | 4 | 5 | 5 | 5 | 5 | 5 | **34** |
| **Hybrid VM + Modal** | 4 | 4 | 5 | 3 | 5 | 5 | 3 | **29** |
| **Full self-host VM** | 4 | 3 | 5 | 2 | 2 | 3 | 2 | **21** |
| **Cloud Run** | 5 | 5 | 4 | 4 | 5 | 5 | 2 | **30** |
| **Fly.io** | 4 | 3 | 4 | 4 | 5 | 5 | 3 | **28** |
| **ECS Fargate** | 2 | 2 | 4 | 3 | 4 | 5 | 2 | **22** |
| **EKS/Kubernetes** | 1 | 1 | 4 | 1 | 5 | 4 | 1 | **17** |

---

## 7. Recommendation

### Phase 0 — this week (no migration)

Target: **~$45–60/month**, down from ~$530. Fully reversible.

1. **Cut the compile warm pool.** `MODAL_LATEX_MIN_CONTAINERS: 3 → 0`
   (or `1` during launch week only).
2. **Right-size the compile worker.** `MODAL_LATEX_CPU: 2 → 1`
   (the benchmark shows 1 core already gives 0.78 s; 2 cores bought nothing).
   Keep `MODAL_LATEX_MEMORY=2048`.
3. **Trim the buffer.** `MODAL_LATEX_BUFFER_CONTAINERS: 2 → 0–1`.
4. **Shorten scaledown.** `MODAL_LATEX_SCALEDOWN_SECONDS: 120 → 60`.
5. **Enable memory snapshots** on `run_latex_task` and `fastapi_app`
   (`enable_memory_snapshot=True`) so scale-to-zero does not cost 40 s of latency.
   This is the single change that makes `min_containers=0` acceptable.
6. **Add spend guardrails.** Set a Modal workspace budget alert, and cap
   `MODAL_LATEX_MAX_CONTAINERS` (10 is fine) and `MODAL_ORCHESTRATOR_MAX_CONTAINERS`.
   The realistic tail risk is not workload — it is a runaway loop with
   `max_containers` unset.
7. **Bound the orchestrator.** It currently runs at Modal's default
   `0.125 core / 128 MiB` while compiling texlive in-process. Set
   `MODAL_ORCHESTRATOR_CPU=1`, `MODAL_ORCHESTRATOR_MEMORY=2048`; the cost is a few
   dollars/month and it removes an OOM/slowdown class of incident.

Expected result: API ~$40 + occasional burst ≈ **$45–70/mo**, with 2–4 s cold starts
and sub-second warm compiles.

### Phase 1 — launch month

- Decide Vercel: **Pro ($20/mo)** is the cheap fix for the Fluid CPU ceiling;
  alternatively serve the frontend from the compose stack on the same VM.
- Keep Neon + Upstash. Do not self-host Postgres during launch acceptance.
- Add a billing dashboard check to the weekly ops routine (`modal billing summary`,
  `modal billing report --for "this week" -r h`).

### Phase 2 — 2–6 weeks after launch (only if justified)

If any of these become true, move to the **hybrid** architecture:

- sustained compile CPU > 25–30% of a 4-core box,
- predictable-billing requirement (investors/finance),
- data-residency requirement outside Modal's regions,
- need for long-running jobs (>1 h) or custom networking.

Hybrid shape:

```
Vercel or VM (nginx)  ->  VM: FastAPI + Celery workers  ->  Neon (us-east-1)
                                    |                        Upstash Redis
                                    |                        MinIO / S3
                                    +--> Modal: compile burst only (min=0)
```

The dispatcher already supports this: `app/core/modal_dispatch.py` spawns Modal
functions from any process holding credentials, and `DEPLOY_TARGET` gates the
transport. Compile isolation on the VM can reuse the existing Landlock/seccomp
policy that `local_engine_allowed()` already trusts inside containers.

### Phase 3 — only at real scale

Full self-host or Cloud Run when sustained utilisation exceeds ~30–40% of a
dedicated box, or when compliance requires it. Not before.

---

## 8. Why not migrate now

- **The problem is a knob, not a platform.** $530 → $50 is a config change; the
  same money would be wasted on any provider if you pinned 12 idle cores.
- **Launch risk.** The project is in final acceptance with open P0 gates
  (renderer qualification, serving identity, live-sales acceptance). A platform
  migration invalidates deployment identity, drain/cutover procedures, and the
  renderer certification tuple — all of which are currently gated on Modal-specific
  evidence.
- **The alternatives are not cheaper at this traffic level.** A $33–68/mo VM looks
  cheaper than $530, but not cheaper than a tuned $45–70 Modal, and it adds
  patching, backups, TLS, and failover to a one-person launch.
- **Modal's differentiator is real here.** Untrusted LuaLaTeX in a credential-free
  gVisor container, autoscaling 0→50, and a compiled-image cache are exactly the
  hard parts of this product. Rebuilding that on a VPS is weeks of work for a
  saving that does not exist at current volume.

## 9. When the answer changes

| Signal | Then |
|---|---|
| Sustained > 30% CPU on a 4-core equivalent | Flat VM wins on price; go hybrid |
| Bill > $150/mo with `min_containers=0` | Investigate workload, then consider hybrid |
| Need > 1 h jobs, custom kernels, or GPU | Modal Sandboxes or a GPU VM |
| Compliance/data residency requirement | EU/US VM (Hetzner/DO), self-host |
| Team grows beyond 1–2 operators | Managed platforms (Cloud Run/Fly) over self-host |

---

## 10. Appendix — inventory and sources

**Current production stack**

| Layer | Provider | Notes |
|---|---|---|
| Frontend | Vercel (Hobby) | over Fluid CPU allowance 4h 1m / 4h |
| API + workers | Modal | `latexy-backend`, us-east, 9 containers |
| Database | Neon Postgres + pgvector | us-east-1 primary |
| Cache/queue | Upstash Redis | ~585k req/mo, pay-as-you-go |
| Object storage | MinIO | `latexy-storage` secret |
| Email | Resend + ImprovMX | verified, delivering |
| Payments | Dodo Payments | live, payout threshold $50 |
| Analytics | PostHog | separate secret |

**Other Modal apps in the workspace** (not production): `keel` ($3.11/mo),
`latexy-latency-bench-20261130`, and ~20 one-shot `latexy-*check` diagnostic apps
(~$0.00 each, but each rebuilds an image).

**Commands used**

```bash
modal billing summary --for "this month"
modal billing report --for "this month" --resolution d --show-resources --json
modal billing rates
modal container list
modal app list
```

**Vendor pricing sources**

- Modal: `modal billing rates` (2026-12-07); docs on request-vs-usage billing.
- GCP Cloud Run: cloud.google.com/run/pricing.
- AWS Fargate: aws.amazon.com/fargate/pricing.
- Hetzner Cloud: hetzner.com/cloud/general-purpose, /cloud/regular-performance.
- DigitalOcean: digitalocean.com/pricing/droplets.
- Fly.io: docs.fly.io/about/pricing.
- Railway: railway.com/pricing.
- Dodo payouts: docs.dodopayments.com/features/payouts/payout-structure.
