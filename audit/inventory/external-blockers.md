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
