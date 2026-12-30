# Latexy — complete backend migration plan (Modal → own VM)

**Date:** 2026-12-08
**Status:** plan for approval. No infrastructure has been changed.
**Constraint set by owner:** nothing may be lost — no capability, no latency, no
isolation, no data, no rollback path.

---

## 1. Objective

Move the always-on backend (API, workers, scheduler, edge) off Modal's per-second
billing onto flat-rate compute, **without giving up any capability**. Modal is
retained only for the one thing that is genuinely Modal-specific: the
credential-free micro-VM that executes untrusted LuaLaTeX.

Two outcomes, in priority order:

1. **Predictability** — a fixed monthly bill that does not grow with uptime.
2. **Latency** — containers stay warm permanently, so there is no cold start and
   no trade-off between cost and response time.

Savings are a consequence, not the goal: **≈ $290–460/month (~$3.5–5.5k/year)**.

---

## 2. Where the money goes today (measured, not estimated)

`modal billing summary` / `report`, 2026-12-08:

| Metric | Value |
|---|---|
| Metered Dec 1 → Dec 8 (~12:00 UTC) | **$63.81** |
| Credits | −$30.00 |
| Billed so far | **$33.38** |
| Steady-state run rate | **$0.735/hour** |
| Idle footprint | **13.24 cores + 13.60 GiB** |
| **Dec 31 projection** | **~$461 metered → ~$431 billed** |
| November (for contrast) | $41.57 metered / $10.27 billed |

The hourly series is flat at 13.24 cores around the clock. This is not traffic.

| Component | Cores | $/month |
|---|---|---|
| Compile pool `min_containers=3`, `cpu=2` | 6.0 | 239 |
| Compile buffer `buffer_containers=2` | 4.0 | 159 |
| Sixth burst container (observed) | 2.0 | 80 |
| API `min_containers=1` | 1.0 | 40 |
| Orchestrator + schedulers | 0.2 | 12 |
| **Total** | **13.2** | **~$530** |

Root cause: Modal CPU is **$34.50 per core-month**; a dedicated cloud vCPU is
**$12–24**. Warm capacity is billed at full rate with no idle discount. The
architecture needs warm capacity; the billing model punishes it.

### December bill trajectory

| Action | Metered Dec | Billed (after $30) |
|---|---|---|
| Nothing changes | ~$461 | **~$431** |
| Tune Modal today (`min=1`, `cpu=1`) | ~$135 | ~$105 |
| Migrate by Dec 20 (profile B) | ~$341 | ~$311 |
| Migrate by Dec 15 (profile B) | ~$283 | ~$253 |

Every week of delay costs ~$75 at the current rate.

Unit economics for reference: one warm compile is **0.8 s**, i.e. **$0.000012**.
One million compiles ≈ **$12** of CPU. Work is not the cost.

---

## 3. Target architecture

```
                        ┌───────────────────────────────┐
   latexy.xyz  ───────► │ Vercel Pro — Next.js frontend │  (unchanged, $20/mo)
                        └──────────────┬────────────────┘
                                       │ HTTPS + WSS  api.latexy.xyz
                        ┌──────────────▼────────────────┐
                        │ DO Load Balancer (TLS, HC)    │  $12/mo
                        └───────┬───────────────┬───────┘
                    ┌───────────▼─────┐   ┌─────▼───────────┐
                    │ app-node-a      │   │ app-node-b      │  2 × $48/mo
                    │ nginx           │   │ nginx           │
                    │ FastAPI (2)     │   │ FastAPI (2)     │
                    │ celery worker   │   │ celery worker   │
                    │ celery beat     │   │ (beat standby)  │
                    └───┬─────────┬───┘   └───┬─────────┬───┘
                        │         │           │         │
        Neon Postgres ◄─┘         └─► Upstash Redis ◄────┘   (unchanged)
        (us-east-1, pgvector)        (quota authority)

        S3 / MinIO (PDFs, thumbnails)                (unchanged)
                        │
                        └──► Modal: `latexy-render-sandbox`
                             credential-free micro-VM, per compile, scale-to-zero
                             (kept — see §5)
```

### What moves and what stays

| Layer | Today | After | Why |
|---|---|---|---|
| API (FastAPI ASGI) | Modal web function | uvicorn behind nginx | flat cost, warm |
| Compile workers (pdf/xe) | Modal `run_latex_task` | Celery worker on VM | flat cost |
| LLM / ATS / orchestrator | Modal functions | Celery workers on VM | flat cost |
| Scheduler | Modal `Period`/`Cron` | Celery beat | flat cost |
| Untrusted LuaLaTeX | Modal Sandbox (VM) | **Modal Sandbox (VM)** | gVisor-class boundary + certified image |
| Postgres | Neon | Neon | managed, no change |
| Redis | Upstash | Upstash | managed, no change |
| Object storage | MinIO/S3 | MinIO/S3 | no change |
| Frontend | Vercel Pro | Vercel Pro | already paid, zero risk |
| Deploy/DR path | Modal | VM primary + **Modal cold standby** | nothing lost |

