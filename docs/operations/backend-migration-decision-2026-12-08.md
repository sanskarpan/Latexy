# Decision record — move backend compute off Modal

**Date:** 2026-12-08
**Status:** proposed, awaiting go/no-go
**Supersedes the "do not migrate now" position** in
`deployment-cost-and-platform-review-2026-12-07.md`, because the cost profile is
structural rather than a one-off misconfiguration.

---

## 1. The numbers that forced this

Fresh `modal billing` readings on 2026-12-08:

| Metric | Value |
|---|---|
| Metered this month (Dec 1 → Dec 8, ~12:00 UTC) | **$63.81** |
| Credits applied | −$30.00 |
| **Billed so far** | **$33.38** |
| Current steady-state run rate | **$0.735/hour** |
| Current cores billed | **13.24 cores + 13.60 GiB** |
| **Projected December, if unchanged** | **~$461 metered → ~$431 billed** |

Hourly trace (flat, no traffic spikes — this is idle capacity):

```
2026-12-07T13  cores 13.24  GiB 13.60  $0.735/h
2026-12-08T04  cores 13.24  GiB 13.60  $0.735/h
2026-12-08T12  cores 10.98  GiB 11.28  $0.610/h
```

For comparison, November ran at **$1.27/day (~$38/mo)**. Nothing about the product
changed; the container floor did.

### Where the 13.24 cores come from

| Component | Count × size | Cores | $/mo |
|---|---|---|---|
| Compile pool (`min_containers=3`, `cpu=2`) | 3 × (2 cores, 2 GiB) | 6.0 | 239 |
| Compile buffer (`buffer_containers=2`) | 2 × (2 cores, 2 GiB) | 4.0 | 159 |
| Burst container (observed, 6th) | 1 × (2 cores, 2 GiB) | 2.0 | 80 |
| API (`min_containers=1`) | 1 × (1 core, 1 GiB) | 1.0 | 40 |
| Orchestrator warm | 0.125 core | 0.13 | 5 |
| Scheduled crons | ~0.1 core average | 0.1 | 7 |
| **Total** | | **13.2** | **~$530** |

Verified live: `fastapi_app=1`, `run_latex_task=3`, `run_orchestrator_task=1`,
plus the 1-minute and 5-minute schedulers, and 9 active containers.

### The core problem

Modal CPU is `$0.0473/core-hour` = **$34.50 per core-month**.
A dedicated cloud vCPU is **$12–24/core-month**.

Their requirement — *always-warm containers for low latency* — is precisely the
one thing Modal prices worst. Warm capacity has no discount. So the architecture
(always warm) and the billing model (per second) are fighting each other, and the
bill grows with uptime, not with users.

**This is structural. It will not improve by tuning alone; tuning only chooses
between high cost and cold starts.**

---

## 2. What would change if we moved

Target: one always-on VM running the API + workers + nginx, with containers warm
permanently at a flat rate. Latency problem solved the same way as today, without a
meter.

### Monthly cost, US East (to stay near Neon's us-east-1 primary)

| Option | Spec | Compute | Backups/extras | **Total/mo** |
|---|---|---|---|---|
| **Modal today** | 13 cores warm | — | — | **~$431–530** |
| Modal tuned, `min=1 × 1 core` | 2 cores warm | — | — | ~$94 |
| Modal tuned, `min=0` | scale to zero | — | — | ~$47 |
| **DO 4 vCPU / 8 GiB** | s-4vcpu-8gb | $48 | ~$10 | **$58** |
| **DO 8 vCPU / 16 GiB** | s-8vcpu-16gb | $96 | ~$19 | **$115** |
| Hetzner CPX31 (Ashburn) | 4 vCPU / 8 GiB | €62.99 (~$68) | ~$2 | **$70** |
| Hetzner CPX42 (EU only) | 8 vCPU / 16 GiB | €59.49 (~$64) | ~$2 | **$66** *(EU latency to Neon)* |
| Fly `performance-2x` | 4 vCPU / 4 GiB | $66 | ~$5 | **$71** |
| **EC2 m7g.large** | 2 vCPU / 8 GiB | $59.57 | ~$28 (EBS+ALB+IPv4) | **~$88** |
| **EC2 m7g.xlarge** | 4 vCPU / 16 GiB | $119.14 | ~$33 | **~$152** |
| Railway | 4 vCPU / 8 GiB | $160 | — | **$160** |

