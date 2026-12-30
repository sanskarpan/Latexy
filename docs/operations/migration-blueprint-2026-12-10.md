# Latexy migration blueprint and owner resource request

**Date:** 2026-12-10  
**Status:** decision made; execution blocked on host, DNS, frontend and secret inputs  
**Machine-readable manifest:** [migration-resource-request-2026-12-10.json](./migration-resource-request-2026-12-10.json) · [YAML](./migration-resource-request-2026-12-10.yaml)  
**Detailed runbook:** [migration-plan-2026-12-08.md](./migration-plan-2026-12-08.md)  
**Provider decision:** [migration-decision-2026-12-09.md](./migration-decision-2026-12-09.md)

## 1. Executive summary

Move every always-on backend process off Modal's per-second billing and onto one flat-rate Hostinger KVM 4 in the US East. Keep only the untrusted LuaLaTeX sandbox on Modal, because that is the one capability that genuinely needs Modal's gVisor-class VM boundary and scale-to-zero behaviour.

| Layer | Where it runs after migration | Why |
|---|---|---|
| FastAPI API, WebSocket, Celery workers, Celery beat, schedulers, Caddy | **Hostinger KVM 4 VM** | Always-on, I/O-bound; flat monthly price is cheaper and predictable. |
| LuaLaTeX compile sandbox | **Modal** (only) | Untrusted TeX execution, certified image, `block_network`, no app secrets, scale-to-zero. |
| Neon Postgres, Upstash Redis, Cloudflare R2, Vercel Pro, Resend, OpenRouter, OAuth, Dodo, PostHog/Sentry | **External managed services** | Already managed; no reason to self-host or move. |

Target all-in run rate: **~$66–119/month on the 24-month promo**, **~$82–135/month at renewal**. The exact saving depends on the post-tuning Modal run rate; the structural win is removing the per-second API/worker floor and making the bill predictable.

## 2. What stays on Modal, and what leaves

### 2.1 Modal — one app only

| Item | Specification |
|---|---|
| App | `latexy-render-sandbox` (dedicated compile app) |
| Runtime | `modal.Sandbox` with `vm_runtime=True`, certified image `im-mF0rpCXgH2MBjw3TKMYXEf`, asset fingerprint `db98401d…` |
| Resources | `min_containers=0`, `buffer_containers=0`, `max_containers=8`, `cpu=1`, memory 2 GiB, scale-down 60 s |
| Network | `block_network=True`; no database, Redis, R2 or OAuth secrets inside the sandbox |
| Caller | VM worker calls the sandbox through a scoped Modal token or a narrow compile-bridge endpoint |
| Cost | ~$0.0004–0.0016 per compile; ~$5–20/month at current volume |
| Why keep | The certified VM boundary, renderer identity and render-cache fingerprint are Modal-specific and already validated. |

### 2.2 VM — everything always-on

| Process | Purpose | Budget |
|---|---|---|
| Caddy | TLS, reverse proxy, WebSocket upgrade | 0.05 core / 128 MiB |
| API | FastAPI + WebSocket, 2 uvicorn workers | 1.0 core / 2 GiB |
| `worker_default` | default, cleanup, email, auto-save, reaper | 4 concurrency / 1.0 core / 2 GiB |
| `worker_llm` | LLM, cover letter, interview prep, career | 2 concurrency / 0.5 core / 1 GiB |
| `worker_ats` | ATS analysis | 2 concurrency / 0.5 core / 1 GiB |
| `worker_converter` | document conversion | 2 concurrency / 0.5 core / 1 GiB |
| `worker_orchestrator` | resume optimization + compile bridge | 2 concurrency / 1.0 core / 2 GiB |
| `beat` | 14 Celery beat schedules | 0.05 core / 256 MiB |
| `backup_timer` | nightly `pg_dump` + config snapshot | 0.05 core / 256 MiB |

Measured process budget: **~3.4 cores, 4–5 GiB**. A 4 vCPU / 16 GiB host leaves headroom for bursts and page cache; a 2 vCPU / 8 GiB host would be over-subscribed at peak.

### 2.3 External — unchanged

