# HTTP disposition summary - 2026-11-27

> **Current counts (2026-12-07): 603 tested / 33 blocked.** This page keeps the
> 2026-11-27 baseline below. The live recheck moved four rows, the local Dodo
> test-mode run moved ten more, and the OAuth/GPT-6 release moved eleven more;
> see `audit/inventory/external-blockers.md` for the current groups and evidence.

Source schema: `audit/inventory/openapi-source.json` (558 paths / 636 operations at deployed backend SHA `ee1a405d`). The live `/openapi.json` and `/docs` are disabled (404), so the source schema is the only complete schema.

Full per-operation table: `audit/inventory/http-disposition.csv` (636 rows). `audit/inventory/http.csv` carries the same `status` and `notes`.

## Counts

| Disposition | Operations | Share |
|---|---:|---:|
| Tested live | 578 | 90.9% |
| Blocked, with reason | 58 | 9.1% |
| **Total** | **636** | **100%** |

Tested by method: GET 258, POST 230, PATCH 38, DELETE 38, PUT 12, HEAD 2.
Blocked by method: POST 50, GET 3, DELETE 5.

The 578 tested count includes 366 operations exercised in the local #2359 fixture sweep
(`audit/inventory/fixture-coverage-2359.md`, `http-disposition-2359-run.json`,
`http-disposition-2359-admin.json`). Those rows were executed against the local
test Postgres/Redis with isolated `audit2359-*` fixtures, not production.

## What "tested" means

- GET: live request from the audit workstation with a cohort token or anonymous; status, latency, request id and body size are in `http-disposition.csv`. These were the 10:41-11:12 UTC sweep plus targeted rechecks.
- Non-GET: request actually observed in a cohort or event evidence file (`audit/plans/*`, `audit/events/ws-audit.md`, or the temp raw evidence). Request ids are carried where the evidence captured one. Some rows show both success and failure statuses (for example `/byok/api-keys` returned 500 for a rejected key and 200 for an unvalidated key).

## Blocked reasons

| Reason | Count |
|---|---:|
| Provider callback, mailbox, OAuth consent or external network fetch | 35 |
| Live payment/provider action or financial state machine | 16 |
| AI/LLM provider credential unavailable in the local environment | 7 |

Blocked is a safety disposition, not an assertion that the endpoint is broken. The most material untested surfaces are:

- **Live payment/provider execution**: Dodo checkout, refunds, webhooks and reconciliation are never replayed; 16 rows remain blocked.
- **OAuth/provider callbacks**: GitHub/Dropbox/Google Drive/Zotero/Mendeley consent, disconnects and imports need a real consent screen or mailbox (39 rows including external URL/DOI/ATS/DNS fetches).
- **AI provider calls**: five AI endpoints return 503 without an OpenAI credential; `/career/analyze` returns 500 and remains a finding; `/ai/spell-check` needs LanguageTool.
- **Local object-store binding**: the admin artifact cleanup row is executed as a guarded 409 refusal because the local bucket is intentionally not database-bound.

The previous 275 path-parameter and 101 safe-mutation rows were closed by the reusable fixture factory in `backend/test/audit/fixture_factory.py`; see `fixture-coverage-2359.md` for per-domain results and cleanup proof.

## Operations outside the schema

The independent coverage auditor found **674 registered operations** in code versus 636 in the source schema. The 38 hidden operations are 35 admin routes plus `/livez`, `/readyz`, `/metrics`; all are registered with `include_in_schema=False`. They are inventoried in `audit/inventory/http-coverage-audit.csv` and diffed in `audit/inventory/coverage-diff.md`. `/readyz` and `/jobs/health` were tested; the hidden admin routes were not, for the same safety reasons above.

## Evidence quality

- Every tested row has a timestamped source and, for GET, a live status/latency/request id.
- Every blocked row has a reason that names the missing fixture or safety constraint.
- No row is marked "works" from source reading alone.
- `GET` rows with 401/403/422 are retained as tested negative evidence; an auth/entitlement response is not a server failure.

## Residual gap statement

The audit does **not** claim all 636 operations were exercised end-to-end. It claims every operation is dispositioned, and the 58 untested operations are blocked for a named, reproducible external-provider or payment-safety reason. The #2359 follow-up closed the former 275 path-parameter and 101 safe-mutation rows with the reusable fixture factory and local test sweep in `fixture-coverage-2359.md`; the remaining gaps are provider consent/mailbox/external fetches, live payment state, and missing LLM credentials.
