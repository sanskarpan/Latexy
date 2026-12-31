# Latexy current handoff

Last reconciled: 2026-12-30. This is the canonical handoff; dated handoff files
are historical snapshots.

## Production topology

- Frontend: Next.js on Vercel at `https://latexy.xyz`.
- Backend: FastAPI and workers on Modal at
  `https://sanskarpandey2004--latexy-backend-fastapi-app.modal.run`.
- Data services: Neon Postgres, dedicated Redis connections, and Cloudflare R2
  storage. Configuration values live in provider/repository secrets, never in
  this document.

Current state at reconciliation (2026-12-30):

- `origin/main` was `b465f7b36c8f54d6470e3350fc2343695689da38`.
- Frontend `/api/deployment-identity` returned `b465f7b3…` with source `vercel`.
- Frontend delivery is automatic after a merge to `main`. Backend delivery
  through `.github/workflows/deploy-modal.yml` is also green again after main
  CI: recent runs conclude successfully (for example run `52670547895` for
  `b465f7b3`, 2026-12-30). Some recent automatic runs are skipped by the
  stale-head guard when `main` advances; check that the deploy and health steps
  actually executed, or verify the exact serving SHA, before treating a green
  conclusion as deployment evidence. The last run that executed deploy and
  health verification was manual dispatch `48247744494` for `29469448` on
  2026-12-09.
- The 2026-11-18 backend drift (`4b0729f3` 16 commits behind `19d11cea`), stale
  cutover approvals, red deployment workflow, and `MODAL_REDIS_HANDOVER_ID` trap
  are historical and superseded. The release/recovery procedure remains in
  [RELEASE-RUNBOOK-2026-11-18.md](RELEASE-RUNBOOK-2026-11-18.md); its dated
  state notes are historical even though the procedure is retained.

Delivery sequence after a merge to `main`:

1. `.github/workflows/ci.yml` validates the exact main revision.
2. Vercel's GitHub integration builds and deploys that revision.
3. `.github/workflows/deploy-modal.yml` runs after successful main CI, checks
   out the CI-validated SHA, and performs the initial held cutover: the
   operator-pointer gate, migration, rolling Modal deploy, and health checks.

The Modal workflow also supports manual dispatch with an explicit ref and
`traffic_mode`. Automatic deployments remain held; releasing an already-held
candidate requires an explicit manual `traffic_mode=release`. A local `modal
deploy` is unsupported for production. Direct Modal source imports
default to held traffic, and an unheld production import requires the exact
workflow-approved SHA. Local `modal serve` remains available with an explicit
`MODAL_ENVIRONMENT=dev` and `MODAL_DEPLOYMENT_TRAFFIC_HOLD=false`.

The migration gate is a trusted operator-pointer gate, not verified external
drain evidence. It checks candidate-SHA equality, App ID format/equality, a
completion timestamp no more than 300 seconds old, a nonempty reference, and
read-only current Modal App identity/state. An arbitrary nonempty reference and
recent timestamp can pass those pointer checks when the named App is stopped.
The workflow does not fetch or authenticate the referenced material, establish
that the external procedure happened, or verify queued/in-flight work. A
separately authorized drain/recovery procedure and production change freeze
must be independently verified before setting the pointer variables and
allowing migration. The workflow never stops the App; Modal's stopped state
does not prove queued or in-flight work has settled. Automatic post-CI runs fail
closed when pointer fields are absent or stale, or the live App checks fail.
Use manual dispatch only after the external prerequisites are verified.
The release phase skips the old-App pointer/state gate and Alembic migration;
it requires the exact release-approved candidate to be currently deployed in
held mode with fresh health checks before redeploying that same candidate with
the hold disabled.

The 2026-11-18 setup-specific warnings (stale approvals naming `4b0729f3`,
2026-11-02 drain variables, and `MODAL_REDIS_HANDOVER_ID`) are historical. The
repository variables now name the 2026-12-09 release `29469448…`, and
`MODAL_REDIS_HANDOVER_ID` is unset. Use
[RELEASE-RUNBOOK-2026-11-18.md](RELEASE-RUNBOOK-2026-11-18.md) as the procedure,
not as current state evidence, and verify live values before dispatch.

## Development and verification

Use [local-dev.md](local-dev.md) for prerequisites and multi-worktree details.
The normal hybrid stack is:

```bash
./scripts/dev.sh infra
./scripts/dev.sh app
./scripts/dev.sh status
```

Slot 1 serves FastAPI on `http://localhost:8030` and Next.js on
`http://localhost:5180`; later slots increment both ports. Before claiming a
change complete, select checks proportional to its risk and include a live
browser flow for user-facing work. The full merge contract is:

1. Reproduce the defect and create a focused GitHub issue.
2. Branch from current `main`; keep one file per commit where practical.
3. Run the smallest relevant tests plus type/lint/build checks for affected
   packages, then the relevant local E2E flow.
4. Open a focused PR and wait for every required check. Duplicate push/PR runs
   may appear; both must be green when present.
5. Merge only after a clean mergeability check.
6. Verify the new exact main SHA in CI, the Vercel deployment, and the automatic
   Modal workflow.
7. Exercise the deployed behavior at `latexy.xyz` and recheck backend health.
8. Record exact-SHA evidence on the issue/epic; close only when all operational
   dependencies are actually satisfied.

Do not commit generated Playwright reports, incremental TypeScript build files,
local `.env` data, or unrelated dirty-worktree artifacts.

## Current remediation tracker and external blockers

GitHub issue [#1621](https://github.com/sanskarpan/Latexy/issues/1621) is the
active P0-P3 remediation epic. Query GitHub for live status instead of copying
issue totals into this file.

Known operator-only blockers at reconciliation time (details in
[LAUNCH_CHECKLIST.md](LAUNCH_CHECKLIST.md#2026-12-30-reconciliation)):

- [#1628](https://github.com/sanskarpan/Latexy/issues/1628): Redis capacity
  monitoring/guard code shipped in PR #1659, but production capacity monitoring
  remains `unconfigured` until an operator installs the read-only Upstash
  management credentials and verifies `/health` and the capacity metrics.
- [#1668](https://github.com/sanskarpan/Latexy/issues/1668): the TUI trusted npm
  publishing workflow exists (PR #1669), but the npm package must be bound once
  to that GitHub Actions publisher and the `tui-v1.0.5` tag released (the old
  `tui-v1.0.4` tag predates headless support). Registry latest remains `1.0.3`;
  source is `1.0.5`.
- [#1670](https://github.com/sanskarpan/Latexy/issues/1670): TUI production
  defaults and headless optimize, ATS, status, and list support shipped in PRs
  #1667/#1671; user delivery is blocked on #1668.
- [#1713](https://github.com/sanskarpan/Latexy/issues/1713): GitHub
  secret-scanning non-provider patterns and validity checks are disabled;
  repository PATCH attempts do not persist on the current personal-account plan.
  Enable them after moving to an eligible organization/Secret Protection plan.

Residual risk: [#1683](https://github.com/sanskarpan/Latexy/issues/1683) was
closed by owner direction on 2026-10-31 with rotation waived and no rotation
performed; old values remain in git history. That is risk acceptance, not a
security-verification pass. Historical 2026-11-18 launch blockers are retained
in the dated sections of [LAUNCH_CHECKLIST.md](LAUNCH_CHECKLIST.md).

Never put the missing provider credentials or replacement account passwords in
GitHub, tracked documentation, or chat transcripts. Confirm external changes by
capability/status only.

## Fast state checks

```bash
git fetch origin main
git status --short
git rev-parse HEAD origin/main
gh variable list --repo sanskarpan/Latexy
gh variable list --repo sanskarpan/Latexy --env Production
gh run list --workflow ci.yml --branch main --limit 5
gh run list --workflow deploy-modal.yml --branch main --limit 5
gh issue view 1621
gh pr list --state open
```

Production identities and health (PowerShell):

```powershell
$base = "https://sanskarpandey2004--latexy-backend-fastapi-app.modal.run"
$health = Invoke-RestMethod "$base/health"
$health | Select-Object status, commit_sha, database, redis, redis_cache, storage, redis_capacity, redis_binding_fingerprint | Format-List
curl.exe -sS -o NUL -w "readyz=%{http_code}`n" "$base/readyz"
Invoke-RestMethod "$base/jobs/health"
Invoke-RestMethod "https://latexy.xyz/api/deployment-identity"
```

Compare `commit_sha` with `main`; do not assume the serving backend matches
`main`. A 503 from `/readyz` is a hard stop, not a green light.

See [README.md](README.md) for the documentation map and the distinction between
current operating guidance and dated audit evidence.