---

## 4. Cost comparison

### 4.1 Today vs three target profiles

| | Today | **A — Lean** | **B — HA (recommended)** | C — Scale |
|---|---|---|---|---|
| App nodes | Modal 13 cores | 1 × 4 vCPU/8 GiB | 2 × 4 vCPU/8 GiB | 2 × 8 vCPU/16 GiB |
| Load balancer | Modal ingress | — | DO LB | DO LB |
| Compute $/mo | ~$530 | $48 | $96 | $192 |
| Backups/snapshots | — | $10.60 | $21.20 | $40 |
| LB | — | — | $12 | $12 |
| Modal (sandbox only) | included | $5–15 | $5–15 | $0 (moved to VM) |
| **Infra subtotal** | **$530** | **$64–74** | **$134–144** | **$244** |
| Vercel Pro | $20 | $20 | $20 | $20 |
| Neon | $0–19 | $0–19 | $0–19 | $19–69 |
| Upstash | $1–5 | $1–5 | $1–5 | $5–15 |
| **All-in total** | **$452–574** | **$85–118** | **$155–188** | **$288–348** |

Modal's sandbox line is not zero because the LuaLaTeX VM stays there at launch
(§5). At profile C volume it becomes cheaper to run that on the VM too.

### 4.2 Market rates — 4 vCPU / 8 GiB, always-on, US East

Verified 2026-12-08 from vendor pricing pages/APIs (see appendix). "All-in" adds
backups and IPv4 where they are not included.

| Provider | SKU | Compute | Extras | **All-in/mo** | Notes |
|---|---|---|---|---|---|
| **DigitalOcean** | Basic 4/8 | $48.00 | $9.60 (20% weekly backup) | **$57.60** | IPv4 + 5 TB transfer included |
| **Akamai/Linode** | 8 GB (`g6-standard-4`) | $48.00 | $10.00 backup | **$58.00** | IPv4 + 5 TB included |
| OVHcloud | d2-8 Discovery | $25.53 | $2.33 IPv4 + $0.62 backup | **$28.48** | burstable, 50 GB disk, 500 Mbit — not production-grade |
| Hetzner | CPX31 (Ashburn) | €62.99 (~$68) | €12.60 backup (20%) | **~€75.59 (~$82)** | US region is ~2× the EU price |
| Hetzner | CPX32 (EU, HEL) | €30.49 | €6.10 backup | **~€36.59 (~$40)** | EU only → +90 ms to Neon us-east |
| Fly.io | performance-2x (4 vCPU/4 GiB) | $66.00 | $3.00 | **~$69** | only 4 GiB; 4/8 is `performance-4x` at $132 |
| **AWS EC2** | c7g.xlarge (4/8) | $105.85 | $4.05 (30 GB gp3) + $3.65 IPv4 | **~$113** | the only AWS 4 vCPU/8 GiB shape |
| **AWS EC2** | m7g.large (2/8) | $59.57 | $8 EBS + $16.43 ALB + $3.65 | **~$88** | 2 vCPU only; 1-yr SP ≈ $43.73/mo |
| **AWS EC2** | m7g.xlarge (4/16) | $119.14 | $33 | **~$152** | 1-yr Compute SP ≈ $87.50/mo |
| GCP | e2-standard-4 (4/16) | $97.84 | ~$4 | **~$102** (≈$75 with full-month SUD) | e2 has no 4/8 shape |
| Azure | B4ms (4/16) | $121.18 | ~$4 | **~$125** | |
| Railway | 4 vCPU/8 GiB | $160 | — | **$160** | per-vCPU pricing |
| **Modal** | 4 cores warm + 4 GiB | $138 + $23 | — | **$161** | before the API container |
| **Modal (today)** | 13.2 cores, 13.6 GiB | — | — | **$530** | measured |

**Cheapest credible US option: DigitalOcean at $57.60/mo**, with Linode tied at
$58.00. EC2 is *not* cheaper: the 4 vCPU/8 GiB shape (`c7g.xlarge`) is $113 all-in,
and the popular `m7g.large` is only 2 vCPU.

Caveats from verification: **Vultr could not be verified** (Cloudflare challenge on
every pricing page; API needs auth) — no number is quoted. **Hetzner's
Cost-Optimized line is marked "not available"** on the vendor page; CPX is the
usable tier. **Hetzner CPX42 has no US price** — Ashburn 8/16 is CPX41 at €120.99.

### 4.3 Decision matrix (scored 1–5, higher is better)