| Service | Current role | Plan | Estimated monthly |
|---|---|---|---:|
| Neon Postgres | primary database | Launch (usage-based) | $15–22 |
| Upstash Redis | Celery broker/cache | Pay-as-you-go | ~$8 (3.88M commands/month) |
| Cloudflare R2 | PDFs and artifacts | Standard | $0–2 |
| Vercel Pro | Next.js frontend | Pro | $20 |
| Resend | transactional email | Free or Pro | $0–20 |
| OpenRouter | platform LLM (GPT-6 Luna) | Pay-as-you-go | $5–15 |
| OAuth providers | GitHub, Google, Google Drive, Dropbox, Zotero, Mendeley | Free | $0 |
| Dodo | payments | Live | transaction fees only |
| PostHog / Sentry | analytics/errors | Existing | $0–30 |

## 3. Host decision and price

**Chosen: Hostinger KVM 4, 24-month Cyber Week promo.**

| Item | Value |
|---|---|
| vCPU | 4 |
| RAM | 16 GiB |
| Disk | 200 GB NVMe |
| Bandwidth | 16 TB |
| Backups | Free weekly + one manual snapshot |
| Location | Boston or Asheville, US East (close to Neon US East) |
| OS | Ubuntu 24.04 LTS |
| Promo price | **$12.99/month**, 24 months prepaid, **$311.76 today** |
| Renewal | **$28.99/month** after 24 months |
| Commitment | 24 months; promo ends with Cyber Week |

Alternatives if a long prepay is not acceptable:

| Provider | Plan | All-in monthly | Note |
|---|---|---:|---|
| Vultr | Regular Performance 4 vCPU / 8 GiB | ~$48 | No commitment; 160 GB SSD; US East. |
| DigitalOcean | Basic 4 vCPU / 8 GiB | ~$57.60 | Best ecosystem/docs; 160 GB SSD. |
| Hostinger | KVM 2 (2 vCPU / 8 GiB) | $8.79 promo / $14.99 renewal | Only if worker concurrency is cut and traffic is low; not recommended for the measured budget. |

**Cheapest and best:** KVM 4. The $4.20/month promo difference over KVM 2 buys 2× vCPU and 2× RAM, which the measured 3.4-core process budget actually needs.

## 4. Cost model

| Line | Promo / month | Renewal / month | Notes |
|---|---:|---:|---|
| Hostinger KVM 4 | $12.99 | $28.99 | $311.76 prepaid for 24 months |
| Modal LuaLaTeX sandbox | $10 | $10 | $5–20 range; scale-to-zero |
| Neon Launch | $19 | $19 | $15–22 typical; confirm current plan |
| Upstash Redis | $8 | $8 | 3.88M commands/month |
| Cloudflare R2 | $1 | $1 | $0–2; free tier likely |
| Vercel Pro | $20 | $20 | Per user |
| Resend | $0 | $0 | Free up to 3,000/month; Pro $20 |
| OpenRouter GPT-6 | $10 | $10 | $5–15 estimate |
| PostHog / Sentry | $0 | $0 | Existing free tiers |
| **Total** | **~$81** | **~$97** | Range: **$66–119 promo / $82–135 renewal** |

Current measured Modal bill: **$78.95 metered / $48.46 billed** for 2026-12-01 → 2026-12-10, including the pre-tuning period. External services add roughly $60–90/month. The migration is not a claim that today's post-tuning bill is $450; the earlier $450–530/month figure was the pre-tuning run rate. The migration removes the per-second API/worker floor and makes the run rate flat.

## 5. Resources required from you

### P0 — blocks the migration

