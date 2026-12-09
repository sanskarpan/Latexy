# Backend hosting decision — 2026-12-09

**Status:** decision + immediate cost action. Execution is blocked on host and
secret access.
**Supersedes:** the provider recommendation in
`migration-plan-2026-12-08.md` after re-checking current prices.

## 1. Immediate action already taken

The Modal compile pool was the entire cost problem. It is now scaled to zero:

- `MODAL_LATEX_MIN_CONTAINERS=0`
- `MODAL_LATEX_BUFFER_CONTAINERS=0`
- `MODAL_LATEX_CPU=1`
- `MODAL_LATEX_MAX_CONTAINERS=8`

Released as `29469448` on app `ap-dRKQAikU7PvkMWnojUxDTT`. The API container
remains warm at `min_containers=1` for availability; compiles cold-start on
demand. This removes the ~13-core idle floor while the migration is built.

Modal billing on 2026-12-09 before the change: **$77.03 metered / $46.59 billed**
month-to-date. The previous steady-state run rate was ~$0.735/hour.

## 2. What should stay on Modal

Only the **untrusted LuaLaTeX sandbox** (Modal Sandbox with the certified
credential-free micro-VM) is a genuine Modal-specific capability. It scales to
zero and costs roughly **$5–15/month** at launch volume.

Everything else moves to the VM:

- FastAPI API and WebSocket
- Celery workers and beat
- LLM/ATS/orchestrator jobs
- Scheduled maintenance
- Compile orchestration (the actual TeX sandbox stays on Modal)

Managed services stay unchanged: **Neon Postgres (us-east-1)**, **Upstash
Redis**, **Cloudflare R2**, **Vercel Pro** frontend.

## 3. Provider comparison (4 vCPU / 8 GiB, US East, verified 2026-12-09)

| Provider | Plan | Compute | Backups | All-in/month | Notes |
|---|---|---:|---:|---:|---|
| **Hostinger** | **KVM 4** | **$12.99 promo / $28.99 renewal** | Free weekly + snapshot | **$12.99–28.99** | **4 vCPU / 16 GiB / 200 GB NVMe / 16 TB**, US Boston or Asheville. Best value if the promo applies. |
| Vultr | Regular Performance 4/8 | $40 | $8 (20%) | **$48** | Cheapest credible no-commitment US option; 160 GB SSD, 4 TB transfer. |
| Vultr | High Performance 4/8 | $48 | $9.60 | $57.60 | NVMe; same price as DO. |
| **DigitalOcean** | Basic 4/8 | $48 | $9.60 (20%) | **$57.60** | Best docs/ecosystem; 160 GB SSD, 5 TB transfer. |
| Akamai/Linode | 8 GB | $48 | $10 | $58 | Comparable to DO; fewer regions. |
| Hetzner | CPX31 Ashburn | ~$68 | ~$14 | ~$82 | US region is ~2x the EU price. |
| Hetzner | CPX32 EU | ~$33 | ~$6 | ~$40 | Cheapest credible overall, but +90 ms to Neon us-east. |
| OVHcloud | d2-8 | $25.53 | ~$3 | ~$28 | Burstable, 50 GB disk; not production-grade. |
| Fly.io | performance-2x 4/4 | $66 | $3 | ~$69 | Only 4 GiB. |
| Railway | 4/8 | $160 | — | $160 | Per-vCPU pricing. |
| AWS EC2 | c7g.xlarge 4/8 | $105.85 | ~$8 | ~$113 | On-demand; more expensive than DO. |
| GCP | e2-standard-4 4/16 | ~$98 | ~$4 | ~$102 | No 4/8 shape. |
| Azure | B4ms 4/16 | ~$121 | ~$4 | ~$125 | Most expensive. |
| Oracle Cloud | Always Free A1 4/24 | $0 | $0 | $0 | Free but capacity/termination risk; staging only. |

**Recommendation: Hostinger KVM 4 in Boston or Asheville (US East).** It gives
4 vCPU / 16 GiB / 200 GB NVMe / 16 TB transfer plus weekly backups and a snapshot
for **$12.99/month on the 24-month promo** (renewal $28.99/month). It is cheaper
than Vultr/DO at the same or better shape. Choose Boston/Asheville, not Phoenix,
to stay close to Neon us-east-1. If the promo is unavailable or a long commitment
is unwanted, fall back to **Vultr Regular 4/8 at $48/month all-in** or
**DigitalOcean 4/8 at $57.60/month**.

Do **not** choose Hetzner EU unless Neon is moved to Europe; the extra RTT is on
every database-backed request. Do not use OVH/Contabo/Netcup for production at
launch.

## 4. Target all-in cost

| Item | Monthly |
|---|---:|
| Hostinger KVM 4 (promo / renewal) | $12.99–28.99 |
| Modal LuaLaTeX sandbox (scale-to-zero) | $5–15 |
| Vercel Pro | $20 |
| Neon Postgres | $0–19 |
| Upstash Redis | $1–5 |
| Cloudflare R2 | $1–5 |
| **Total** | **~$40–93** |

Against the current ~$450–530/month Modal configuration, this is roughly
**$360–490/month saved**. Hostinger's weekly backups and one snapshot are
included, so no separate backup line is needed for the stateless VM.

## 5. Cutover shape

1. Provision Vultr 4/8, Ubuntu 24.04, Docker + Compose, 2 GB swap.
2. Deploy `backend`, `celery-worker`, `celery-beat` and Caddy/nginx on the VM.
   Do not run Postgres/Redis/MinIO/frontend there; use Neon, Upstash, R2 and
   Vercel.
3. Set `DEPLOY_TARGET=local`, `LATEXY_LUA_RENDER_BACKEND=modal_vm`, and the Modal
   token/VM image variables. Keep the LuaLaTeX sandbox on Modal.
4. Point `api.latexy.xyz` at the VM, issue TLS, and verify `/health`, `/readyz`,
   `/jobs/health`, WebSocket, one cold compile and one warm compile.
5. Update provider callbacks and webhooks from the Modal hostname to
   `https://api.latexy.xyz/...`:
   GitHub, Google Drive, Dropbox, Zotero, Mendeley, Dodo, Resend.
6. Update Vercel `NEXT_PUBLIC_API_URL=https://api.latexy.xyz` and
   `NEXT_PUBLIC_WS_URL=wss://api.latexy.xyz`; redeploy.
7. Keep the Modal app as cold standby for 48 hours; then stop it.

## 6. Blockers to execute

- **Host access:** order Hostinger KVM 4 in Boston/Asheville (Ubuntu 24.04), then
  provide the public IP + SSH user/key/password. A Hostinger API token also works
  if it exposes VPS creation.
- **Production secrets:** `DATABASE_URL`, `REDIS_URL`, `JWT_SECRET_KEY`,
  `BETTER_AUTH_SECRET`, `API_KEY_ENCRYPTION_KEY`, `OPENAI_API_KEY`, `DODO_*`,
  `RESEND_API_KEY`, R2/MinIO keys, and the five OAuth client secrets. Modal
  secrets are opaque and cannot be read back; they must come from the provider
  dashboards or a secret manager.
- **DNS control:** `api.latexy.xyz` A/AAAA record and TLS.
- **Vercel access:** frontend env change and redeploy.

Without the host and secrets, no cutover can start.