| Option | Cost now | Cost at 10k DAU | Latency | Predictability | Ops | Parity | Migration risk | **Total** |
|---|---|---|---|---|---|---|---|---|
| Do nothing | 1 | 1 | 5 | 1 | 5 | 5 | 5 | **23** |
| Tune Modal only (`min=1`, `cpu=1`) | 4 | 3 | 3 | 2 | 5 | 4 | 5 | **26** |
| **Migrate — profile A** | 5 | 4 | 5 | 5 | 3 | 4 | 4 | **30** |
| **Migrate — profile B (HA)** | 4 | 4 | 5 | 5 | 3 | 5 | 4 | **30** |
| Migrate — k3s 3 nodes | 3 | 5 | 5 | 5 | 2 | 5 | 2 | **27** |
| Migrate — EC2 + ALB | 2 | 3 | 5 | 4 | 2 | 5 | 2 | **23** |

Both A and B score highest; B is preferred because it removes the single-host
failure mode for ~$70/month more, which is still less than a quarter of today's
bill.

### 4.4 Why not just tune Modal

Tuning is the cheapest *immediate* action and should still be done today as a
stopgap, but it does not satisfy the stated requirement:

| | Tune (`min=1`, `cpu=1`) | Migrate (profile B) |
|---|---|---|
| Monthly | ~$94 | ~$155–188 |
| Warm latency | one container warm; bursts cold-start | always warm |
| Bill behaviour | variable, grows with traffic and time | flat |
| At 10k DAU | ~$180 + sandbox $380 | ~$300 total |
| Failure isolation | platform-managed | yours (2 nodes + backups) |

Tuning caps December at ~$94 instead of ~$431, so it is the correct **day-one**
action while the migration is built.

### 4.5 Savings

| Baseline | Target | Monthly saving | Annual |
|---|---|---|---|
| $431 (Dec projection) | A — $85–118 | **$313–346** | $3.8–4.2k |
| $431 | B — $155–188 | **$243–276** | $2.9–3.3k |
| $530 (run-rate) | B — $155–188 | **$342–375** | $4.1–4.5k |
| $530 | C at 10k DAU | ~$250 | $3.0k |
| Modal at 10k DAU (~$450) | C — ~$300 | ~$150 | $1.8k |

---

## 5. What stays on Modal, and why that is not a loss

One capability is genuinely Modal-specific and should not be rebuilt:
**`modal.Sandbox` with `vm_runtime=True`**, used by
`app/services/render_engine/modal_sandbox.py`.

Why it stays:

- It boots an **immutable, credential-free micro-VM** from a certified image
  (`MODAL_ENGINE_VM_IMAGE_ID`), with `block_network=True`, `secrets=[]`,
  `volumes={}`, and an assets-fingerprint preflight.
- The renderer identity (`modal-vm-assets:<sha256>`) feeds the render cache key.
  Keeping it means **the render cache stays valid across the migration**.
- Rebuilding it on the VM means certifying a new boundary (runsc/gVisor) — weeks
  of evidence work for no launch benefit.

Cost of keeping it: **~$0 idle**, ~$0.0004 per compile (Modal Sandbox rate is 3×
standard: `$0.1419/core-hr + $0.024/GiB-hr`). At launch volume that is
**$5–15/month**.

Exit path when volume makes it worthwhile (≈ >1k compiles/day): switch
`LATEXY_LUA_RENDER_BACKEND` to `docker` with the same pinned image digest under
`runsc` (gVisor) on the VM. The code path already exists; only certification
evidence changes.

---

## 6. Capability parity — proof that nothing is lost

| Capability | Today (Modal) | After (VM) | Status |
|---|---|---|---|
| HTTP API | Modal ASGI, `max_inputs=100` | uvicorn (2 workers) × 2 nodes behind LB | equal |
| WebSockets | Redis Streams + ticket auth | same code, same Redis; LB is stateless | equal |
| Job dispatch | `Function.spawn` | Celery `apply_async` (already implemented) | equal |
| Retries | `modal.Retries(1)` | Celery `autoretry_for` + `acks_late` | equal |
| Scheduler | Modal `Period`/`Cron` (5 schedules) | Celery beat — 12 entries, superset of Modal's 5, **after adding reaper + admin-alert entries** (§7.1 B4) | equal after fix |
| Stuck-job recovery | `modal_job_state` + 1-min reaper | `reap_stuck_jobs_task` at 60 s (beat entry required) + DLQ | equal after fix |
| Compile isolation (Lua) | gVisor VM | **unchanged — still Modal** | equal |
| Compile isolation (pdf/xe) | gVisor container | Docker + Landlock/seccomp (policy `lua-landlock-seccomp-v2`) | equal-class |
| Warm latency | warm pool (paid) | always warm (flat) | **better** |
| Cold start | 40 s when scaled to zero | none | **better** |
| Autoscale | 0→50 | LB + vertical resize + add node | adequate (5 compiles/s per 4 cores) |
| Zero-downtime deploy | drain + traffic hold | LB rolling + health checks | equal |
| Rollback | redeploy previous app | Vercel promote + `compose up` previous tag | equal |
| Secrets | Modal secrets | SOPS/1Password → env at deploy, never in image | equal |
| Logs/metrics/traces | Modal + PostHog | Prometheus/Grafana/Tempo (already in compose) + PostHog | equal |
| Backups | Neon-managed | Neon + nightly `pg_dump` → Spaces + S3 versioning | **better** |
| DR | Modal multi-region | 2 nodes + Modal cold standby + snapshot rebuild | equal |
| Data residency | Modal regions | choose region explicitly | **better** |

