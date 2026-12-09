# External blockers: 21 disposition rows

`audit/inventory/http-disposition.csv` has 636 rows; exactly **21** are marked
`blocked`. This is the grouped list of what is actually missing. The other 615
rows are verified or covered by in-repo fixtures. The count moved from 58 to 44
after the live HTTP recheck (4 rows) and the Dodo test-mode run (10 rows), then
to 33 after the OAuth setup and GPT-6 AI fix (11 rows), to 31 after the
production integration e2e run moved Google Drive export and Mendeley import
to tested (2 rows), to 29 after the post-deploy GitHub project-import re-run
(2 rows), to 23 after the browser disconnect and Zotero passes (6 rows), to 22
after the GitHub disconnect fix released as `29469448` (1 row), and to 21 after
the Zotero disconnect passed (1 row). No OAuth disposition row remains blocked.

## Credentials/fixtures that are already present

Do **not** request these again: `DODO_TEST_*`, `DODO_TEST_WEBHOOK_KEY`,
`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `API_KEY_ENCRYPTION_KEY`.

## Blocked rows by access needed

| Group | Rows | What is missing | Minimum to unblock |
|---|---:|---|---|
| Dodo test-mode coupon validation | 1 | Provider test coupon | Create a test-mode Dodo percentage discount matching a local `coupon_codes` row, then exercise checkout with the code. |
| Local billing state only | 5 | Seeded DB rows; no provider call | Failed `billing_webhook_events` row; pending `admin_refund_requests` tied to a settled `payments` row + second admin; active `coupon_codes` row. |
| Resend email webhook | 2 | Missing webhook secret | `RESEND_WEBHOOK_SECRET` (Svix `whsec_...`) for a synthetic signed event. Real delivery/bounce needs a test inbox and full-access key. |
| Student verification | 2 | Token fixture | Redis `student_plan_verify:<token>` payload or a test mailbox link; Dodo test key for the success path. |
| OAuth provider integrations | 0 | All rows tested | GitHub sync/import, Dropbox sync, Google Drive export, Mendeley import, Zotero connect/complete/import, and all five disconnects pass production e2e. Operational follow-ups: Zotero reconnect needs a fresh 2FA code; GitHub reauthorization is blocked by stuck org access on the GitHub consent page. |
| External fetch/ATS/DNS | 7 | Egress/public fixtures/authorization | Allow egress; one DOI/arXiv ID, public ORCID iD, public Greenhouse/Lever job URL, public job posting, public portfolio URL. ATS submission needs user-controlled test postings + permission; DNS needs a test domain with a CNAME. |
| LLM-backed AI | 4 | Keys present but unproven; remaining code paths | The three GPT-6 routes are fixed and tested live. Remaining LLM rows need a working provider fixture or code review (`/career/analyze`). |

## Ready without new provider credentials (19 of 21)

- 5 local billing checks/transitions (seed DB rows only).
- 3 remaining public fetch/preview rows (egress + public identifiers).
- 4 fixture/permission-only (ATS test posting, DNS domain, public portfolio URL, working LLM).
- 1 Dodo test-mode coupon fixture.
- 2 student-verification token/mailbox fixtures.
- 0 OAuth consent/import/export rows; all OAuth dispositions are tested.
- 4 remaining LLM rows.

Only **2 of 21** require a secret genuinely absent from the local environment:
**2 Resend rows**.

## Current status (2026-12-09)

`29469448` is deployed (held run 48242150981, release run 48242704275; backend
app `ap-81StgCTsGUVBfiGHwtr6m0`). The post-deploy GitHub project import returned
six projects with populated summaries. The T3 Code preview browser completed the
settings disconnect pass: Dropbox, Mendeley, Google Drive, GitHub and Zotero all
issued the DELETE and changed to Connect; the first four reconnected, while
Zotero reconnected successfully after a fresh 2FA code, password reauth and
Accept Defaults; its connect/complete/status/collections/import all returned 200.
GitHub reauthorization is blocked by stuck org access on the GitHub consent page
(Camarin-AI and Evva-Health remain on Loading/Request; the Authorize button is
disabled).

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

## Dodo test-mode evidence (2026-12-07)

Environment: local backend at `127.0.0.1:8030`, local Postgres `latexy`,
`DODO_MODE=test`, and Dodo's official sandbox relay. No live key or live charge
was used. Synthetic identity: `qa-dodo-2026-12-07-1796640182@example.test`.

| Check | Result |
|---|---|
| Hosted checkout | `cks_0NtYxKAXsgOP9n0Pt3YTY`, BYOK monthly, `19900` INR |
| Test card | Documented Indian sandbox Visa, alphabetic cardholder |
| Provider payment | `pay_0NtYxdf7GPx5d2wdi6fmK`, `succeeded` |
| Provider subscription | `sub_0NtYxdfZBlXv3Q3mkZTqz`, `active` |
| Authenticated reconcile | HTTP 200, request `0fe7ff1b-d5a2-40c2-86ea-bac3e226a604`; local BYOK active and payment `paid` |
| Cancellation | HTTP 200, request `3d6b9638-2ec7-4a42-be5d-5cba2ae808e4`; provider `cancel_at_next_billing_date=true`; local `cancel_scheduled` |
| Refund rejected path | HTTP 200, request `76eebc5a-ccc2-46d7-a949-c6b419b18d54`; no provider call |
| Refund approved path | HTTP 200, request `15410be3-11b0-4326-805e-3165bb2a452a`; second admin |
| Refund executed | HTTP 200, request `97b31a97-697d-4bd7-9f0d-d1af61fd5432`; provider refund `ref_0NtYyYEVkNvfjmtZKGjtZ` |
| Refund reconciled | HTTP 200, request `c8986dfa-3440-4d63-931e-365262b93b8c`; provider `succeeded`, local payment `refunded` |
| Alias create | HTTP 200, request `6f6a7d81-5a70-46df-b4ff-e4ce9c4f8d2a`; unpaid checkout `cks_0NtYzEQXHP3HjokV43hbP` |
| Alias cancel | HTTP 200, request `63870028-25b8-498c-b204-b0f007834c6d` |
| Alias reconcile | HTTP 200, request `363c5429-54ca-4b98-81cc-1552d1cf60a4` |

Real Dodo relay webhooks processed by `/billing/webhook`:
`msg_3N8tYWPKrtapMmyy4pzfmVQ4wwu` (`subscription.updated`),
`msg_3N8tbeZiL6cbiEAZMjrYQyZowZ6` (`refund.succeeded`),
`msg_3N8t4FzY2rhZEdIHeT3YdVQwIGP` (`subscription.active`),
`msg_3N8t4GGpQIgm1DxNZEWa1YvYEeX` (`subscription.updated`),
`msg_3N8t4GivJKpG2sjvHdeJ0SEfHMl` (`subscription.renewed`) and
`msg_3N8t4HabeovV7kzCZoHXMis5CYR` (`payment.succeeded`).

A synthetic Standard-Webhooks `payment.succeeded`, signed with the existing test
webhook key, was also accepted as `msg_synthetic_bfabff58a1414b869141780b851bccb6`.
Posting the same envelope to `/billing/dodo/webhook` returned duplicate-ok HTTP
200. Ten rows moved to `tested`: the three Dodo subscription aliases,
`/subscription/reconcile`, both webhook aliases, and the four admin refund
actions. The blocked inventory is now **44** rows.

Caveats: this is local test-mode evidence, not a live charge or production
provider proof. The unpaid alias checkout and synthetic local rows remain in the
disposable local database. Admin webhook acknowledge/reconcile/replay and
coupon validation remain blocked.

## OAuth apps and GPT-6 AI fix (2026-12-07)

Five provider apps are configured and the dedicated `latexy-oauth` Modal secret
is created in `main`; the secret binding was merged in #2471 and released as
`3196d150` (held run https://github.com/sanskarpan/Latexy/actions/runs/47880210009,
release run https://github.com/sanskarpan/Latexy/actions/runs/47881186097).
Secret values are not in the repository.

| Provider | Connect | Complete | Result |
|---|---|---|---|
| GitHub | POST 200, 23:12:51 IST | POST 200, 23:15:19 IST | Connected as `sanskarpan`; production settings UI |
| Google Drive | POST 200, 23:15:36 IST | POST 200, 23:15:59 IST | `drive.file` consent; Google Drive connected |
| Dropbox | POST 200, 23:16:11 IST | POST 200, 23:16:38 IST | App-folder consent; Dropbox connected |
| Mendeley | POST 200, 23:18:24 IST | POST 200, 23:18:35 IST | Mendeley connected |

The settings UI and Modal access logs confirm the four connect/complete pairs.
The GitHub app used the existing `Ov23liE0FU50TnRzYtNt` client with the new
production callback; Google Drive reused the existing web client and added the
callback plus `drive.file`; Dropbox uses app `qylz3mveofjmjwl` with
`account_info.read` and `files.content.read/write`.

Zotero is configured (`c9e82c8c8b2fd596fb4b`, browser callback). On 2026-12-09
the owner completed the Zotero login with OTP `030279` and accepted the app
defaults; connect and complete returned 200, and status/collections/import all
returned 200. The new library is empty, so import returned `entries_count: 0`.
Zotero disconnect still needs another 2FA code and remains blocked.

The settings disconnect pass on 2026-12-09 confirmed the #2473 client fix:
Dropbox, Mendeley and Google Drive each issued the DELETE, changed to Connect,
and reconnected through the provider's consent screen. GitHub's first DELETE
exposed a real 500 because `httpx.AsyncClient.delete()` does not accept `json=`;
PR #2474 fixed it and released it as `29469448`. After the release the GitHub
DELETE returned 200 and the card changed to Connect GitHub. GitHub
reauthorization is currently blocked on the consent page: the Authorize button
stays disabled while Organization access for Camarin-AI and Evva-Health remains
on Loading/Request. No org approval request was sent.

### Integration e2e (2026-12-08)

A disposable production resume exercised the remaining sync/export/import
surfaces. Evidence is in
`audit/evidence/oauth-integration-e2e-2026-12-08/`.

| Surface | Result |
|---|---|
| GitHub sync | Enable 200, create/update pushes 200, remote-conflict push 409, pull 200 with local update, push after pull 200, disable 200. |
| Dropbox sync | Enable 200 with initial upload, push 200, pull 200 returned the pushed copy, disable 200. |
| Google Drive export | Compiled PDF export 200 `created`, second export 200 `updated` for the same app-owned file. |
| Mendeley import | Disposable reference imported with `entries_count: 1` and non-empty BibTeX. |
| GitHub project import | Post-`114fe88f` re-run completed with six projects and populated summaries (bullets 4/4/4/4/3/2). |

### Integration e2e (2026-12-09)

Evidence is in
`audit/evidence/oauth-integration-e2e-2026-12-09/disconnects-and-zotero.json`.

| Surface | Result |
|---|---|
| Dropbox disconnect | Settings DELETE 200, card changed to Connect, OAuth reconnect succeeded. |
| Mendeley disconnect | Settings DELETE 200, card changed to Connect, OAuth reconnect succeeded. |
| Google Drive disconnect | Settings DELETE 200, card changed to Connect, Google consent reconnect succeeded. |
| GitHub disconnect | After `29469448`: DELETE 200, card changed to Connect. Reauthorization blocked by stuck org access on the consent page. |
| Zotero connect/complete | 200; connected as `@sanskarpan` (user 22858777) after OTP. |
| Zotero collections/import | 200; empty library, `entries_count: 0`. |
| Zotero disconnect | After `29469448`: DELETE 200, card changed to Connect; fresh 2FA code + password reauth + Accept Defaults reconnected successfully. |

All five disconnect rows are now tested. The remaining OAuth work is the GitHub
reauthorization (blocked by stuck org access on GitHub's consent page), not a
blocked HTTP disposition.

After `3196d150`, the three GPT-6 production routes succeed with valid output:

- `POST /ai/generate-latex` — HTTP 200, request `c3c8b3ba-181b-46ab-9f02-aa08545b4965`.
- `POST /ai/generate-math` — HTTP 200, request `7b48d56c-a06e-4c52-86cd-e51af9828902`.
- `POST /ai/phrase-library` — HTTP 200, request `08fe5893-21ed-430a-a646-46d0f2c32ed3`.

The fix routes `settings.OPENAI_MODEL` calls through
`completion_parameter_kwargs`, so GPT-6 receives `max_completion_tokens` and
default temperature instead of HTTP-400-rejected `max_tokens`/temperature.
Three AI rows moved to tested; four LLM-backed rows remain. The blocked
inventory is now **31** rows.
