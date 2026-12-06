# External blockers: 58 disposition rows

`audit/inventory/http-disposition.csv` has 636 rows; exactly **58** are marked
`blocked`. This is the grouped list of what is actually missing. The other 578
rows are verified or covered by in-repo fixtures.

## Credentials/fixtures that are already present

Do **not** request these again: `DODO_TEST_*`, `DODO_TEST_WEBHOOK_KEY`,
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `API_KEY_ENCRYPTION_KEY`.

## Blocked rows by access needed

| Group | Rows | What is missing | Minimum to unblock |
|---|---:|---|---|
| Dodo test subscription/refund/actions | 9 | Authorization + seeded fixtures | Keep `DODO_MODE=test`; approve test-mode checkout/cancel/reconcile/refund; seed a test payment/subscription/refund or allow test-card creation. No live keys/charges. |
| Dodo signed webhook ingestion | 2 | Synthetic signature + seeded intent | Existing test webhook key; synthetic Standard-Webhooks signature + valid envelope + seeded checkout intent. |
| Local billing state only | 5 | Seeded DB rows; no provider call | Failed `billing_webhook_events` row; pending `admin_refund_requests` tied to a settled `payments` row + second admin; active `coupon_codes` row. |
| Resend email webhook | 2 | Missing webhook secret | `RESEND_WEBHOOK_SECRET` (Svix `whsec_...`) for a synthetic signed event. Real delivery/bounce needs a test inbox and full-access key. |
| Student verification | 2 | Token fixture | Redis `student_plan_verify:<token>` payload or a test mailbox link; Dodo test key for the success path. |
| OAuth provider integrations | 20 | Five OAuth apps + consenting test accounts | GitHub, Google Drive, Dropbox, Zotero, Mendeley: client ID/secret, exact redirect URI, test-account consent. |
| External fetch/ATS/DNS | 9 | Egress/public fixtures/authorization | Allow egress; one DOI/arXiv ID, public ORCID iD, public Greenhouse/Lever job URL, public job posting, public portfolio URL. ATS submission needs user-controlled test postings + permission; DNS needs a test domain with a CNAME. |
| LLM-backed AI | 7 | Keys present but unproven; one possible code defect | Validate the existing OpenAI/Anthropic key, model and quota; `/career/analyze` 500 may be a code defect, not credentials. |
| LanguageTool spell-check | 1 | Egress/policy | Allow `https://api.languagetool.org/v2/check` or set `LANGUAGETOOL_LOCAL_URL`. |
| OAuth-failure telemetry | 1 | Over-blocked; no provider | Synthetic `{provider, failure_code}` request with an existing pro token. |

## Ready without new provider credentials (18 of 58)

- 5 local billing checks/transitions (seed DB rows only).
- 1 OAuth-failure telemetry (synthetic payload).
- 2 Dodo signed webhooks (existing test key + synthetic signature + seeded intent).
- 5 public fetch/preview (egress + public identifiers).
- 1 LanguageTool (public egress or self-hosted URL).
- 4 fixture/permission-only (ATS test posting, DNS domain, public portfolio URL, working LLM).

Only **22 of 58** require a secret genuinely absent from the local environment:
**20 OAuth rows + 2 Resend rows**.

## Current status (2026-12-05)

The in-app T3 Code browser is not attached to this session (`tabs.list` returns
`connected: false`), so the Resend dashboard, the live inbox, and any
browser-only provider console cannot be opened. All 58 rows remain externally
blocked. The 18 rows above still need explicit approval (and, for the public
fetch/ATS/DNS rows, public fixtures) before they can be exercised; the 5 local
billing rows and 2 signed Dodo webhook rows are test-environment work, not
production evidence.

## Browser evidence added (2026-12-06)

The T3 Code preview browser is attached and signed in with the owner account.
Read-only Resend dashboard evidence:

- `latexy.xyz` is `Verified` (added 2026-11-20), Resend Forge `Ready`, provider
  GoDaddy, sending region Tokyo. DKIM `resend._domainkey` and the `send` /
  `rsend` SPF CNAMEs are `Verified`; DMARC is `v=DMARC1; p=quarantine`.