---

## 7. Code changes required

The audit confirms the Modal coupling is configuration, not architecture:
`DEPLOY_TARGET` already switches to Celery, every one of the 20 job types has a
Celery branch, `docker-compose.prod.yml` already defines the stack, and
`scripts/self-host-up.sh` already automates it.

It also found **six hard blockers** that must be fixed before a VM can serve
traffic. None is large; all are specific.

### 7.1 Hard blockers (must fix before cutover)

| # | Blocker | Evidence | Fix |
|---|---|---|---|
| B1 | **Every non-probe request returns 503** on a production VM | `deployment_hold.py:52-55,79-88` treats `ENVIRONMENT=production` as held when the hold var is unset; `docker-compose.prod.yml:102` sets `ENVIRONMENT=production` and never sets the hold var | set `MODAL_DEPLOYMENT_TRAFFIC_HOLD=false` in all three services **and** change the default so only `DEPLOY_TARGET=modal` is held |
| B2 | **Celery beat cannot start** → no cron work at all | `celery_app.py:394` uses `beat_schedule_filename="celerybeat-schedule"`; `docker-compose.prod.yml:307-308` mounts a **volume at that exact path**, so Docker creates a directory and shelve raises `IsADirectoryError` | mount a directory (`/var/lib/celery`) and pass `--schedule=/var/lib/celery/celerybeat-schedule` |
| B3 | **LuaLaTeX sandbox cannot run from a VM as written** | `backend.py:39` gates on `DEPLOY_TARGET=="modal"`; `modal_sandbox.py:502` passes `app=None`, and the SDK requires an App outside a Modal container; `modal` is **not in `requirements.lock`** | add a dedicated renderer selector, `App.lookup(..., create_if_missing=True)`, and pin `modal` in the lock |
| B4 | **Crash recovery drops from 5 min to 1 h; admin alerts never evaluate** | `reap_stuck_jobs_task` and `evaluate_alerts` are absent from `celery_app.py:329-393`; only the hourly cleanup terminalizes stuck jobs | add beat entries: reaper 60 s, admin alerts 300 s |
| B5 | **Compile admission is sized from Modal defaults** | `compile_admission.py:120-130` reads `compile_pool_options()` (min 2, buffer 2, max 10, 1 core, 2 GiB) | derive `max_in_flight` from `COMPILE_MAX_IN_FLIGHT` when not Modal |
| B6 | **`/health.commit_sha` is null** → release identity gate fails | `Dockerfile.prod` has no `ARG DEPLOY_SHA`; compose sets neither `DEPLOY_SHA` nor `BUILD_VERSION` | add `ARG DEPLOY_SHA` + `ENV`, and set it in compose from the release SHA |

Two further issues are not blockers but will bite on day one:

- **Worker topology**: compose runs one pool (`--concurrency=4`, **1 GiB** limit)
  across `latex,llm,combined,ats,cleanup,email`, while the compile contract needs
  **2 GiB**. Split a `latex`/`combined` worker at ≥2 GiB from the rest.
- **Localhost defaults**: `FRONTEND_URL`, `MINIO_ENDPOINT` and the OAuth callback
  URLs default to localhost and are not passed through compose. Share links break
  and production boot fails when integrations are configured.

### 7.2 Code changes (file:line)