| # | Resource | Exact specification | Accepted format |
|---|---|---|---|
| 1 | Hostinger KVM 4 | 4 vCPU / 16 GiB / 200 GB NVMe / 16 TB; Ubuntu 24.04; Boston or Asheville; hostname `latexy-api-01`; 24-month promo $311.76 | **A:** `HOSTINGER_API_TOKEN=<token>` with VPS read/write. **B:** `VM_IP=<ipv4>`, `SSH_USER=root`, `SSH_PORT=22`, `SSH_AUTH=password|key`, `SSH_PRIVATE_KEY_PATH=<path>` |
| 2 | Cloudflare DNS | `api.latexy.xyz` A → `<VM_IP>`, TTL 60, proxy **off**; keep `latexy.xyz` and `www` on Vercel | `CLOUDFLARE_API_TOKEN` with `Zone:Read` + `DNS:Edit`, or manual dashboard change |
| 3 | Vercel production env | `NEXT_PUBLIC_API_URL=https://api.latexy.xyz`; `NEXT_PUBLIC_WS_URL=wss://api.latexy.xyz`; keep `BETTER_AUTH_URL=https://latexy.xyz` | `VERCEL_TOKEN` with project env write, or manual Vercel settings |
| 4 | OAuth callbacks | GitHub `https://api.latexy.xyz/github/callback`; Google Drive `https://api.latexy.xyz/google-drive/callback`; Dropbox `https://api.latexy.xyz/dropbox/callback`; Zotero `https://api.latexy.xyz/zotero/callback`; Mendeley `https://api.latexy.xyz/mendeley/callback`. Do **not** change Better Auth login callbacks on `latexy.xyz/api/auth/callback/*`. | Admin access to each app, or manual updates |
| 5 | Modal compile access | Scoped token for the VM to invoke `latexy-render-sandbox`, or approve a compile-bridge HMAC secret | `MODAL_TOKEN_ID` + `MODAL_TOKEN_SECRET` (environment `main`, app `latexy-render-sandbox` only), or `MODAL_COMPILE_URL` + `MODAL_COMPILE_HMAC_SECRET` |
| 6 | Resend | `RESEND_API_KEY=re_...`; `RESEND_WEBHOOK_SECRET=whsec_...`; `EMAIL_FROM=noreply@latexy.xyz` | Secure secret prompt, or a new Resend key with sending access |
| 7 | Auth secrets | `BETTER_AUTH_SECRET`, `JWT_SECRET_KEY`, `API_KEY_ENCRYPTION_KEY` (32-byte URL-safe base64) | Confirm the existing local `.env` values match production, or provide via secure prompt |
| 8 | Neon | Pooled `DATABASE_URL` + direct `DATABASE_URL_DIRECT` for migrations | Existing project credentials, or permission to read them |
| 9 | Upstash | `rediss://` broker/cache URL with TLS | Existing credentials, or permission to read them |
| 10 | Cloudflare R2 | S3 endpoint, access key, secret, bucket `latexy`, public URL if used | Permission to export the `latexy-storage` Modal secret, or provide values |
| 11 | Dodo live | `DODO_MODE=live`, live API key, webhook key, business ID, product IDs | Permission to export `latexy-live-billing`, or provide via secure prompt |
| 12 | OAuth secrets | Client IDs/secrets for GitHub, Google, Google Drive, Dropbox, Zotero, Mendeley | Permission to export `latexy-oauth`, or provide via secure prompt |
| 13 | OpenRouter | `OPENAI_API_KEY=sk-or-v1-...`; base URL; model `openai/gpt-6-luna`; max tokens 4000 | Confirm the existing key is production, or create a dedicated key with a spend cap |

### P1 — needed for full parity

| Resource | Exact specification | Format |
|---|---|---|
| PostHog / Sentry | `POSTHOG_API_KEY`, `POSTHOG_HOST`, `SENTRY_DSN` if used | Existing secret export |
| Backup destination | R2 bucket prefix or Neon PITR only | Confirm the backup target |

### P2 — cleanup

| Resource | Exact specification | Format |
|---|---|---|
| GitHub test repo | Delete `sanskarpan/latexy-e2e-sync-20261208` | `gh auth refresh -h github.com -s delete_repo`, or manual delete |

## 6. Audit inputs still required

