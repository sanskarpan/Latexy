# Launch Checklist

Last public-evidence reconciliation: **2026-12-30**. Snapshot source: [`main` at `b465f7b36c8f54d6470e3350fc2343695689da38`](https://github.com/sanskarpan/Latexy/commit/b465f7b36c8f54d6470e3350fc2343695689da38). The detailed evidence baseline below remains anchored to the dated 2026-11-18 reconciliation, the 2026-10-20 snapshot of [`c062da81db98cad8be6569ed8f6d79ef0c404087`](https://github.com/sanskarpan/Latexy/commit/c062da81db98cad8be6569ed8f6d79ef0c404087), and the 2026-10-13 source audit of [`c24531e2722bbe36d40fffb38684cecfe2682790`](https://github.com/sanskarpan/Latexy/commit/c24531e2722bbe36d40fffb38684cecfe2682790). Earlier sections are historical unless explicitly revalidated in the latest reconciliation.

This is a release decision ledger, not a claim that every feature works or that the
absence of findings proves the absence of bugs. Read it with the individual
[feature-control matrix](audits/launch-2026-10-13/feature-controls.md) and
[public-surface audit](audits/launch-2026-10-13/public-surfaces.md). Keep those dated
reports as baseline evidence; update this checklist when repairs and acceptance
are independently verified. Do not turn a code merge into a production pass.

**October 26 operational review:** [issue and rollout reconciliation](audits/launch-2026-10-26/issue-and-rollout-review.md)
records the current issue dispositions and fresh production observations.
Production Redis is quota-blocked, the observed backend remains v87, and the
read-only database report is still at `0059`. None of the historical CI/local
checks below establishes a completed production migration or release.

**October 27 Redis recovery review:** the owner authorized using LatexyBackup
and confirmed no known primary snapshot. Separate native TLS verification
accepted an ordinary read and reported an empty database. A read-only production
database assessment at `0059` found no pending/committing finalizations or active
leases; all 72 rows were classified (10 completed, one failed, 61 fenced).
There were no pending compilation/payment/subscription rows. These aggregates do
not establish Redis queue settlement, quota balances or refund-receipt recovery.
Both temporary assessment Apps stopped with zero tasks. Production bindings,
schema, deployment and release remain unchanged. The
[held recovery contract](architecture/redis-held-recovery.md) defines the guarded
source preparation; it is not production failover or a completed release gate.
The owner selected conservative recovery: unknown allowances and uncertain jobs
remain blocked. The prepared workflow adds a durable primary freeze after a
fresh stopped-App check; it does not promote the spare, replay work or open
product traffic. That source preparation is not evidence of an executed freeze.

The dedicated recovery Redis binding was verified separately: all native roles
select the same empty TLS database. Its new Modal secret is staged and unused
by the serving App. A separate operations-only signing secret is staged with
the matching Production workflow secret; it is excluded from API and workers.
The prepared migration/freeze functions require a short-lived action- and
source-bound proof after the workflow's stopped-App check. This is preparation,
not a completed drain, migration or recovery. A fresh fleet sample still found
the old v87 App deployed, with zero reported running inputs/backlog; stopped
writer and recovery-point acceptance remain open.

## 2026-12-30 reconciliation

**Evidence cut:** repository/provider metadata and public frontend deployment
identity observed on 2026-12-30. This is a status refresh, not a launch approval
or a full-product acceptance pass. No production operation, credential change,
provider configuration, migration or deployment was performed for this
reconciliation. Earlier dated sections remain historical records.

| Check | Observation at reconciliation | Status |
|---|---|---|
| `main` / frontend | `origin/main` was `b465f7b36c8f54d6470e3350fc2343695689da38`; `https://latexy.xyz/api/deployment-identity` reported the same SHA with `source=vercel`. | `LIVE` identity only |
| Modal deploy workflow | Recent `.github/workflows/deploy-modal.yml` runs on `main` conclude successfully, including run `52670547895` for `b465f7b3` (2026-12-30). Recent automatic runs can be skipped by the stale-head guard; check step-level evidence before treating a green run as a deployment. The last run that executed deploy and health steps was manual dispatch `48247744494` for `29469448` on 2026-12-09. | `CI` workflow status; verify serving SHA |
| 2026-11-18 drift/provenance blockers | Historical: serving backend `4b0729f3` 16 commits behind `19d11cea`, red approval gate, stale `4b0729f3` approvals, and `MODAL_REDIS_HANDOVER_ID` trap no longer describe current repository state. Current non-secret release variables name `29469448…`; `MODAL_REDIS_HANDOVER_ID` is unset. | superseded historical |
| Docs/PRD reconciliation | #1685 / PR #1686 completed; this pass reconciles remaining stale handoff/checklist/QA coverage claims. | `SOURCE` |
| Redis capacity | Monitoring/guard code shipped in PR #1659 (#1628); production `redis_capacity` remains `unconfigured` pending operator-provided Upstash management credentials and acceptance. | `GAP` — operator (#1628) |
| TUI delivery | Defaults/headless source shipped in PRs #1667/#1671 (#1670); trusted publish workflow exists (PR #1669). npm latest is still `1.0.3` pending publisher binding and fresh `1.0.5` / `tui-v1.0.5` release (old `tui-v1.0.4` predates headless support). | `GAP` — operator (#1668/#1670) |
| GitHub secret scanning | Non-provider patterns and validity checks remain disabled; repository API PATCH does not persist on the current personal-account plan. | `GAP` — operator (#1713) |

**Remaining operator-only blockers:** [#1628](https://github.com/sanskarpan/Latexy/issues/1628),
[#1668](https://github.com/sanskarpan/Latexy/issues/1668) /
[#1670](https://github.com/sanskarpan/Latexy/issues/1670), and
[#1713](https://github.com/sanskarpan/Latexy/issues/1713).

**Launch decision:** unchanged — public launch **HOLD**; no new beta or live
acceptance is recorded here. Any future decision requires fresh exact-revision
and deployed-flow evidence. See
[the coverage traceability map](qa/COVERAGE-TRACEABILITY-2026-12-30.md) for
bounded test coverage and the [2026-11-04 E2E report](qa/E2E-PRODUCT-TEST-2026-11-04.md)
for the draft/unreconciled local sweep.

## 2026-11-18 reconciliation

> **Historical snapshot (superseded by the 2026-12-30 reconciliation).** The
> serving identities, backend drift, red workflow, stale variable values and
> operator actions below describe 2026-11-18 and are not current state.

**Evidence cut:** public read-only probes and repository/provider metadata observed
on 2026-11-18. This section updates the ledger; it is not a launch approval and
does not replace the dated baseline in section 3. No production operation,
credential change, provider configuration, migration or deployment was performed
to prepare this reconciliation.

### Current production state

| Surface | Observation | Status |
|---|---|---|
| `main` | `19d11cea92696d3ac21d1a6743b8f9068cec8add` (2026-11-09). Canonical CI is green on this revision. Cross-Browser Quality is green on the last frontend-touching main run; Backend Tests are green on the last backend-touching main run. | `CI` |
| Frontend | `https://latexy.xyz/api/deployment-identity` returned `19d11cea…` with source `vercel`. | `LIVE` identity only |
| Backend | `/health.commit_sha` was `4b0729f331edfae92eba81aaec8d1e30897ea33c` (2026-11-03), **16 commits behind `main`**. The serving backend therefore predates the frontend source. | `GAP` — drift |
| Audit health snapshot | The 2026-11-18 audit evidence recorded `/health`, `/readyz` and `/jobs/health` all HTTP 200; database, Redis and storage `ok`; `redis_capacity.status` `unconfigured`; Redis binding fingerprint `62a4db4f95d12a21dd31890caa8ab3b2eed30ce088714d854ee5d1665d7909e7`. | `LIVE` at snapshot time; `GAP` capacity |
| Transient re-probe | A read-only re-probe at **2026-11-18 14:21 UTC** returned `/health` HTTP 200 with `status=degraded`, `redis=unavailable` and `redis_cache=unavailable`; `/readyz` returned **503**; `/jobs/health` returned HTTP 200 with `status=unhealthy`; database and storage remained `ok`. A follow-up at **14:38 UTC** returned `/health` healthy, `/readyz` 200 `ready` and `/jobs/health` healthy, with database, Redis and storage `ok`. The transient cause is not established; `redis_capacity.status` remains `unconfigured`. | `GAP` / monitor |
| Billing | `/subscription/plans` returned Dodo `feature_enabled=false`, `mode=disabled`, `available=false`. Free plan quotas: 10 compiles/day, 3 optimizations/month, 25 AI assists/month. Basic: 400 compiles/month, 10 optimizations/month, 100 AI assists/month. No live sale is implied. | `LIVE` safe-disabled |
| Public surface | `/`, `/pricing`, `/templates`, `/try`, `/login`, `/faq`, `/privacy` and `/terms` returned 200. The public catalogue reported **61** templates with thumbnail and PDF. | `LIVE` public read |
| Signup | Open; no invite or beta gate was observed. | `GAP` for a controlled beta |

In this section, `LIVE` marks a dated observation only; it is not a product-flow
acceptance. Health HTTP 200 is not readiness. `/readyz` is authoritative for the
Redis and database dependencies, and a 503 there is a hard stop for any cutover.

### Release provenance gap

The deployment workflow is red on every new `main` push because the cutover
approval inputs do not match the pushed SHA. The last workflow-driven deploy
that executed steps was a manual dispatch of `f2f8d4a2` on **2026-11-02**. The
currently serving backend `4b0729f3` has **no recorded workflow run that
executed deploy steps**; its 2026-11-03 automatic run skipped as already
approved through `MODAL_TRAFFIC_RELEASE_APPROVED_SHA=4b0729f3`. Release
provenance for the serving backend is therefore incomplete. A green frontend
deployment or a passing health endpoint does not repair it.

Current non-secret repository variables reinforce the mismatch:

```text
MODAL_SCHEMA_CUTOVER_APPROVED_SHA=4b0729f3…   (serving backend, not current main)
MODAL_RECOVERY_VERIFIED_FOR_SHA=4b0729f3…     (operator assertion, not automated proof)
MODAL_TRAFFIC_RELEASE_APPROVED_SHA=4b0729f3…  (stale release approval)
MODAL_FORWARD_ROLLBACK_SHA=e9ddb1d7…          (locally checked as ancestor/source/CI; image not proven)
MODAL_DRAIN_PROCEDURE_*=2026-11-02/f2f8d4a2   (stale record)
MODAL_REDIS_HANDOVER_ID=a95f9bcb…             (still set; must be cleared before a held cutover)
```

`MODAL_REDIS_HANDOVER_ID` is not a benign leftover. Redis authority is already
on the spare (phase `spare`). With the variable set, the next held cutover enters
the freeze step, which requires phase `legacy`, and fails after the migration
step. Clear it before any held cutover; see
[RELEASE-RUNBOOK-2026-11-18.md](RELEASE-RUNBOOK-2026-11-18.md).

### Hard blockers from the 2026-11-18 audit

| ID | State | Blocker and required disposition | Owner / kind |
|---|---|---|---|
| B1 | `GAP` + `DECISION` | Source correction is in the `launch/readiness` branch: Terms/privacy now use `latexy.xyz`, remove the `[Company Address]` placeholder, and match the actual trial/quota/storage behavior; public contact addresses are centralized in `frontend/src/lib/contact.ts`. Production still serves the old copy until this branch is deployed, and `latexy.xyz` still has no MX/SPF/Resend DKIM. LEGAL/PRODUCT must approve the corrected copy and OPS must provision mailboxes and domain verification before launch. | LEGAL + PRODUCT + OPS; `DECISION` + `OPERATOR` |
| B2 | `GAP` | The serving backend `4b0729f3` is 16 commits behind `main` `19d11cea`; the frontend is already on `19d11cea`. Matching frontend/backend contracts are not established. Complete a held cutover/release to the frozen target, or explicitly gate every feature that depends on newer backend contracts. Health is not contract acceptance. | OPS + ENG; `OPERATOR` |
| B3 | `GAP` + `OPERATOR` | Release approvals still name `4b0729f3`; drain variables still name the 2026-11-02 `f2f8d4a2` procedure; the handover variable is still set while Redis phase is `spare`. A held cutover would attempt freeze after migration and fail. Refresh all candidate-scoped approvals and clear the handover variable before dispatch. | OPS; `OPERATOR` only |
| B4 | `GAP` + `OPERATOR` | `redis_capacity.status` is `unconfigured` and #1628 remains open. A transient 14:21 UTC re-probe found Redis unavailable and `/readyz` 503; a 14:38 UTC re-probe recovered to healthy/ready, but the cause is unexplained and capacity remains unconfigured. Capacity/observability is not accepted. Configure the capacity probe and an owner for exhaustion response; monitor for recurrence and do not release while readiness is 503. | OPS + PRODUCT; `OPERATOR` + `DECISION` |
| B5 | `GAP` + `DECISION` | Signup is open with no invite or beta gate. PRODUCT must decide the beta audience and gate; ENG implements it; an operator verifies it. Until then, open signup is not a controlled beta. | PRODUCT + ENG; `DECISION` + `OPERATOR` |

**Decision unchanged:** public launch **HOLD**; limited unpaid beta **not signed
off**. A free invite-only beta is the recommended next decision, not an approved
launch. This reconciliation does not authorize any operator action.

### Evidence limits

The [2026-11-04 E2E report](qa/E2E-PRODUCT-TEST-2026-11-04.md) cannot be used as
launch sign-off. Its results tables record LLM optimize, admin tenant toggles,
Dodo test checkout and the share-link positive path as passed, while its final
"What was NOT covered" section says those paths were not exercised. The report
is now explicitly marked as a draft/unreconciled local sweep; keep it out of
release evidence until the contradiction is resolved and exact deployed
evidence is attached.

BUG-01 through BUG-06 are recorded as merged or fixed, BUG-07 as fixed, and
BUG-08 (React-chunk tamper gate) remains open and blocks dependency PRs. None of
those engineering statuses is a production acceptance.

### Operator-only actions

The following are **operator-only** and were not performed here: clearing
`MODAL_REDIS_HANDOVER_ID`; stopping the serving Modal App; setting the four drain
variables and the schema/recovery/release approvals; dispatching held or release;
attesting the recovery image; configuring the Redis capacity probe; deploying
the corrected legal copy or provisioning contact mailboxes; and enabling any
beta gate. The exact procedure
is in [RELEASE-RUNBOOK-2026-11-18.md](RELEASE-RUNBOOK-2026-11-18.md).

## 1. Decision, scope and ownership

**Public launch: HOLD. Limited unpaid beta: not signed off.**
The repository has substantial passing automated coverage. Deployment, provider,
capacity, security-operations and full product-path evidence still have open gates.
A small beta requires matching deployed contracts, working core flows, safe billing
state, account-remediation verification and sufficient monitored capacity. A paid
launch additionally requires live Dodo acceptance. Deferred features must be
explicitly outside the offered beta, without advertising unsupported guarantees.

### Status vocabulary

| Status | Meaning |
|---|---|
| `SOURCE` | Implementation/wiring inspected; no successful execution implied. |
| `LOCAL` | Named isolated tests passed at the stated revision/environment. |
| `CI` | Exact-revision canonical check passed; mocked, isolated and real-provider scopes remain distinct. |
| `LIVE` | Dated acceptance of the exact deployed flow and intended environment is retained. |
| `GAP` | Confirmed defect, absent test, or incomplete acceptance; distinguish which. |
| `OPERATOR` | Needs an authorized environment/account/configuration action or private evidence. |
| `DECISION` | Product, legal, cost, audience or service-level choice; engineering must not invent it. |
| `DEFERRED` | Explicitly excluded from the release scope, with limitations and follow-up owner. |

An unchecked box remains open even when another column has `SOURCE`, `LOCAL` or
`CI` evidence. A skipped job is not a test pass. A failing attempt followed by a
fix needs a new exact-head run, not a green retry used to erase the failure.

Owner classes below are responsibilities to assign to named people before launch:
**ENG** product/backend/frontend engineering; **QA** acceptance reviewer;
**OPS** deployment, monitoring and incident operator; **SEC** identity/security
operator; **BILL** merchant/catalog owner; **LEGAL** business/legal/privacy owner;
**PRODUCT** release scope, messaging and service-level owner. Account roles and
resource access roles are different from these task owners.

### Required release record

- [ ] PRODUCT names the release owner, intended audience, offered languages/templates,
  enabled capabilities/SKUs/integrations, support hours and excluded features.
- [ ] Every gate has a named assignee, decision deadline and issue/PR or evidence link.
- [ ] Record source SHA, migration head, frontend deployment identity, backend serving
  revision, worker/runtime image identity and approved renderer asset fingerprint.
- [ ] QA signs exact-source tests plus actual deployed happy/error/recovery paths.
- [ ] OPS records rollback/containment procedure, incident contact, capacity margin,
  recovery objectives and observation window before widening traffic.
- [ ] Keep private operational reports access-controlled. Never attach tokens, account
  passwords, connection strings, customer documents, raw environment dumps or logs
  containing user data to this checklist or a public issue.

## 2. Launch blockers and work split

Priority is release risk, not proof of a current production outage.

| ID | Priority / state | Required outcome | Owner / kind | Tracking/evidence |
|---|---|---|---|---|
| L01 | P0 / ISOLATED ACCEPTANCE COMPLETE; PRODUCTION OPEN | Four scoped renderer/default-flow acceptance criteria remain recorded in #1865; #1931 adds the three-fixture boundary report. Exact deployed-image qualification, serving identity and production cutover/release remain open. | OPS + QA + SEC; authorized rollout | [#1865](https://github.com/sanskarpan/Latexy/issues/1865), [#1931 boundary report](https://github.com/sanskarpan/Latexy/pull/1931), [boundary result](https://github.com/sanskarpan/Latexy/issues/1865#issuecomment-6200386555), [capability contract](MODAL_RENDERER_CAPABILITY.md) |
| L02 | P0 / READ-ONLY PREFLIGHT PASSED; PRODUCTION OPEN | The Oct 19 current-main read-only rollout preflight returned `safe_to_rollout=true` and `sales_state=safe_disabled`; `live_sales_acceptance` remains unverified. The preflight did not migrate production or deploy a backend. | OPS + BILL; owner-authorized rollout and verification | [#1866](https://github.com/sanskarpan/Latexy/issues/1866), [Oct 19 current-main Modal run](https://github.com/sanskarpan/Latexy/actions/runs/39284640168), [Dodo runbook](BILLING_DODO.md) |
| L03 | P0 / CI + FRONTEND CHECK PASS; BACKEND CUTOVER OPEN | Current-main CI and exact-SHA Vercel verification passed. The Modal run passed renderer-input validation, read-only billing safety and renderer configuration; it then failed at the schema cutover/recovery approval gate. Migration, deployment and production serving-identity verification were skipped. Matching frontend/backend contracts on the serving deployment remain unverified. | OPS + ENG + QA; rollout acceptance | [current CI](https://github.com/sanskarpan/Latexy/actions/runs/39441542202), [Vercel](https://github.com/sanskarpan/Latexy/actions/runs/39448878986), [Modal](https://github.com/sanskarpan/Latexy/actions/runs/39448879064), [serving-revision guard](https://github.com/sanskarpan/Latexy/pull/1928) |
| L04 | P0 / CLOSED BY OWNER WAIVER 2026-10-31; RESIDUAL RISK | #1683 was closed by owner direction on 2026-10-31: the accounts were declared stale, rotation was explicitly waived, and **no rotation was performed**. Old values remain in git history. This is a risk acceptance, not a security-verification pass; any credential later found live must be rotated or disabled. Do not include credentials or private diagnostic evidence. | SEC; owner waiver only (`OPERATOR`) | [#1683](https://github.com/sanskarpan/Latexy/issues/1683), [status](https://github.com/sanskarpan/Latexy/issues/1683#issuecomment-5447565146), [2026-11-18 reconciliation](#2026-11-18-reconciliation) |
| L05 | P0 / SPARE SERVING; CAPACITY UNCONFIGURED | The primary Redis was quota-exhausted; traffic moved to the spare generation 2 on 2026-11-02. The audit snapshot reported Redis/database/storage `ok` with binding fingerprint `62a4db4f…7909e7`, but `redis_capacity.status` remains `unconfigured` ([#1628](https://github.com/sanskarpan/Latexy/issues/1628)). A transient 2026-11-18 re-probe found Redis unavailable with `/readyz` 503 and then recovered by 14:38 UTC; the cause is unexplained. Serving from the spare does not establish monthly capacity, exhaustion response or recovery of prior unknown quotas/receipts. | OPS + ENG + PRODUCT; observe Redis, configure capacity probe and accept or deny capacity risk (`OPERATOR` + `DECISION`) | [#1628](https://github.com/sanskarpan/Latexy/issues/1628), [held recovery contract](architecture/redis-held-recovery.md), [capacity runbook](observability/runbooks.md#redis-provider-request-capacity), [2026-11-18 reconciliation](#2026-11-18-reconciliation) |
| L06 | P1 / SOURCE + CI; DEPLOYED ACCEPTANCE OPEN | B07/H01 JSON admission composition and recovery repairs merged in #1882 (`8f73b0c6`); B07 JSON export toggle/recovery acceptance merged in #1925 (`f1435b83`). Its final PR-head CI and post-merge CI passed. The historical matrix correction in #1924 remains separate. Verify the actual serving contract and deployed denial/recovery before launch. | ENG + OPS; deployed acceptance | [route policy](../backend/app/middleware/capability_router.py), [repair PR](https://github.com/sanskarpan/Latexy/pull/1882), [B07 status follow-up](https://github.com/sanskarpan/Latexy/pull/1924), [B07 recovery tests](https://github.com/sanskarpan/Latexy/pull/1925), feature matrix B07 |
| L07 | P1 / SOURCE + OPERATOR | E03 simulation and F10/F11 tenant visibility/revocation repairs merged in #1882 (`8f73b0c6`); #1926 adds E03 simulation-control recovery tests. Actual deployed denial/recovery acceptance remains pending. | ENG + QA + OPS | [repair PR](https://github.com/sanskarpan/Latexy/pull/1882), [E03 recovery tests](https://github.com/sanskarpan/Latexy/pull/1926), feature matrix E03/F10/F11 |
| L08 | P1 / SOURCE + ISOLATED REHEARSAL PASS; PRODUCTION RECOVERY OPEN | #1882 contains the restore safety/fake-command repair. The Oct 16 record reports an isolated 61-table rehearsal with counts/hashes and readiness checks; this is not a production restore. A fresh cutover recovery point and a qualified hold-capable recovery revision remain open. | ENG + OPS; isolated evidence recorded, cutover recovery owner action pending | [restore script](../scripts/backup/restore-database.sh), [#1882](https://github.com/sanskarpan/Latexy/pull/1882), [Oct 16 recovery record](audits/resume-engine/acceptance-2026-10-16/README.md#recovery-and-production-preflight) |
| L09 | P1 / OPERATOR | Run real saved-owner create/edit/save/reload/conflict/preview/export flow against final integrated source; cover rapid replacement, reconnect and account changes. | QA + ENG; isolated E2E then deployed acceptance | [#1819](https://github.com/sanskarpan/Latexy/issues/1819) |
| L10 | P1 / SOURCE/CONTROLLED FIXES; PRODUCTION ACCEPTANCE OPEN | Controlled conversion recovery fixes are recorded, but the production nonterminal-conversion issue remains open. Verify bounded success/failure, reconnect, cancellation and exactly-once refund on the deployed runtime. | QA + OPS; synthetic data, approved provider budget | [#1863](https://github.com/sanskarpan/Latexy/issues/1863), [#1818](https://github.com/sanskarpan/Latexy/issues/1818) |
| L11 | P1 / DECISION | Approve end-to-visible-PDF budgets, then measure cold/warm/cache/overlap/burst distributions and resolve unexplained regressions. | PRODUCT + ENG + QA | [#1820](https://github.com/sanskarpan/Latexy/issues/1820), [SLOs](observability/slos.md) |
| L12 | P1 / DECISION | Reconcile Terms with trial, quotas, saved-document retention, entity/contact and actual billing offer; verify support/privacy mailbox operation. Do not fabricate legal facts. | LEGAL + BILL + PRODUCT | [public audit PUB-01](audits/launch-2026-10-13/public-surfaces.md), [Terms source](../legal/terms-of-service.md) |
| L13 | P1 paid launch / OPERATOR | Accept live Dodo merchant/products/tax/currency/recurrence, signed lifecycle events, payment/recovery/refund and servicing. Unaccepted products remain unavailable. | BILL + QA + OPS; separately approved transactions | [Dodo operations](BILLING_DODO.md), [#1866](https://github.com/sanskarpan/Latexy/issues/1866) |
| L14 | P2 / GAP | Correct private-route indexing, auth-only sitemap entry, setup instructions, page metadata and reduced-motion gaps; verify actual production responses. | ENG + QA; source/test/browser work | [public audit](audits/launch-2026-10-13/public-surfaces.md) |
| L15 | DEFERRED | Hindi logical PDF text extraction is not certified in affected readers. Do not promise universal ATS/text-layer/language correctness. | ENG + PRODUCT; explicitly scoped follow-up | [#1820](https://github.com/sanskarpan/Latexy/issues/1820) |
| L16 | P1 / PARTIAL + DECISION + OPERATOR | The opt-in embedding/ESCO disposable-cache backup chain is implemented and tested. Before any whole-application failover, choose and verify coherent authority for jobs/leases/quota/OAuth state, durable recovery and duplicate-work prevention. No backup is enabled by source changes. | ENG + OPS + PRODUCT; no credentials in source or reports | [Redis architecture and remaining acceptance](architecture/redis-failover.md), [capacity runbook](observability/runbooks.md#redis-provider-request-capacity) |

No missing provider configuration is solved by setting an acceptance boolean,
loosening authorization, mapping unknown legacy grants to allow, disabling a
required test, or opening new live purchases. A current passing health endpoint
is useful availability evidence, not evidence for L01–L15 completion.

## Free beta launch scope (recommended, not approved)

This is a recommended scope for an **invite-only, unpaid beta**, not an approved
launch. It does not change the HOLD decision. PRODUCT must still approve the
audience, gate, messaging and any exceptions; the 2026-11-18 audit recommends
this scope as the next product decision.

| Keep on | Gate off, hidden in the UI and denied by the server |
|---|---|
| Public site: `/`, `/pricing`, `/templates`, `/try`, `/login`, `/faq`, `/privacy`, `/terms`; public template thumbnails and PDFs | File import and conversion (`b06`) |
| Guest studio; the anonymous trial's 3 lifetime compiles | Purchases (`i01`–`i04`); Dodo remains disabled |
| Authentication core, behind the approved invite gate; login and account security | Teams and tenants (`f08`–`f11`) |
| Workspace core, saved source and compile | Outreach, application-email parser and direct apply (`e09`, `e10`, `e12`) |
| ATS quick surface | Browser Job Companion extension (`e13`) |
| Optimize/optimization core within the plan quotas | Integrations (`g01`–`g13`) |
| Cover letters (`e01`) | Developer API (`h08`, `h09`) |
| Share links (`f01`, `f02`) within the accepted sharing policy | Interview simulation (`e03`) |
| Settings and account security | Deep ATS (`d20`) until the backend release; do not advertise the anonymous trial's 2 deep analyses while this is gated |
| | Package manager (`c17`) |
| | Canva/Figma structured exports (`h03`) |
| | Email compiled PDF to self (`h05`) |

Gate-off items are `DEFERRED` for this beta: they remain in the product behind a
server-side denial, with a named follow-up owner. Hiding a control only in the UI
does not satisfy the gate.

Before this scope can be offered:

- [ ] PRODUCT names the invite-only audience and approves the exact keep/gate
  list and exclusions. Open signup remains blocker B5.
- [ ] The invite/beta gate is implemented and verified; hiding a capability only
  in the UI is not a gate.
- [ ] LEGAL/PRODUCT corrects Terms, trial/storage/limitation claims and contact
  channels; no undeliverable address is published (blocker B1).
- [ ] Backend drift is resolved or the owner explicitly accepts a verified,
  gated subset; anything needing newer backend contracts stays off (blocker B2).
- [ ] Redis availability is restored and capacity/observability has an owner and
  exhaustion response; a 503 `/readyz` is a hard stop (blocker B4).
- [ ] Billing stays disabled; the pricing page shows only honest unavailable
  states and no purchasable SKU.
- [ ] Any capability whose only evidence is the unreconciled 2026-11-04 E2E
  report (LLM optimize, admin tenant toggles, Dodo test checkout and the
  share-link positive path) is re-verified on the deployed candidate before it
  is offered. No live Dodo checkout is authorized by this beta.
- [ ] The release record names the exact source, enabled capabilities, excluded
  capabilities, audience and residual risks.

The invite gate, provider-capacity configuration, legal copy and release dispatch
are **operator/owner actions**. Engineering must not infer approval from this
recommendation.

## 3. Evidence baseline and coverage limits

### Source and implementation

The 2026-10-20 baseline in this section is anchored to `main` at `c062da81db98cad8be6569ed8f6d79ef0c404087`; use the latest 2026-12-30 reconciliation above for current status, and treat this section and the 2026-11-18 snapshot as dated evidence. Recent merged changes add or repair source/test paths; a merge alone does not establish that the changed source is serving in production.

| Merged change | Main commit / merge date | What the public record establishes |
|---|---|---|
| [#1911 traffic and worker hold](https://github.com/sanskarpan/Latexy/pull/1911) | [`25ecfe99defda3706c740159f3f43317ff3d1dc8`](https://github.com/sanskarpan/Latexy/commit/25ecfe99defda3706c740159f3f43317ff3d1dc8), Oct 17 | Adds held-mode admission and a separately gated release path. The Modal workflow for this main head did not deploy it; current serving hold state is not established by source alone. |
| [#1918 landing redesign](https://github.com/sanskarpan/Latexy/pull/1918) | [`622545aa622d8b1cf6e75167aff89ffd8ca69c18`](https://github.com/sanskarpan/Latexy/commit/622545aa622d8b1cf6e75167aff89ffd8ca69c18), Oct 17 | Merged with exact-PR-head build, lint, browser and visual evidence; that evidence is not a backend or full-product release acceptance. |
| [#1917 bounded Modal harness](https://github.com/sanskarpan/Latexy/pull/1917) | [`0f06fb2a293f0363ac3f578407012995ea6d02fa`](https://github.com/sanskarpan/Latexy/commit/0f06fb2a293f0363ac3f578407012995ea6d02fa), Oct 17 | Adds an opt-in nonproduction harness; 13 synthetic harness tests passed. No Modal infrastructure was launched and no production setting was changed. |
| [#1916 B09 versioned-builder gate](https://github.com/sanskarpan/Latexy/pull/1916) | [`7691d832d68e8a9ae4889bdcdede45fb6d5c7b7f`](https://github.com/sanskarpan/Latexy/commit/7691d832d68e8a9ae4889bdcdede45fb6d5c7b7f), Oct 17 | B09 is checked on both legacy and versioned builder update routes. Its policy suite reports 397 passed / 4 skipped using synthetic entitlement state and a mocked database. |
| [#1915 owner-regression CI](https://github.com/sanskarpan/Latexy/pull/1915) | [`c27da8027b7d8118b311aae1faf936bb54f02405`](https://github.com/sanskarpan/Latexy/commit/c27da8027b7d8118b311aae1faf936bb54f02405), Oct 17 | The 11-suite manifest is bounded and fail-closed; all 110 selected Chromium production-bundle cases passed on the exact PR head with synthetic fixtures. This is not live-owner/provider acceptance. |

Since that table's Oct 17 snapshot, `main` also includes [#1926](https://github.com/sanskarpan/Latexy/pull/1926) (E03 recovery tests), [#1928](https://github.com/sanskarpan/Latexy/pull/1928) (serving-revision attestation guard), [#1929](https://github.com/sanskarpan/Latexy/pull/1929) (provider egress hardening), [#1931](https://github.com/sanskarpan/Latexy/pull/1931) (boundary report), and [#1933](https://github.com/sanskarpan/Latexy/pull/1933) (landing update). These merges add source or scoped-test evidence; they do not by themselves close production gates. Open follow-ups [#1930](https://github.com/sanskarpan/Latexy/pull/1930), [#1924](https://github.com/sanskarpan/Latexy/pull/1924), [#1920](https://github.com/sanskarpan/Latexy/pull/1920), and [#1927](https://github.com/sanskarpan/Latexy/pull/1927) are not part of this `main` snapshot and do not count as merged or deployed acceptance.

The Oct 20 snapshot additionally includes [#1943](https://github.com/sanskarpan/Latexy/pull/1943) (evidence ledger), [#1925](https://github.com/sanskarpan/Latexy/pull/1925) (B07 full-stack acceptance, merge `f1435b833b27bffb286279de3e7e41f2be03bae0`), and [#1944](https://github.com/sanskarpan/Latexy/pull/1944) (landing themes and responsive document flow, merge `c062da81db98cad8be6569ed8f6d79ef0c404087`). B07's [final PR-head CI](https://github.com/sanskarpan/Latexy/actions/runs/39428887430) and [post-merge CI](https://github.com/sanskarpan/Latexy/actions/runs/39432708860) passed all 16 jobs. These isolated tests do not establish production B07 acceptance. Landing's [final PR-head CI](https://github.com/sanskarpan/Latexy/actions/runs/39432997550) passed its selected checks; skipped unrelated jobs are not test passes.

### Isolated acceptance and tests

- [#1865](https://github.com/sanskarpan/Latexy/issues/1865) has four scoped renderer/default-flow acceptance criteria checked: retained sanitized evidence, actual candidate bridge coverage, separately authorized boundary certification, and the ordinary default Lua new-resume flow. The Oct 15 renderer/bridge record and Oct 16 application record are distinct dated scopes, not one simultaneous exact-head matrix. Together they record 15 profiles, 61 LuaLaTeX templates, bridge scenarios, the defined 76-PDF application matrix and a separate Guided Builder journey. See the [independently reviewed boundary result](https://github.com/sanskarpan/Latexy/issues/1865#issuecomment-6200386555) and the [Oct 16 application record](audits/resume-engine/acceptance-2026-10-16/README.md). These scopes are completed; they do not qualify an exact deployed image or release production traffic.
- The [Oct 16 recovery record](audits/resume-engine/acceptance-2026-10-16/README.md#recovery-and-production-preflight) reports a successful **isolated** restore rehearsal: 61 tables restored, counts/hashes checked, candidate and recovery sources started against the temporary restored database and returned `/readyz` 200, and the temporary database was removed after connections drained. The record explicitly says this was not a production API deployment or a fresh recovery point at cutover. The `4182705d` recovery source predates the traffic hold and cannot serve as the held-rollout recovery revision.
- The source inventory below records **129 product IDs** once each. It is an inventory statement only; it does not mean those controls or their user journeys were all independently tested. No overall completion percentage is calculated.

### Production acceptance

- At the 2026-10-20 baseline, `main` was [`c062da81db98cad8be6569ed8f6d79ef0c404087`](https://github.com/sanskarpan/Latexy/commit/c062da81db98cad8be6569ed8f6d79ef0c404087). [Canonical CI run 39441542202](https://github.com/sanskarpan/Latexy/actions/runs/39441542202) passed its selected jobs, including frontend build/lint, cross-browser quality, isolated real compile/preview, classification, privacy and the Modal harness. Backend Tests and Full-Stack Smoke were skipped in this landing-scoped run; those skips are not passes. [Exact-main Vercel verification 39448878986](https://github.com/sanskarpan/Latexy/actions/runs/39448878986) passed; it verifies the frontend source/deployment only.
- [Modal run 39448879064](https://github.com/sanskarpan/Latexy/actions/runs/39448879064) is for the same main SHA. Renderer-input validation, read-only billing safety and renderer configuration passed. It failed at “Require schema cutover and recovery approval”; migration, deployment, serving-identity, template synchronization and production health/catalog checks were skipped. No production database migration or backend rollout is evidenced by this run. Historical preflight outputs are not private operational certification or current live-sales acceptance.
- Public read-only probes at **2026-10-20 20:07 UTC** returned `/health` HTTP 200 with degraded status (database/storage OK, Redis/cache unavailable and capacity unconfigured), `/readyz` HTTP 503, and `/jobs/health` HTTP 200 with unhealthy status. These observations confirm failed readiness, not its root cause; they do not establish quota exhaustion or authorize changing credentials. [Health](https://sanskarpandey2004--latexy-backend-fastapi-app.modal.run/health), [readiness](https://sanskarpandey2004--latexy-backend-fastapi-app.modal.run/readyz), [jobs health](https://sanskarpandey2004--latexy-backend-fastapi-app.modal.run/jobs/health).
- The P0 risk areas L01–L03 and L05 remain open: renderer/backend rollout; deployed billing and recovery acceptance; matching frontend/backend serving identities; and authoritative Redis capacity and availability. L04 is closed by owner waiver, not by verified rotation (see the 2026-11-18 reconciliation). A green CI run, frontend deployment check, or safe-disabled preflight does not close these gates.
- Actual production cutover, serving-image/source identity, renderer release qualification, live-sales acceptance, and the final release decision remain open. A green CI run or Vercel check does not close these gates.

### Owner inputs

- **SEC (`OPERATOR` only):** [#1683](https://github.com/sanskarpan/Latexy/issues/1683) was closed by owner direction on 2026-10-31 with rotation explicitly waived and no rotation performed; the residual risk remains. Confirm privately if any credential is later found live. Do not describe this as a security-verification pass.
- **OPS / PRODUCT (`OPERATOR` + `DECISION`):** provide authorized Upstash account-level management access and a capacity/exhaustion response decision; authoritative monthly capacity remains unconfigured ([#1628](https://github.com/sanskarpan/Latexy/issues/1628)). A transient 2026-11-18 re-probe found Redis unavailable with `/readyz` 503, then recovered by 14:38 UTC; the cause is unexplained. Observe Redis through the cutover window and do not treat recovery as a capacity acceptance.
- **BILL / LEGAL / PRODUCT:** separately accept live billing, customer-facing terms/offer, audience and service commitments. No payment, live-sales activation or legal conclusion is inferred here.
- **QA / OPS:** resolve the open production conversion acceptance in [#1863](https://github.com/sanskarpan/Latexy/issues/1863) after controlled recovery fixes; source/test repair evidence is not deployed acceptance.

### Assistant follow-up

Keep **HOLD** and the limited unpaid beta unsigned until owners provide the remaining exact-scope acceptance evidence. Update this ledger only with dated public evidence that identifies the tested source and distinguishes isolated checks from deployed behavior. This review performs documentation work only; it does not run production operations, change credentials, configure provider capacity, migrate data, deploy code or set flags.

Completed baseline checks (scope is deliberately bounded):

- [x] Source inventory lists 129 product IDs exactly once; this does not verify every control or journey.
- [x] Canonical baseline CI and frontend identity certification verified below.
- [x] Local source/privacy/claim guards and 21 dependency-free classifier cases passed.
- [x] Current audit ran 1,121 isolated policy cases and 582 rollout/capacity unit cases.
  Three real-PostgreSQL acceptance cases across those groups remain blocked by
  the unavailable disposable database; their repository tests were not removed.
- [x] Restore regression demonstrated eight baseline failures; nine fake-command
  tests pass after the source repair. These tests do not constitute the separately
  recorded isolated restore rehearsal or production restore acceptance.

The October 13 source audit remains the baseline. UI/indexing, admission and
restore repairs subsequently merged in [#1882](https://github.com/sanskarpan/Latexy/pull/1882)
at `8f73b0c6`; suggestion recovery followed in
[#1885](https://github.com/sanskarpan/Latexy/pull/1885) at `7cb1c8b7`, and D14 child
controls in [#1883](https://github.com/sanskarpan/Latexy/pull/1883) at `d22998e0`.
These source references do not prove production deployment. A later isolated restore rehearsal is recorded below; production recovery remains separate.

The [October 15 acceptance record](audits/resume-engine/acceptance-2026-10-15/README.md)
adds 15 representative renderer profiles, all 61 shipped LuaLaTeX templates,
four actual bridge scenarios and one small synthetic owner/browser flow. It
also records a fresh safe-disabled rollout diagnostic and recovery branch.
Source snapshots and limitations are explicit. At that October 15 snapshot,
L01/L02/L03 and broad L09 acceptance remained open. Later public evidence adds
bounded renderer/default-flow and read-only billing-preflight acceptance, but
production rollout, live sales and Student checkout remain unsigned.

The [October 16 scoped owner/browser update](https://github.com/sanskarpan/Latexy/issues/1865#issuecomment-6206854567)
records 31 painted previews and 31 normal PDF downloads after [#1904](https://github.com/sanskarpan/Latexy/pull/1904)
and [#1905](https://github.com/sanskarpan/Latexy/pull/1905), with owner/job/source,
accepted artifact, durable storage, quota and cross-owner checks. Temporary QA
services were stopped. One semantic geometry contract remains unsupported and
read-only; these 31 cases do not certify the whole product or a production
backend rollout. At that dated snapshot, main `d35b00fe` passed
[CI](https://github.com/sanskarpan/Latexy/actions/runs/38841762846) and
[exact-SHA Vercel verification](https://github.com/sanskarpan/Latexy/actions/runs/38844218686),
while the [Modal workflow](https://github.com/sanskarpan/Latexy/actions/runs/38844218590)
stopped before migration/deploy at missing renderer inputs.

The [October 16 application acceptance record](audits/resume-engine/acceptance-2026-10-16/README.md)
adds the remaining 45 normal owner/browser cases, completing the defined
76-PDF matrix, plus a separate Guided Builder create/form/save/preview/download
journey. It records a successful isolated 61-table restore rehearsal, distinct
recovery-code startup and live Dodo catalog reads/previews. These observations
do not close production deployment, real payment/lifecycle, broader product
journey or service-level gates. The temporary QA services were stopped. The
restore rehearsal was not a production restore and its pre-hold recovery revision
is not the required held-rollout recovery image.


- Baseline main [CI 38185842538](https://github.com/sanskarpan/Latexy/actions/runs/38185842538)
  passed all 15 selected jobs, including backend tests/lint, frontend units/build,
  deployment parity, isolated real compile/preview, cross-browser quality,
  full-stack smoke, extension, TUI, CV action, template extraction and observability.
- [Vercel certification 38187046072](https://github.com/sanskarpan/Latexy/actions/runs/38187046072)
  passed for that source. [Backend rollout 38187046075](https://github.com/sanskarpan/Latexy/actions/runs/38187046075)
  stopped at renderer input validation before billing preflight/migrations/deploy.
  These are dated results, not a statement about future heads or manual changes.
- The source inventory contains **129 product IDs**: 100 gateable and 29 immutable
  baselines; 31 coarse parents and 5 D14 leaves make 165 registry entries /
  136 switches. All 129 product entries are listed in the companion matrix. Product
  controls are not the separate six operational flags. The launch capability
  baseline and its rationale are documented in [entitlement-matrix.md](entitlement-matrix.md).
- Inventory at this source: 345 backend test modules, 262 frontend unit files,
  103 browser `.spec.ts` files. File counts do not measure assertions, coverage,
  test selection, provider readiness or successful user journeys.
- The quality project uses Chromium, Firefox, WebKit and emulated Pixel/iPhone
  viewports. Its HTTP fixtures and blocked service workers do not establish real
  device, external provider, production database or installed-PWA acceptance.
- The real isolated compile gate exercises actual local API/broker/worker/TeX/
  private storage/browser bytes. It does not attest a Modal VM or live billing.
- The required editor/Settings browser command selects eight specs; the quality,
  admin-plan, full-stack, hydration and real-preview configs select additional
  suites. Every other browser spec needs deliberate selection or an explicit
  evidence gap. Never infer that `pnpm test:quality` runs all 103 files.
- Current audit policy tests and environment limitations are recorded in the
  companion reports. Final repaired source requires fresh aggregate checks.

## 4. Every feature, role and plan

Use [feature-controls.md](audits/launch-2026-10-13/feature-controls.md) as the
individual feature ledger. The inventory is defined in
[capability_catalog.json](../backend/app/core/capability_catalog.json),
[feature_registry.py](../backend/app/core/feature_registry.py) and the checked-in
[generated admission matrix](audits/admin-capabilities/feature-matrix.json).
Static source references identify where to test; they do not close the following
per-feature scenarios.

### Control-plane acceptance (repeat for each applicable gateable ID)

- [ ] Inventory ID, label, parent, UI entry points, backend operations, audience,
  applicable account/resource roles and the exact test cases are recorded.
- [ ] Global OFF hides new-action controls and denies direct HTTP/WS/protocol
  admission before DB mutation, quota reservation, dispatch or paid-provider work.
- [ ] Global ON restores allowed work only when role, plan family, exact SKU and
  every ancestor also allow it. Child ON must not override parent OFF.
- [ ] Anonymous/user/support/admin matrices are tested independently. Admin and
  support do not bypass product policy. Non-admins cannot change control-plane data.
- [ ] Account role is not document/team/tenant ACL. Test actual owner/member/reviewer
  access semantics where defined; do not invent a universal application `reader` role.
- [ ] Cover free/basic/pro/BYOK/team families and applicable monthly/annual/student/
  weekly/lifetime SKUs; SKU denial narrows its family. Confirm actual quota and
  subscription lifecycle, not just plan labels or displayed badges.
- [ ] Missing/unknown/failed policy denies optional new work. Session loading,
  logout, A→B→A, token refresh and stale requests cannot leak another owner's grant.
- [ ] OFF after render blocks a retained handler, shortcut, modal, scheduled
  callback, retry or background work. Test frontend refresh/expiry and server's
  authoritative reread rather than relying on a page reload.
- [ ] Current client grants expire/revalidate on focus/visibility/explicit change;
  explicit invalidation denies stale grants while recovering. Confirm 30-second
  refresh + 8-second request timeout source behavior in final browser acceptance.
- [ ] Concurrent admin changes enforce expected-state conflict handling; ambiguous
  network outcomes reconcile from authoritative state without blind replay.
- [ ] Already-admitted work can finish, publish its owned artifact, cancel, recover
  and refund exactly once. A new retry/provider request is a new admission.
- [ ] Existing owned reads/downloads, source recovery, disconnect/removal/leave and
  account security remain available where the documented recovery policy permits.
- [ ] Public portfolio/share permission is rechecked at publication/serving; test
  existing presigned URL expiry separately, because toggle changes cannot revoke
  bytes already delivered or a still-valid external storage URL.

### Non-toggleable safety baselines

The 16 immutable product baselines cover public help, account authentication,
security/accessibility/consent, existing async results/PDF/source/offline recovery,
first-party clients/self-hosting and administrative recovery. Verify their precise
registry entries. Do not add switches that can lock users out of security,
authentication or their permitted existing data. An always-available CLI/MCP/action
still obeys the server's operation-specific admissions and ordinary authorization.

## 5. Product journey acceptance

Each row needs: happy path, empty state, validation error, provider/server error,
retry, cancel/Back/Close, refresh, repeated action and account transition. Retain
sanitized browser traces with source/image identity. Use synthetic user content.

| Journey | Required scenarios beyond the happy path | Owner / evidence anchor |
|---|---|---|
| Landing → guest Studio | Template/sample, typing/manual compile, quota exhausted, disabled feature, import auth gate, reload draft, source fallback, download exact current PDF | QA; `try/page.tsx`, real-preview + quality specs |
| Signup/login/onboarding | Email delivery/expiry, Google cancel/callback, session renewal, onboarding skip/resume, safe redirect, logout/reload, reset/verify, MFA/passkey recovery | QA + OPS; auth/onboarding/Settings specs; historic Google acceptance is not all-provider acceptance |
| Workspace CRUD | Empty/list/search/filter, create/duplicate/archive/delete, stale response, same-account return, tab conflict, keyboard navigation | QA; workspace/new/ownership specs |
| Saved source editor | Load/save/reload, empty source, lint/error logs, compiler settings, theme/shortcuts/find, autosave conflict, owner switch | QA; editor ownership/capability/core full-stack specs |
| Guided/rich-text builder | All fields, import review, validation, ordering/visibility/variants, attachment to source identity, template/compiler change, delayed save/cancel | QA; builder/import/variant specs + real saved-owner gate |
| PDF interaction | Preview/download same final bytes, last verified PDF during new job, page/zoom/reflow, text selection/copy/find, keyboard/screen reader, SyncTeX/geometry and semantic overlay | QA; exact-PDF/compile-sync tests; Hindi limitations explicit |
| Optimization/AI | Configured model/provider, BYOK selection, rejected model, timeout/429, bounded retry, quota/cancel/refund, factual provenance, candidate accept/reject without stale overwrite | ENG + QA; lifecycle/durable-ledger tests + approved provider acceptance |
| Imports/exports | Supported TXT/MD/TEX/PDF/DOCX/JSON profiles, size/encoding/corrupt/encrypted rejection, review before overwrite, PDF/DOCX/TEX/JSON output and quota/gates | QA; format/export/PDF import tests; no external uploads without approval |
| Templates/locales | Every offered seeded template compiles/extracts; saved compiler retained, font/profile compatibility, long content/wrap, non-Latin and RTL scope | QA; template contract + actual intended renderer matrix |
| Career tools | ATS quick/deep, JD comparison, proofreader/assistant, cover letters, batch tailoring, career/interview/simulation and tracker workflows with OFF/ON | QA; individual catalog IDs and feature specs |
| Sharing/collaboration | Public opt-in/revoke/expiry, anonymous redaction failure, team membership/roles, comments/suggestions, concurrent source/CAS and disconnected client | QA + SEC; shared-access/owner races; approved ordinary accounts only |
| Portfolio/tenant | Publish/unpublish, slug/domain/branding, invitations/cohorts, tenant isolation, removing/recovering settings after toggle denial | QA + OPS; F10/F11 repairs + real DNS/TLS acceptance |
| Settings/BYOK | Encrypted key CRUD without echo, validate/revoke, no unintended platform fallback, provider callbacks/tickets owner binding, preferences persistence | QA + SEC; BYOK/provider/Settings suites |
| Developer/TUI/MCP/action/extension | Existing key owner policy, scopes/limits/errors, supported package install/version, headless CLI, explicit extension import/autofill, retries/idempotence | ENG + QA; package jobs; npm publisher status separate |
| Offline/PWA/mobile | Install/update/old worker, offline source/PDF, reconnect, owner switch/signout purge, screen keyboard, rotation, safe area and zoom | QA; PWA/offline specs, actual devices separately |

## 6. Compilation, latency and cost

- [ ] Cover pdfLaTeX/XeLaTeX/LuaLaTeX only where supported by the approved renderer;
  compiler/image/font/trusted-format/options all participate in cache identity.
- [ ] Bind immutable accepted PDF, SyncTeX and geometry to source revision/hash;
  output may not become current after supersession, cancellation or owner change.
- [ ] Test one running/one replaceable pending preview, manual/automatic overlap,
  interrupted stream, reconnect and terminal recovery without duplicate billing.
- [ ] Validate multi-pass/auxiliary convergence, warnings, missing glyphs, invalid PDF,
  timeout, output cap, renderer exit and cleanup in approved functional fixtures.
- [ ] Independently authorized renderer boundary certification is retained separately;
  ordinary compile permission or a configuration tuple never substitutes for it.
- [ ] Instrument action → API preparation/admission → dispatch → queue wait → worker
  initialization → source preparation → TeX passes → output validation → concurrent
  artifact uploads → acceptance/publication → download → browser first paint.
- [ ] Use one clock domain per duration or explicit correlation; do not double-count
  overlapping stages, assume queue zero, or call download completion first paint.
- [ ] Separate synthetic instrumentation overhead from user-perceived latency. Keep
  real rendered artifact identity/hash; never refetch and label it original capture.
- [ ] Benchmark same source/template/compiler/settings/image, fixed resource profile,
  cache state and concurrency for old/new comparisons. Report raw samples, sample
  size, p50/p95/max, failure rate, warmup policy and confidence/limitations.
- [ ] Measure cold process/VM, warm uncached, exact cache hit, saved owner and guest,
  ordinary/heavy documents, burst/overlap and cancellation. Include first job.
- [ ] Retain the dated 18.823s guest / 57.736s overlapping saved-editor production
  baseline and unresolved local regression in #1820; do not replace it with
  direct-TeX time or a mocked browser timing.
- [ ] PRODUCT approves end-to-PDF latency targets; existing API p95 <2s and service
  SLOs are distinct. Tune pool/region/concurrency only after measured bottlenecks
  and a bounded cost/capacity decision, not by guessing production settings.
- [ ] Confirm no duplicate provider charges, render jobs or uploads from retries;
  metered accepted failure receives one refund, uncertain owned work is not refunded.

## 7. Dodo-only billing and commercial readiness

Dodo is the only active provider. Historical ledger preservation is not a legacy
provider fallback. Use [BILLING_DODO.md](BILLING_DODO.md), not a fabricated live setup.

- [ ] Safe-disabled mode passes startup, complete read-only schema/aggregate checks,
  recognized lineage, historical access cutover and existing-Dodo servicing needs.
- [ ] Existing live/pending subscriptions/intents remain serviceable with new sales
  disabled. Cancellation/recovery are authenticated and owner-bound.
- [ ] Live merchant, offered product IDs, amount/currency/tax-inclusive quote,
  recurrence/duration and exact SKU grants match the immutable local quote.
- [ ] Checkout return URL never grants paid access by itself. Signed webhook and
  authenticated provider reconciliation verify customer/product/intent identity.
- [ ] Cover duplicate/reordered/retried webhooks, immutable event identity, signature
  age/body errors, inbox crash recovery and parallel coupon reservation.
- [ ] Test upgrade/downgrade/renewal/past-due/cancel/expire and one-time lifetime
  separately. Family/SKU capability and quota snapshots remain correct.
- [ ] Verify refund/partial refund/failed refund/duplicate refund handling and access
  effect under separately approved sandbox/live transactions and spending bounds.
- [ ] Production rejects test-mode keys; test/live modes cannot mix. Missing keys do
  not justify enabling test billing or asserting live acceptance.
- [ ] BILL approves receipts/invoices/tax/refund/support/cancellation disclosures and
  merchant-of-record wording; LEGAL verifies contract/public copy consistency.
- [ ] Only accepted SKUs appear purchasable; disabled purchases show a clear state
  without broken buttons. Returning customers retain appropriate servicing.

## 8. Security, privacy, auth and data ownership

This checklist contains outcomes, not credentials or exploit instructions.

- [ ] Track the #1683 owner-waiver disposition and residual risk: the accounts
  were declared stale, rotation was waived, and no rotation was performed. If any
  credential is later found live, disable/rotate and invalidate affected sessions
  under a new private procedure, retaining nonsecret attestation. Do not mark
  this item as rotation verification.
- [ ] Email/OAuth/MFA/passkey/reset/recovery use actual intended domains/callbacks,
  session/cookie policy and owner binding; account changes invalidate stale work.
- [ ] Exercise ordinary cross-owner and role-denied reads/writes across resumes,
  versions, jobs, artifacts, comments, teams, tenants, exports and public links.
- [ ] Source/CAS/builder detachment, generation/owner fencing and concurrent saves
  retain user content; no stale callback overwrites another document or owner.
- [ ] Public sharing is opt-in, redaction is fail-closed and original private objects
  remain private. Validate intended URL expiry and deletion/retention behavior.
- [ ] Logs, traces, telemetry and error reports omit source, prompts, personal fields,
  provider keys and credential-derived reversible/unkeyed identifiers.
- [ ] No session-recording SDK on document surfaces; consent/accessibility and
  security controls remain reachable when optional features are disabled.
- [ ] Current dependency audit/CodeQL/privacy gates pass without suppression or
  unsafe version overrides; pending dependency PRs are evaluated, not bulk-merged.
- [ ] Upload/archive/parser limits and trusted source URL import boundaries have
  reviewed tests. Run any adversarial isolation probes only within separately
  authorized scope; no existing restriction is overridden by this checklist.
- [ ] LEGAL validates Terms, privacy, retention/deletion/export process, subprocessors,
  data residency statements, support/privacy contacts and incident obligations.
- [ ] Verify actual deletion/export requests and backup-retention handling according
  to published process; never promise nonexistent self-service deletion.

## 9. Operations, migrations, rollback and resilience

- [ ] One recognized Alembic head; upgrade representative prior supported revisions
  on disposable databases; preserve financial history, ownership and grants.
- [ ] Test downgrade refusal where data loss is unsafe. Rollback need not mean a
  destructive schema downgrade; retain compatible code/image rollback plan.
- [ ] Freeze exact tested source, then renderer input validation → billing
  preflight → renderer preflight → commit-scoped schema cutover and distinct
  forward-recovery approval → migrations → backend deploy → health/catalog
  verification in order. Before approval, establish the serving fleet and DB
  revision, drain legacy writers/readers, and verify the recovery image separately;
  source checks and a green frontend deployment do not supply those facts.
- [ ] Check automatic frontend delivery independently. With backend held, optional
  UI must give clear unavailable states, preserve recovery, and not assume a
  successful matching backend deploy because Vercel is green.
- [ ] Verify current Redis queue/cache bindings without exposing URLs or credentials;
  authoritative monthly capacity, error rate and burn alerts have an owner.
- [ ] Investigate command load from HTTP admission, job polling, streaming events,
  maintenance and cold-start PINGs. Application counters are partial; batching
  network requests does not prove reduced provider billable commands.
- [ ] Backup Redis transport matches actual native clients; REST endpoints/tokens
  are not assumed interchangeable with native TLS Redis URLs. Keep configuration
  values in approved secret handling, not code, documentation or test logs.
- [ ] Automatic failover never treats quota/OAuth state on the cache client as
  disposable. Require one active writer, ownership epochs/fencing, bounded
  circuit-breaking, health criteria, coherent state and a failback plan.
- [ ] Fault-injected isolated tests prove no duplicate paid work/refund, quota
  reset, lost cancellation, cross-owner access or stuck admitted jobs across
  primary failure, partial recovery and failback. Do not test this on live data.
- [ ] Pre-agree exhaustion response and spend approvals. Do not run MONITOR on user
  traffic or rotate databases casually: in-flight jobs/tickets/counters can be lost.
- [ ] Capture DB backups/PITR plus object-store consistency, encryption/access,
  retention, destination and success alerts. Local gzip integrity is not restoration.
- [x] Oct 16 isolated rehearsal: restore 61 tables, verify counts/hashes, migrate
  the temporary copy using the recorded recovery and candidate sources, start the
  application to `/readyz` 200, and remove the temporary DB after connections drain.
  This does not verify production restore, artifact-by-artifact recovery, RPO/RTO
  or the fresh recovery point required at actual cutover; see [the dated record](audits/resume-engine/acceptance-2026-10-16/README.md#recovery-and-production-preflight).
- [ ] At an authorized cutover, verify a fresh recovery point and the exact
  hold-capable recovery image, required artifact identities, RPO/RTO and startup;
  record approval and cleanup before traffic release.
- [ ] Restore tooling refuses destructive continuation if safety backup/compression
  or recreation fails and detects SQL statement failures. Actual restore remains
  a separately approved operational action, not part of routine tests.
- [ ] Test worker crash/restart/duplicate dispatch/lease expiry, storage failure,
  Redis loss, DB pool saturation, mail queue recovery and external-provider outage.
- [ ] Verify scheduled cleanup/retention never removes active owned artifacts and
  retry/dedupe permits bounded recovery without unbounded background work.
- [ ] SLOs, alert delivery/on-call acknowledgement, useful dashboards and incident
  runbooks work in the actual deployed topology. A checked-in dashboard is not live.
- [ ] Dependency work uses pinned/reproducible lock generation, patch integrity,
  clean install, minimum supported Node/Python, scoped review and exact-head CI.
  Next's vendored renderer patch must survive upgrades with paired causal proof.

## 10. Accessibility, mobile, SEO and GEO

- [ ] Keyboard-only core journey, semantic names/headings, focus return/traps,
  validation announcements, contrast, high-contrast and 200–400% zoom accepted.
- [ ] Named screen-reader/browser combinations tested (not inferred from ARIA or
  automated scan); PDF textual accessibility limitations disclosed separately.
- [ ] Reduced-motion preference covers JavaScript transforms and CSS animations;
  no essential workflow relies on animation or pointer-only dragging.
- [ ] Actual narrow device keyboard/rotation/touch, PDF toolbar, dialogs and long
  names/errors accepted. Browser emulation alone is not real-device evidence.
- [ ] Public canonical URLs, per-page titles/descriptions/OG assets and robots/sitemap
  agree with intended domain and public/private route ownership.
- [ ] Private/app/auth/recovery pages return appropriate noindex directives. Robots
  disallow is not access control and can prevent crawling a later noindex; verify
  existing index removal independently rather than promise immediate deindexing.
- [ ] Sitemap contains reachable public destinations, not login-only tools. Public
  portfolio/share discoverability follows explicit product/user publication policy.
- [ ] Structured data matches visible factual content; no invented ratings, catalog
  totals, prices, legal entity or ATS/employment outcomes.
- [ ] GEO/agent-readable pages and llms.txt accurately describe scope, citations,
  account requirements and supported integrations. No promise of search/AI ranking.
- [ ] Reconcile public release notes, FAQ, Terms and privacy; historical no-training,
  performance or unlimited-plan statements need current substantiation.
- [ ] Validate redirects/404s, crawl/rendered HTML, social preview images and target
  Search Console ownership/indexing through existing authorized operator access.

## 11. Verification commands and safe evidence collection

Run from a clean checkout of the final source with the documented local isolated
stack and supported Node 22 / pnpm 10 / Python environment. See
[local-dev.md](local-dev.md), [CI policy](CI.md) and the workflow's exact commands.
Never point these tests at production. The repository's test fixtures may clean
reserved test databases, so the `_test` database and dedicated Redis DBs are
mandatory. Do not copy a production `.env` into a test checkout.

```bash
# Static privacy/claim guards, no providers
bash scripts/ci/no-session-recording.sh
bash scripts/ci/no-plaintext-credentials.sh
bash scripts/ci/no-unsubstantiated-marketing-claims.sh
node --test scripts/ci/classify-changes.test.mjs

# Frozen dependencies and frontend contract
pnpm install --frozen-lockfile
pnpm --dir frontend verify:next-hydration
pnpm --dir frontend test:unit
pnpm --dir frontend exec tsc --noEmit --incremental false
pnpm --dir frontend lint
pnpm --dir frontend build

# Backend with documented isolated PostgreSQL/Redis services
make test-backend
# Select no-infrastructure suites only when their fixtures do not need services.
# Never set SKIP_INFRA_CHECK to manufacture a full integration pass.

# Existing production-bundle browser contracts (synthetic API fixtures)
cd frontend
pnpm exec playwright test --config=playwright.capabilities.config.ts --workers=1 --retries=0
pnpm test:quality --retries=0
# Also run the exact editor/Settings/hydration/real-preview/full-stack commands
# selected by .github/workflows/ci.yml, then the feature-specific specs changed.
```

- [ ] Save terminal pass/fail/skip counts, command, source SHA, dependency/runtime
  versions, fixture provenance, browser projects and artifact digest.
- [ ] Preserve original failure and regression red→green proof; classify environment
  limits explicitly. Borrowed dependencies and mocked providers are limited evidence.
- [ ] No empty fixture matrix, all-skipped run or diagnostic retry can satisfy a gate.
- [ ] Before merge, inspect the current main delta and rerun impacted checks; before
  release, verify actual serving identities and feature/provider behavior again.

## 12. Sign-off template

| Item | Named owner | Date / source and runtime | Evidence | Decision |
|---|---|---|---|---|
| Scope / deferred capabilities / language limits | Unassigned | Pending | Pending | HOLD |
| All offered feature controls + roles/plans | Unassigned | Pending | Per-ID matrix | HOLD |
| Core guest and saved-owner journeys | Unassigned | Pending | Pending | HOLD |
| Renderer / migrations / deployment parity | Unassigned | Pending | L01–L03 | HOLD |
| Identity remediation / privacy / Terms | Unassigned | Pending | L04/L12 | HOLD |
| Capacity / recovery / alerts / support | Unassigned | Pending | L05/L08 | HOLD |
| Paid billing (only for paid release) | Unassigned | Pending | L13 | HOLD |
| Performance / accessibility / mobile / discovery | Unassigned | Pending | L09–L11/L14 | HOLD |

Release approval must name what was actually accepted, the remaining risks and
any limited beta audience. This checklist itself does not approve a deployment,
financial transaction, credential change or production data operation.

## 12. Operational note — 2026-11-02 traffic release on spare authority

Owner-ordered spare cutover (capital-malamute) executed and verified; this note
records facts, not a launch approval. Gates L01–L15 remain HOLD unless separately
accepted per row above.

- Serving backend `e62b99d7880ed10c0bda72dab32774cd07d164e7`, Vercel frontend at the
  same SHA. `/health` healthy, `/readyz` ready, `/jobs/health` healthy.
- Redis authority: frozen gen 1 (`quota_exhausted`), handed to spare gen 2
  (`spare_handover_fresh_start`, fresh baselines, prior unknowns quarantined).
  Binding `latexy-redis` fingerprint `62a4db4f…7909e7` verified serving.
- Ordinary traffic returns 401 (auth enforced) instead of 503 hold.
- Billing stays `safe_disabled`; live Dodo acceptance still requires merchant,
  products, webhook, and separately approved transactions. No live sale made.
- Google sign-in handshake verified to the Google consent screen; full
  account-session acceptance needs an owner click-through retest post-release.