EC2 is **not** the cheapest here: list on-demand plus ALB, EBS, and public IPv4
lands above DigitalOcean for the same shape. Savings Plans (~30–40%) only pay off
on a 1–3 year commitment.

### Recommendation

**DigitalOcean 4 vCPU / 8 GiB, US East, ~$58/mo all-in.** Keep:

- **Neon** Postgres (us-east-1) — do not self-host during launch
- **Upstash** Redis — already authoritative for the quota ledger
- **Vercel Pro** frontend — already paid
- **MinIO / S3** — unchanged

That replaces ~$431–530 of Modal with ~$58, i.e. **~$370–470/month saved**
(~$4.4–5.6k/year), while making latency *better* than today's scale-to-zero
alternative and identical to today's warm pool.

---

## 3. Code audit — how much is actually Modal-specific?

Result: **the Modal coupling is configuration, not architecture.** The VM path is
already a first-class, tested deployment target.

### 3.1 Files that import `modal` (non-test)

```
backend/app/core/modal_dispatch.py        spawn transport
backend/app/core/modal_job_state.py       pending-spawn reconciliation
backend/app/services/render_engine/modal_sandbox.py
backend/modal_app.py                      deployment definition
backend/modal_latency_bench.py            benchmark
backend/scripts/*modal*.py                ops/certification scripts
```

Six app-level files. All imports are lazy (`import modal` inside functions), so
nothing breaks merely by not having Modal installed.

### 3.2 Deployment switch already exists

```python
DEPLOY_TARGET: str = Field(
    default="local",
    description="Deployment target: 'local' (Celery) or 'modal'",
)
```

`DEPLOY_TARGET == "modal"` appears in ~30 worker/service branches, each guarding a
Modal-specific notification, recovery, or reconciliation path. Every one has a
Celery counterpart — `app/core/celery_app.py` carries the full `beat_schedule`, and
`docker-compose.prod.yml` already defines `backend`, `celery-worker`, `celery-beat`,
`flower`, `redis`, `postgres`, `minio`, `nginx`, `frontend` with replicas and
resource limits.

`docs/self-hosting.md` + `scripts/self-host-up.sh` document and automate the
migration, validation and startup order.

### 3.3 Renderer (the hard part) is already solved for VMs

`app/services/render_engine/backend.py` resolves the compile backend:

```python
if compiler == "lualatex" and os.getenv("DEPLOY_TARGET") == "modal":
    ...  # certified credential-free Modal VM (gVisor), MODAL_ENGINE_VM_*
selected = os.getenv("LATEXY_RENDER_BACKEND", "auto")   # -> "docker" | "native"
policy = NATIVE_LUA_POLICY if compiler == "lualatex" else None  # lua-landlock-seccomp-v2
```

So off-Modal there are two supported production paths:

| Backend | Isolation | Notes |
|---|---|---|
| `docker` + pinned `LATEX_DOCKER_IMAGE@sha256:…` | per-job container + Landlock/seccomp | recommended on a VM; digest pinning keeps the cache correct |
| `native` | Landlock + seccomp + per-job workspace | lower overhead (~0.8 s), weaker than gVisor |

This is a designed path with a certified policy (`lua-landlock-seccomp-v2`), not a
fallback. The gVisor boundary is the only real capability lost.

### 3.4 What actually has to be rebuilt

| Item | Effort |
|---|---|
| Provision host, Docker, firewall, TLS | 2–3 h |
| Deploy compose stack with env/secrets | 2–3 h |
| Point `DATABASE_URL`, `REDIS_URL`, storage at existing managed services | 1 h |
| Set `DEPLOY_TARGET=local`, `LATEXY_RENDER_BACKEND=docker` + pinned digest | 30 min |
| Migrate DNS / cut over API hostname | 1 h |
| Verify: health, readyz, jobs/health, compile smoke, WS, payments webhook | 2 h |
| Rollback rehearsal | 1 h |
| **Total** | **~1.5 days** |

No application rewrite. The release/deploy workflow changes from
`modal deploy` to image build + `docker compose up -d` (or `watchtower`/GHCR pull).

---

## 4. Target architecture

```
                    ┌────────────────────────────┐
   latexy.xyz  ───► │ Vercel Pro (frontend)      │
                    └─────────────┬──────────────┘
                                  │ API + WS
                    ┌─────────────▼──────────────┐
                    │ DO 4vCPU/8GiB (Ashburn)    │
                    │  nginx → FastAPI (2)       │
                    │  celery-worker (2)         │
                    │  celery-beat               │
                    │  compile: Docker + pinned  │
                    │  image, Landlock/seccomp   │
                    └───┬──────────┬─────────────┘
                        │          │
              Neon PG ◄─┘          └─► Upstash Redis
              (us-east-1)                (quota authority)
                        │
                     S3 / MinIO  (PDFs, thumbnails)
```