| Audit row(s) | What is needed | Format |
|---|---|---|
| `POST /apply/greenhouse`, `POST /apply/lever` | Sandbox/test posting URLs + API keys, or permission to submit a synthetic application | `GH_SANDBOX_JOB_URL`, `GH_SANDBOX_API_KEY`, `LEVER_SANDBOX_JOB_URL`, `LEVER_SANDBOX_API_KEY` |
| 2 student-verification rows | Mailbox/alias that can receive the verification email, or admin permission to mint a token | `STUDENT_TEST_EMAIL=<alias>` + mailbox access |
| `POST /billing/validate-coupon` | Dodo coupon code or dashboard access | `DODO_COUPON_CODE=<code>` |
| `POST /email/webhooks/resend` | Dedicated Resend test alias + API key | `RESEND_TEST_EMAIL=<alias>` |
| 5 billing reconciliation rows | Five Dodo test-mode event IDs or test-mode dashboard access | `DODO_TEST_EVENT_IDS=<id1>,<id2>,<id3>,<id4>,<id5>` |
| `POST /career/analyze` | Approve the VM cutover (or a Modal release carrying #2477) | Approval only |

## 7. Migration plan (phases and gates)

| Phase | Work | Duration | Downtime | Gate / rollback |
|---|---|---|---|---|
| P0 | Preflight: merge B1–B6 code fixes, build images, order VM | 1–2 days | none | CI green; images built; stay on Modal |
| P1 | Provision and harden VM: Ubuntu, SSH keys, UFW 22/80/443, Docker, Caddy, swap, time sync | 30–60 min | none | destroy VM |
| P2 | Deploy compose, run Alembic, start API/workers/beat | 45–90 min | none (shadow hostname) | `/health`, `/readyz`, `/jobs/health` 200; stop compose |
| P3 | Shadow verification: login, compile bridge, conversion, AI, OAuth, Dodo replay, Resend | 2–4 h | none | keep Modal live |
| P4 | DNS + Vercel cutover: TTL 60, switch A record, update env, redeploy | 5–15 min | 0–5 min | DNS back to Modal; Vercel promote previous |
| P5 | Production verification: smoke tests + audit rows | 60 min | none | DNS/Vercel rollback |
| P6 | Decommission Modal serving; keep compile sandbox and cold standby | T+48 h | none | keep Modal standby 7 days |
| P7 | Rotate secrets, stop old apps, review bill | T+7 days | none | n/a |

**Rollback:** switch `api.latexy.xyz` back to the Modal endpoint and promote the previous Vercel deployment. Neon and Upstash are shared by both stacks, so no data rollback is needed. Keep the Modal app warm for 48 hours after cutover.

**Compile bridge:** the VM must not receive broad Modal credentials. Prefer a narrow compile-bridge endpoint authenticated with HMAC, or a Modal token scoped to `main`/`latexy-render-sandbox`. The sandbox itself runs with `block_network=True` and no application secrets.

## 8. Exact reply format

Copy this block, fill the values, and send it back (or use the secure secret prompt for the secret fields):

```yaml
hostinger:
  choice: kvm-4
  term: 24-months
  location: boston            # or asheville
  auth: api-token             # or ssh
  api_token: "<HOSTINGER_API_TOKEN>"
  # ssh alternative:
  # vm_ip: "<ipv4>"
  # ssh_user: root
  # ssh_port: 22
  # ssh_auth: password       # or key
  # ssh_password: "<password>"
  # ssh_private_key_path: "<path>"

cloudflare:
  mode: api-token             # or manual
  api_token: "<CLOUDFLARE_API_TOKEN>"

vercel:
  mode: api-token             # or manual
  api_token: "<VERCEL_TOKEN>"

oauth_callbacks:
  mode: admin                 # or manual
  providers: [github, google-drive, dropbox, zotero, mendeley]

modal:
  compile_access: scoped-token # or hmac-bridge
  token_id: "<MODAL_TOKEN_ID>"
  token_secret: "<MODAL_TOKEN_SECRET>"
  # or:
  # compile_url: "https://..."
  # compile_hmac_secret: "<secret>"

secrets:
  resend_api_key: "<re_...>"
  resend_webhook_secret: "<whsec_...>"
  email_from: "noreply@latexy.xyz"
  confirm_auth_secrets_match_production: true
  neon_url_available: true
  upstash_url_available: true
  r2_export_from_modal: true
  dodo_export_from_modal: true
  oauth_export_from_modal: true
  openrouter_key_is_production: true

audit:
  ats_greenhouse_job_url: "<url>"
  ats_greenhouse_api_key: "<key>"
  ats_lever_job_url: "<url>"
  ats_lever_api_key: "<key>"
  student_test_email: "<alias>"
  dodo_coupon_code: "<code>"
  resend_test_email: "<alias>"
  dodo_test_event_ids: ["<id1>", "<id2>", "<id3>", "<id4>", "<id5>"]
```

## 9. Open questions

1. Is the 24-month Hostinger prepay acceptable, or do you prefer Vultr/DO with no commitment?
2. What is the current Neon plan and monthly bill?
3. Is Upstash on pay-as-you-go or a fixed plan?
4. How many transactional emails/month does Resend send?
5. Should the OpenRouter key be rotated to a dedicated production key with a spend cap?
6. Do you want a scoped Modal token for the VM, or a compile-bridge HMAC endpoint?
7. Can you provide Dodo live/test dashboard access for the remaining billing rows?

## 10. Current status snapshot

- Production API is healthy on `29469448` with the live OpenRouter GPT-6 Luna model.
- Audit inventory: **624 tested / 12 blocked**.
- Merged: #2469, #2473, #2474, #2477, #2479, #2475.
- Open: #2478 (provider-prefix fix, forward-compat), #2476 (`/jobs/health` parallelization, behind `main`).
- Migration is blocked only on the P0 owner inputs above.