| # | File:line | Change | Risk |
|---|---|---|---|
| 1 | `deployment_hold.py:84-87` | Require `DEPLOY_TARGET=modal` (or explicit `true`) for the held default; a VM production deploy must not be held | low |
| 2 | `render_engine/backend.py:39` | Replace the `DEPLOY_TARGET=="modal"` gate with `LATEXY_LUA_RENDER_BACKEND=modal_vm` (per compiler, default `auto`) | low |
| 3 | `render_engine/backend.py:112-115` | Pass a resolved Modal `App` into `create_modal_engine` | low |
| 4 | `render_engine/modal_sandbox.py:502` | Include the App in `Sandbox.create` options | low |
| 5 | `render_engine/deployment_preflight.py:33,40-41` | Accept a non-Modal runtime when the Lua selector is `modal_vm` | low |
| 6 | `celery_app.py:329-393` | Add `reap_stuck_jobs_task` (60 s) and admin-alert evaluation (300 s) | low |
| 7 | `compile_admission.py:120-130` | `COMPILE_MAX_IN_FLIGHT` override when not Modal | low |
| 8 | `api/job_routes.py:2523-2530` | Return `{"available": false, "reason": "not_modal"}` instead of a meaningless zero spawn snapshot | low |
| 9 | `api/job_routes.py:2509-2514` | Label compile capacity as Celery/VM, not a Modal pool | low |
| 10 | `workers/cleanup_worker.py:374-391` | Make Modal cancellation explicitly a no-op off-Modal (or use `control.revoke(terminate=True)`) | low |
| 11 | `workers/latex_worker.py:1950-1962` | Emit VM-appropriate CPU/memory span fields | low |
| 12 | `Dockerfile.prod` | `ARG DEPLOY_SHA` + `ENV DEPLOY_SHA` | low |
| 13 | `requirements.lock` | Add pinned `modal` (same version the platform certifies) | low |
| 14 | `docker-compose.prod.yml:307-308` | Beat schedule directory + `--schedule` | low |
| 15 | `docker-compose.prod.yml:212-278` | Split latex/combined worker (≥2 GiB) from llm/email/cleanup | medium |
| 16 | `docker-compose.prod.yml` | Add `DEPLOY_TARGET`, `MODAL_DEPLOYMENT_TRAFFIC_HOLD`, `DEPLOY_SHA`, `FRONTEND_URL`, `TEMP_DIR`, `LATEXY_RENDER_IMAGE_DIGEST`, `COMPILE_*`, `MODAL_LATEX_*` to all services | low |
| 17 | `scripts/backfill_template_assets.py` | Remove the Modal wrapper; expose a plain `python -m` entry point | low |
| 18 | `modal_app.py` | Keep as DR; add the `latexy-render-sandbox` app definition | low |
| 19 | `.github/workflows/deploy-vm.yml` (new) | Build → push GHCR (SHA tag) → migrate → rolling deploy → smoke | medium |
| 20 | `deploy/` (new) | cloud-init, compose override, nginx, certbot, backups, Makefile | low |
| 21 | `backend/test/` | Contract tests: schedule parity, renderer matrix, admission limits, hold default | low |

No application rewrite. No API contract change. No database migration.

### 7.3 Renderer cache consequences

| Backend | Fingerprint | Cacheable |
|---|---|---|
| `modal_vm` (Lua, kept) | `modal-vm-assets:<sha256>` | yes — **unchanged, cache preserved** |
| `native` (pdf/xe on VM) | image marker `engine_assets_fingerprint:<sha>` | yes, if the marker is identical in every image |
| `docker` (if chosen later) | `docker-image:<ref>` | **only** with a pinned `@sha256:` digest |

So: keep Lua on Modal → its cache survives. For pdf/xe, either rely on the baked
marker (stable across API and workers) or set `LATEXY_RENDER_IMAGE_DIGEST`. Do
**not** leave the default unpinned `texlive/texlive:latest` with the `docker`
backend — that silently disables exact-render caching entirely.

### 7.4 Environment variables that must change

```diff
 ENVIRONMENT=production
+DEPLOY_TARGET=local
+MODAL_DEPLOYMENT_TRAFFIC_HOLD=false
+DEPLOY_SHA=<release sha>
+FRONTEND_URL=https://latexy.xyz
+TEMP_DIR=/tmp/latexy-compile
+COMPILE_MAX_IN_FLIGHT=8
+MODAL_LATEX_MIN_CONTAINERS=0
+MODAL_LATEX_BUFFER_CONTAINERS=0
+MODAL_LATEX_MAX_CONTAINERS=8
+MODAL_LATEX_CPU=1
+MODAL_LATEX_MEMORY=2048
+LATEXY_LUA_RENDER_BACKEND=modal_vm
+MODAL_ENGINE_VM_CERTIFIED=true
+MODAL_ENGINE_VM_IMAGE_ID=im-...
+MODAL_ENGINE_VM_ASSETS_FINGERPRINT=<64 hex>
+MODAL_TOKEN_ID=...
+MODAL_TOKEN_SECRET=...
+MODAL_ENVIRONMENT=main
```


---

## 8. Infrastructure design

### 8.1 Sizing

| Profile | Nodes | Per node | Fits |
|---|---|---|---|
| A | 1 | 4 vCPU / 8 GiB | launch, ~5 compiles/s |
| B | 2 | 4 vCPU / 8 GiB | HA, rolling deploys |
| C | 2 | 8 vCPU / 16 GiB | 10k+ DAU |

Process budget per 4/8 node: nginx 0.05 · API 2×0.5 · worker 2.0 ·
beat 0.05 · exporters 0.3 → **~3.4 cores**, 4–5 GiB. Headroom for compile bursts.

Worker processes (queues are already routed in `celery_app.py`):

```bash
# API
uvicorn app.main:app --host 0.0.0.0 --port 8030 --workers 2 \
  --proxy-headers --forwarded-allow-ips='*'

# Worker — all queues, fair scheduling, late acks (already configured)
celery -A app.core.celery_app worker -O fair -l INFO -c 4 \
  -Q latex,llm,email,cleanup,ats,combined

# Scheduler — exactly one instance in the fleet
celery -A app.core.celery_app beat -l INFO
```