Scaling path: vertical to 8/16 ($115), then a second worker node behind nginx, then
a managed load balancer. At 0.8 s/compile, 4 cores ≈ 5 compiles/second sustained —
well beyond launch volume.

---

## 5. Cutover plan

### Phase 0 — stop the meter (today, 30 minutes)

Do this regardless of the migration decision, so December does not cost $431:

1. `MODAL_LATEX_MIN_CONTAINERS: 3 → 1`
2. `MODAL_LATEX_CPU: 2 → 1`
3. `MODAL_LATEX_BUFFER_CONTAINERS: 2 → 0`
4. Redeploy. Verify with `modal billing report --for today -r h` after one hour.

Expected: **$0.735/h → ~$0.13/h**, i.e. ~$94/mo instead of ~$530/mo.
Latency: one compile container stays warm; bursts may see 2–4 s cold start.

### Phase 1 — build the target (day 1)

1. Create DO droplet: 4 vCPU / 8 GiB, Ubuntu 24.04, Ashburn (NYC3), backups on,
   firewall 22/80/443, Docker installed.
2. Pull `ghcr.io/sanskarpan/latexy-backend` and `latexy-frontend` images.
3. Render `docker-compose.prod.yml` with managed Neon/Upstash/S3 endpoints and
   `DEPLOY_TARGET=local`, `LATEXY_RENDER_BACKEND=docker`.
4. Start stateful-free profile (no local Postgres/Redis/MinIO).
5. Run migrations from the same image (`alembic upgrade head`).
6. Smoke: `/health`, `/readyz`, `/jobs/health`, one real compile, one optimize job,
   WebSocket, one Dodo webhook replay.

### Phase 2 — cut over (day 2)

1. Lower DNS TTL to 60 s, 24 h ahead.
2. Point `api.latexy.xyz` (or backend hostname) at the droplet.
3. Run the production smoke suite against the new host.
4. Keep Modal deployed but idle for 48 h as rollback.
5. Watch p95 compile latency, error rate, queue depth for 48 h.

### Phase 3 — decommission

1. Set `MODAL_LATEX_MIN_CONTAINERS=0`, stop the Modal app.
2. Archive the Modal deploy workflow (keep it isolated in git).
3. Update `docs/LAUNCH_CHECKLIST.md`: the Modal-specific gates (renderer VM
   certification, drain procedure, serving identity) are replaced by VM equivalents.

### Rollback

DNS back to Modal (< 60 s with lowered TTL), `modal app deploy` the last known
good revision. The database is untouched throughout (same Neon instance), so no
data rollback is required.

---

## 6. Risks and mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Weaker sandbox than gVisor | untrusted Lua could reach host | Docker per job + pinned digest + Landlock/seccomp; optionally `runsc` (gVisor) as the Docker runtime on the VM |
| Single point of failure | full outage on host loss | DO weekly backups + nightly `pg_dump` to Spaces; 15-min rebuild runbook; keep Modal creds during first month |
| No automatic horizontal scale | slow under burst | vertical first (8/16), then second worker node; queue absorbs bursts |
| Compile throughput lower per core | slower p95 | 4 cores ≈ 5 compiles/s; measure after cutover and resize |
| Ops burden (patching, certs, monitoring) | toil | compose already ships Prometheus/Grafana/Alertmanager; enable unattended-upgrades; certbot renew timer |
| Deployment pipeline change | release friction | GH Actions: build → push GHCR → `ssh docker compose pull && up -d`; keep the same smoke suite |
| Egress/bandwidth | unknown | DO includes 5 TB/mo; PDFs are ~100 KB → ~50 M downloads |

---

## 7. Open decision

1. **Provider:** DigitalOcean 4/8 (recommended, ~$58) vs Hetzner EU 8/16 (~$66, adds
   ~90 ms to every Neon round trip) vs EC2 (~$88+, ecosystem).
2. **Timing:** cut over before or after the launch acceptance run. Migrating before
   invalidates the Modal-specific evidence gates; migrating after leaves ~$400 of
   December spend on the table.
3. **Interim:** apply Phase 0 today (saves ~$340 this month) while Phase 1 is built.