- Webhook `https://sanskarpandey2004--latexy-backend-fastapi-app.modal.run/webhooks/resend`
  is `Enabled`. The `Latexy Production` key is sending-only. Suppressions list
  is empty and no inbound email has been received.
- 7-day Resend view: 5 `latexy.xyz` sends, 2 delivered, 3 bounced, 1 complaint.
  Every message is synthetic audit/E2E traffic (`delivered@resend.dev`,
  `bounced@resend.dev`, `complained@resend.dev`, `example.test`, `latexy.dev`),
  not a customer. The >98% real-traffic criterion in #2300 therefore remains
  unmet; the synthetic rows are not production evidence of deliverability.
- Live Better Auth verification and reset both delivered end-to-end to
  `sanskarpandey2004+latexy2300a@gmail.com`: verification ID
  `01a24b6a-a6a9-7e37-b7ca-757cb1ccbb18`, reset ID
  `01a24b6a-f982-7e18-83cf-07a666367025`, both `Delivered` 2026-12-06 18:23.
  The verification link reached `/verify-email?verified=1`; the reset POST
  returned `{"status":true}`.
- Privacy delivery: a Gmail message to `privacy@latexy.xyz` was sent at 17:23
  local. The ImprovMX console (signed in as the same Gmail owner) shows the
  alias forwards to `sanskarpandey2004@gmail.com`, and the domain log records
  `2.0.0 Email queued for forwarding` at 17:23:52 followed by
  `2.0.0 OK ... gsmtp` from `mail2.mxpn1.infra.improvmx.com` to
  `gmail-smtp-in.l.google.com` at 17:23:54. The forwarded copy is absent from
  this Gmail, including spam and trash, because the sender and forwarding
  destination are the same mailbox and Gmail de-duplicates the loop; treat the
  provider log as one-way delivery evidence, not as inbox proof. Two-way reply
  proof for #1732 remains blocked: ImprovMX SMTP sending is paid-plan only and
  no `privacy@latexy.xyz` send-as identity is configured.

The Resend dashboard does not unblock rows that need a signed Svix event, a
real recipient inbox under our control, or provider-side authorization. Those
rows keep their `blocked` disposition in `http-disposition.csv`.

## Live HTTP recheck (2026-12-07)

The Modal workspace was re-enabled after a temporary account-level disable.
Using the signed-in admin session:

- Four rows moved to `tested` with live 2xx evidence:
  - `POST /ai/spell-check` — 200, request `ebd723fb-53ed-4064-aebf-5708392dc2cf`.
  - `POST /references/fetch` — 200, DOI `10.1038/nature12373`, request
    `7f40d9fe-8b15-4a04-9178-354218c2f701`.
  - `POST /references/fetch-orcid` — 200, public ORCID
    `0000-0002-1825-0097`, request `c110e17f-d26f-4e3e-bfc3-23209d833e85`.
  - `POST /analytics/signup/oauth-failure` — 202, `provider=google`,
    `failure_code=state_mismatch`, request
    `d419fb26-8c6b-407a-926c-4c24681a8aea`.
- Three AI rows now have live failure evidence instead of "unproven":
  `POST /ai/generate-math` (502, `9de32a0d-be25-4659-9b9e-56618118dc10`),
  `POST /ai/generate-latex` (502, `d61e0a37-f1f3-4745-888c-434bff50136d`) and
  `POST /ai/phrase-library` (502, `beb90ad7-447e-4298-8892-cb173d3d13fc`).
  The provider returned invalid/unsafe output; these remain blocked pending a
  real AI provider fix.
- Five OAuth `connect` endpoints return **503 because the provider apps are not
  configured**, not because consent is missing:
  GitHub (`1d25f307-c11a-4fca-a71a-fb3965df1a66`), Google Drive
  (`a2e436c7-0673-4ee8-8e95-b422e5f7c651`), Dropbox
  (`7c5427c7-8c23-46a9-95c1-37992cee05ac`), Zotero
  (`b3393e0a-22b3-4825-a032-9bfd7adfe3db`) and Mendeley
  (`c9239caa-1d10-4438-bbc6-3d019cc7eec2`). The complete/disconnect/import
  rows remain blocked behind the same app credentials.
- The blocked inventory now has **54** rows: 4 of the original 58 are tested,
  and the other 54 keep their exact residual. No other disposition changed.