### 8.2 Network and TLS

- `api.latexy.xyz` A → DO Load Balancer (Let's Encrypt managed cert).
- LB → nodes on 80/443, health check `GET /health` every 10 s.
- Nodes: ufw allow 22 (your IP only), 80/443 from LB only.
- Keep `latexy.xyz` and `www` on Vercel. **Do not touch MX/SPF/TXT** (ImprovMX/Resend).
- WebSocket: nginx `proxy_read_timeout 3600s`, `Upgrade`/`Connection` headers.

### 8.3 Secrets

Source of truth stays out of git. Render at deploy from GitHub Actions secrets or
1Password CLI into `/srv/latexy/.env` (mode 600, owner `latexy`). Required groups:

- app: `DATABASE_URL`, `REDIS_URL`, `REDIS_PASSWORD`, `JWT_SECRET_KEY`,
  `API_KEY_ENCRYPTION_KEY`, `CORS_ORIGINS`, `DEPLOY_SHA`, `ENVIRONMENT=production`,
  `DEPLOY_TARGET=local`, `DEPLOYMENT_TRAFFIC_HOLD=false`
- storage: `MINIO_ENDPOINT`, `MINIO_ACCESS_KEY`, `MINIO_SECRET_KEY`, `MINIO_BUCKET`
- email: `RESEND_API_KEY`, `EMAIL_FROM`, `EMAIL_ENABLED=true`
- billing: `DODO_*`
- llm: provider keys (or BYOK only)
- render: `LATEXY_LUA_RENDER_BACKEND=modal_vm`, `MODAL_ENGINE_VM_*`,
  `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET`
- capacity: `COMPILE_MAX_IN_FLIGHT`, `COMPILE_ADMISSION_MAX_QUEUE_DEPTH`

### 8.4 Existing repository assets reused (no rebuild from scratch)

| Asset | Path | Use |
|---|---|---|
| Production compose stack | `docker-compose.prod.yml` | base for the VM override |
| Guarded startup + migrations | `scripts/self-host-up.sh` | deploy entrypoint |
| Self-host runbook | `docs/self-hosting.md` | operator documentation |
| nginx config + TLS layout | `nginx/nginx.conf`, `nginx/ssl/` | edge |
| Prometheus/Alertmanager/Tempo/Grafana | `monitoring/` | observability |
| Kubernetes manifests + HPA | `k8s/` | scale-out path (see below) |
| Smoke suite | `scripts/qa/production-launch-smoke.mjs` | acceptance gate |

**Why not k3s now.** `k8s/` already contains a complete manifest set (backend 3
replicas with probes, celery worker, HPA 2–8, migrations job, monitoring), so
Kubernetes is a genuine option:

| | Compose + LB (recommended) | k3s on 3 nodes |
|---|---|---|
| Cost | $134–144 | ~$185 |
| Ops surface | one compose file, one script | cluster upgrades, etcd, CNI |
| Autoscaling | vertical + add node | HPA (manifests ready) |
| Self-healing | restart policies | probes + rescheduling |
| Launch risk | low (path already exercised) | medium (never run in production) |

The k8s manifests are kept as the **documented scale-out path**: when sustained
load needs HPA, migrate the same images into `k8s/` on k3s. Nothing in this plan
prevents that.



### 8.5 Backups

| Data | Method | RPO |
|---|---|---|
| Neon Postgres | PITR (plan) + nightly `pg_dump` → Spaces | 24 h (dump), minutes (PITR) |
| Redis quota ledger | daily `DUMP`/JSON snapshot → Spaces | 24 h |
| S3/MinIO | versioning + lifecycle; cross-region copy if self-hosted | 0 |
| Node config | git (`deploy/`) + image tags | 0 |
| Whole node | DO weekly backups + snapshot before each release | 7 d |

Restore drill is part of acceptance (§10, gate G7).

---

## 9. Migration runbook (single cutover, parallel-run — not a phased rollout)

The migration happens **once**. Both stacks run in parallel beforehand; the switch
is one atomic frontend deployment.

### T-10 days — code and configuration

0. Land the §7.2 changes (1–17) on a branch with the contract tests; merge only
   after CI. This is the only application work in the migration.
1. Provision nodes from `deploy/cloud-init.yaml` (Docker, ufw, certbot, GHCR login).
2. Add `deploy/docker-compose.vm.yml` override: no local Postgres/Redis/MinIO;
   `DEPLOY_TARGET=local`; health checks; log rotation; restart policies.
3. Build and push `ghcr.io/sanskarpan/latexy-backend:<sha>` and `latexy-frontend:<sha>`.
4. Deploy the stack on node A. Run `alembic upgrade head` from the same image.
5. Point `api-staging.latexy.xyz` at node A. Run the full smoke suite.
6. Rehearse: compile (all 3 engines), optimize, ATS, cover letter, interview prep,
   GitHub import, conversion, auto-save, email, WS replay, Dodo webhook replay,
   admin metrics, `/health`, `/readyz`, `/jobs/health`.
7. Rehearse rollback (Vercel promote + Modal still live).

**Gate G1:** all smoke tests green on staging, p95 compile ≤ current p95.

### T-3 days — HA and data

8. Provision node B, attach both to the LB, verify health checks and WS through LB.
9. Configure backups, run a restore into a scratch Neon branch.
10. Load test: 50 concurrent compiles; verify admission queue, no 5xx, LB balance.

**Gate G2:** failover test — stop node A, confirm API continuity; restart.
**Gate G3:** restore drill passes.

### T-1 day — freeze

11. Deploy freeze; announce window.
12. Final Neon dump + Redis snapshot to Spaces.
13. Lower `api.latexy.xyz` TTL to 60 s (create the record now, pointing at the LB,
    so DNS is already propagated).
14. Pre-build the frontend with `NEXT_PUBLIC_API_URL=https://api.latexy.xyz` and
    `NEXT_PUBLIC_WS_URL=wss://api.latexy.xyz`, **staged, not promoted**.

**Gate G4:** staging suite green on the exact release SHA; images pinned by digest.

### T-0 — cutover (≈15 minutes)

15. Verify `api.latexy.xyz` serves the new backend from both nodes.
16. Promote the staged Vercel deployment → all clients move to the new API in one
    atomic step.
17. Run production smoke against `https://latexy.xyz` (real user path).
18. Watch for 60 minutes: error rate, p95 latency, queue depth, WS reconnects,
    payment webhook delivery, email delivery.

**Gate G5:** 60 min with no regression. Otherwise → rollback (§11).

### T+48 h — decommission Modal serving

19. Confirm zero traffic to the Modal web endpoint (logs/metrics).
20. `MODAL_LATEX_MIN_CONTAINERS=0`, stop the `latexy-backend` app.
21. Keep the app definition and images for DR; keep `latexy-render-sandbox`.
22. Update `docs/LAUNCH_CHECKLIST.md`: replace Modal drain/identity gates with VM
    equivalents (image digest, `DEPLOY_SHA`, LB health, backup freshness).

### T+7 days — review

23. Compare actual bill vs projection; right-size nodes.
24. Confirm cache hit rate unchanged (renderer identity preserved).
25. Post-mortem notes; update runbooks.

---

## 10. Acceptance gates (all must pass)

| Gate | Test | Pass criterion |
|---|---|---|
| G1 | Staging smoke suite | 100% required checks |
| G2 | Node failover | no 5xx, < 30 s disruption |
| G3 | Restore drill | data complete, < 30 min |
| G4 | Exact-SHA deploy | images by digest, `DEPLOY_SHA` matches |
| G5 | Production smoke | all required checks |
| G6 | Latency | p95 compile ≤ pre-migration p95 |
| G7 | Render cache | hit rate within 2% of pre-migration |
| G8 | Billing | Dodo webhook accepted, entitlement granted in test |
| G9 | Email | password reset delivered |
| G10 | WS | subscribe + replay + live event |
| G11 | 72 h soak | no memory growth, no restart loop |
| G12 | Traffic hold | authenticated request returns 200, not 503 |
| G13 | Scheduler | beat log shows all 14 entries; reaper runs within 60 s |
| G14 | Identity | `/health.commit_sha` equals the release SHA |

---

## 11. Rollback

**Instant (seconds):** promote the previous Vercel deployment. It still points at
the Modal endpoint, which stays deployed and warm for 48 h. No DNS change needed.

**Data:** Neon is shared by both stacks; no data rollback is required. Redis is
shared; Celery and Modal both read the same authority rows.

**Full:** `modal app deploy` the last known-good revision (workflow retained),
then re-promote the previous Vercel build.

Rollback is rehearsed at T-7 and again at T-1.

---

## 12. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| **B1** traffic hold defaults to held → 503 everywhere | certain if unfixed | **critical** | set the var and change the default (§7.1 B1); gate G12 |
| **B2** beat volume is a directory → beat dies silently | certain if unfixed | **critical** (no cron, no reaper) | directory mount + `--schedule` (§7.1 B2); gate G13 |
| **B3** `modal` missing from image → every Lua compile fails | certain if unfixed | **critical** | pin `modal` in the lock, `App.lookup` (§7.1 B3); gate G1 compiles all engines |
| **B4** reaper/alerts unscheduled → 1 h recovery, silent alerts | high if unfixed | high | add two beat entries (§7.1 B4); gate G13 |
| **B5** admission sized for Modal → over-admission/OOM | high if unfixed | high | `COMPILE_MAX_IN_FLIGHT` (§7.1 B5) |
| **B6** `commit_sha` null → release gate fails | certain if unfixed | medium | `ARG DEPLOY_SHA` (§7.1 B6); gate G14 |
| Worker OOM (1 GiB limit vs 2 GiB contract) | high if unfixed | high | split latex worker at ≥2 GiB (§7.1) |
| Lua sandbox needs Modal creds on the VM | certain | medium | scoped Modal token, `secrets=[]` inside sandbox, rotate quarterly |
| Single node outage (profile A) | medium | high | choose profile B for launch; or accept 15-min rebuild |
| Beat runs twice during failover | low | low | tasks are idempotent; pin beat to one node; add Redis lock |
| Frontend rebuild needed at cutover | certain | medium | stage build in advance; Vercel instant rollback |
| Secrets drift from Modal secrets | medium | high | render `.env` from one source; diff-check at deploy |
| Render cache cold after backend switch | medium | low | keep Lua on `modal_vm`; set `LATEXY_RENDER_IMAGE_DIGEST` for pdf/xe |
| Disk fills with compile workspaces | medium | medium | `/tmp` on a dedicated volume + hourly cleanup |
| DO region incident | low | high | snapshot rebuild in another region + Modal cold standby |
| Cost creep from vertical resize | low | low | monthly bill review; alert at $200 |

---

## 13. Open decisions

1. **Profile:** A (lean, $85–118) or **B (HA, $155–188, recommended)**.
2. **Provider:** DigitalOcean (recommended, $58/node) vs Hetzner EU (~$35/node,
   +90 ms to Neon) vs EC2 (~$88–152, ecosystem).
3. **Lua renderer:** keep on Modal (recommended) vs certify `runsc` on the VM now.
4. **Frontend:** stay on Vercel Pro (recommended) vs self-host on the same nodes.
5. **Timing:** cut over before or after the launch acceptance run. Migrating first
   invalidates the Modal-specific evidence gates; migrating after leaves December's
   ~$400 on the table.

---

## 14. Appendix — measured vs published inputs

**Measured (this workspace):**

- Modal actuals: `modal billing summary|report|rates`, `modal container list`,
  `Function.get_current_stats()`, 2026-12-08.
- Compile latency: `audit/latency/modal-bench-2026-11-30.json`.

**Vendor prices (verified 2026-12-08 from vendor pages/APIs):**

| Vendor | Source |
|---|---|
| DigitalOcean droplets | digitalocean.com/pricing/droplets |
| DigitalOcean LB | digitalocean.com/pricing/load-balancers ($12/mo, 1 node) |
| DigitalOcean Spaces | digitalocean.com/pricing/spaces-object-storage ($5/mo, 250 GiB) |
| DigitalOcean Managed PG | digitalocean.com/pricing/managed-databases ($15.15/mo smallest + storage) |
| Linode | api.linode.com/v4/linode/types |
| Hetzner | hetzner.com/cloud/regular-performance, /general-purpose |
| OVHcloud | us.ovhcloud.com/public-cloud/prices |
| AWS EC2 | AWS on-demand price feed, us-east-1, published 2026-12-07 |
| AWS Savings Plans | AWS Compute Savings Plan price feed |
| AWS EBS/ALB/IPv4/NAT | aws.amazon.com/ebs, /elasticloadbalancing, /vpc pricing |
| AWS Fargate | aws.amazon.com/fargate/pricing |
| AWS RDS | AmazonRDS us-east-1 price list (db.t4g.micro $0.016/hr) |
| AWS S3 | S3 us-east-1 price list ($0.023/GB-mo, $0.09/GB egress) |
| GCP Compute | cloud.google.com/products/compute/pricing/general-purpose |
| GCP Cloud Run | cloud.google.com/run/pricing |
| Azure | prices.azure.com retail prices API (B4ms $0.166/hr) |
| Fly.io | fly.io/pricing.md, docs.fly.io/about/pricing |
| Railway | railway.com/pricing |
| Neon | neon.com/pricing (updated 2026-12-07): Free; Launch $0.106/CU-hr + $0.35/GB |
| Upstash | upstash.com/pricing/redis: $0.20 per 100K commands |
| Cloudflare R2 | developers.cloudflare.com/r2/pricing: $0.015/GB, $0 egress |
| Backblaze B2 | backblaze.com/cloud-storage/pricing: $6.95/TB-mo |
| Modal | modal.com/pricing + `modal billing rates` |

**Verification gaps (do not rely on these):**

- **Vultr**: every pricing page returns a Cloudflare challenge; the plans API
  requires auth. No Vultr number is quoted anywhere in this plan.
- **GCP region attribution**: rates read from embedded pricing JSON; the exact
  per-region block is inferred, so treat the rate as verified and the region label
  as high confidence.
- **AWS EBS gp3 $0.08/GB-mo** comes from the EBS page's own us-east-1 worked
  example, not a machine-readable table.
- **Hetzner Cost-Optimized (CX/CAX)** is marked "not available" on the vendor page;
  the plan uses CPX only.

