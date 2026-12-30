# DigiLocker India identity verification pilot (#1343)

Latexy includes a **disabled-by-default, privacy-preserving** DigiLocker India
identity verification pilot. It is private to Settings (no public portfolio or
share-page badge), gated by server configuration, and never fakes a verified
state: a verification row exists only after a real DigiLocker RS256 ID token
passes verification against the pinned official discovery/JWKS endpoints.

## Status and scope

- **Default:** disabled (`DIGILOCKER_ENABLED=false`). All authenticated
  endpoints fail closed with `503` and the public callback redirects with
  `error=unavailable` without contacting Redis or DigiLocker.
- **Scope of the pilot:** one private verification record per Latexy user,
  visible only in Settings, with a one-click idempotent unlink. There is no
  public badge, entitlement/plan feature gate, document download, or identity
  data beyond the HMAC subject digest and timestamps below.
- **Operator-only onboarding:** live credentials and DigiLocker client
  registration are handled out of band by the service operator. No live
  credentials exist in the repository, tests never make live calls, and fake
  provider transports are rejected in production-like environments.

## Configuration (server-only)

Add these values to the backend environment (see `.env.production.example`).
Never expose them as `NEXT_PUBLIC_*` or log them.

| Variable | Required when enabled | Notes |
|---|---|---|
| `DIGILOCKER_ENABLED` | yes (`true`) | Default `false`. Kill switch. |
| `DIGILOCKER_CLIENT_ID` | yes | DigiLocker OAuth/OIDC client id. |
| `DIGILOCKER_CLIENT_SECRET` | yes | Secret (`repr=False`), non-placeholder. |
| `DIGILOCKER_REDIRECT_URI` | yes | Exact registered callback, e.g. `https://api.latexy.xyz/identity/digilocker/callback`. Must be an absolute `https` non-localhost URL in production-like environments. |
| `DIGILOCKER_ISSUER` | optional | Must be pinned to the official `https://digilocker.meripehchaan.gov.in`. Any other value fails startup. |
| `DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY` | yes | Random server-only HMAC-SHA256 key, at least 32 characters, non-placeholder (`openssl rand -hex 32`). |
| `FRONTEND_URL` | existing | Must be an absolute non-localhost URL when enabled. |

Boot validation (`Settings.model_post_init` via
`validate_digilocker_configuration`) raises when enabled with incomplete or
insecure values. Runtime endpoint checks re-validate configuration and fail
closed.

## Official endpoints and flow

Pinned constants in `backend/app/services/digilocker_service.py`:

- Issuer: `https://digilocker.meripehchaan.gov.in`
- Discovery: `https://digilocker.meripehchaan.gov.in/.well-known/openid-configuration`
- Authorize: `https://digilocker.meripehchaan.gov.in/public/oauth2/1/authorize`
- Token: `https://digilocker.meripehchaan.gov.in/public/oauth2/2/token`
- JWKS: `https://digilocker.meripehchaan.gov.in/public/oauth2/jwks`
- Scope: `openid`
- Extra authorize params: `purpose=verification`, `service_name=Latexy`
- PKCE: `S256`; `state` is random and stored in Redis for 10 minutes
  (`digilocker:oauth:<state>`) with the initiating user and code verifier.

Flow:

1. `POST /identity/digilocker/connect` (auth, integration rate-limit bucket)
   creates state + PKCE verifier and returns the official `authorization_url`.
   The Settings card validates that URL with `safeOAuthAuthorizationUrl`
   (exact host `digilocker.meripehchaan.gov.in`, exact path
   `/public/oauth2/1/authorize`, https, no credentials/port) before navigating.
2. DigiLocker redirects the browser to `GET /identity/digilocker/callback`
   (public provider callback). The server atomically consumes state, creates a
   one-time 5-minute completion ticket in Redis
   (`digilocker:complete:<ticket>`), and redirects to
   `${FRONTEND_URL}/verify-identity?ticket=...`. The authorization code,
   verifier and tokens are never placed in the browser URL. Errors redirect
   with `?error=...` only.
3. `/verify-identity` is authenticated. It validates the session, redeems the
   ticket exactly once via `POST /identity/digilocker/complete`, and shows
   success/expired/error states with a link back to Settings.
4. Completion checks ticket ownership before and after the atomic Redis pop, so
   a cross-user request is rejected (403) without consuming the rightful
   owner's ticket; a replayed or expired ticket is rejected (400).
5. The server exchanges the code at the pinned token endpoint with the stored
   PKCE verifier, validates the discovery document (issuer and endpoints must
   remain official), fetches the official JWKS, and verifies the RS256 ID token
   signature plus `kid`, `iss`, `aud`, `exp`, `iat` and `sub` only. Other claims
   are ignored and never returned, logged or stored.
6. Access/refresh tokens are discarded immediately and revoked best effort when
   the official discovery response advertises a pinned official revocation
   endpoint. Revocation failures never fail verification, and token values are
   never logged.
7. The subject is HMAC-SHA256 hashed with
   `DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY`. The database stores only that digest
   and metadata. A digest already linked to another account returns a generic
   `409` without echoing the subject/hash.
8. `DELETE /identity/digilocker` (auth) idempotently deletes the caller's
   verification record. It remains available even if the pilot is disabled.

## Data map

Database table `identity_verifications` (migration
`0128_identity_verifications`, chained to `0124_campaign_cost_reporting` on
this branch):

| Column | Type | Content |
|---|---|---|
| `user_id` | `uuid` PK, FK `users.id` `ON DELETE CASCADE` | Latexy account id |
| `provider` | `varchar(32)` | `digilocker` |
| `issuer` | `varchar(255)` | Official issuer URL |
| `subject_hash` | `char(64)` | HMAC-SHA256 hex digest of `sub`; unique with provider/issuer |
| `assurance_level` | `varchar(32)` | `digilocker_oidc` |
| `verified_at` | `timestamptz` | Verification time |
| `created_at`, `updated_at` | `timestamptz` | Record timestamps |

Not stored: raw DigiLocker subject, ID token, access/refresh tokens,
authorization code/verifier, name, date of birth, address, document numbers or
documents. Redis holds only short-lived OAuth state (10 min) and completion
ticket (5 min) values. Logs contain at most fixed event labels and exception
class names/status codes — never codes, tokens, subjects, secrets or callback
query strings.

GDPR: `gdpr_service.py` includes `identity_verifications` metadata in data
exports and deletes the row during account erasure (in addition to the FK
cascade).

## User-facing wording

The Settings card and verification page use:

- Label: **“Verified with DigiLocker”**
- Caveat: “This confirms your DigiLocker-issued identity document. It is not a background check and not a government endorsement.”
- Privacy note: verification is private to Settings, not shown on public
  portfolio/share pages, and Latexy stores only a one-way HMAC identifier and
  verification time — never raw DigiLocker ID, documents or tokens.

## Kill switch and operations

- **Disable new verifications:** set `DIGILOCKER_ENABLED=false` (default).
  Connect/complete fail closed with `503`; callbacks redirect with
  `error=unavailable`; the Settings card hides for unverified accounts without
  calling the provider. Existing verified users can still view/unlink their
  record, and `DELETE /identity/digilocker` remains available.
- **Remove all records:** delete rows from `identity_verifications` (or let the
  user unlink). Rolling back migration `0128_identity_verifications` drops the
  table.
- **Key rotation:** rotating `DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY` changes
  future subject hashes; existing rows remain until re-verified or unlinked.
  Re-verification updates the existing user row. Use a unique subject digest
  policy: rotating the key without clearing old rows could permit duplicate
  accounts until old rows are removed.
- **No fake provider in production:** `DigiLockerService(transport=...)` raises
  in production-like environments; no environment variable can inject a fake
  provider. Tests use `httpx.MockTransport` only.

## Endpoints

- `GET /identity/digilocker/status` (auth) → `{enabled, verified, verified_at, assurance_level}`; never config secrets/claims.
- `POST /identity/digilocker/connect` (auth, rate-limited) → `{authorization_url}` or `503`.
- `GET /identity/digilocker/callback` (public provider callback) → `302` to frontend with ticket/error only.
- `POST /identity/digilocker/complete` (auth) → verified metadata or `400`/`403`/`409`/`502`/`503`.
- `DELETE /identity/digilocker` (auth) → `{success, message}`, idempotent.

Handlers are registered in `backend/app/middleware/capability_router.py`
(`PASSTHROUGH_ENDPOINTS`) because all authorization is enforced by the handlers
themselves and the pilot has no plan capability gate.

## Testing

`backend/test/test_digilocker_verification.py` uses fake providers/clocks and
asserts: disabled/no-outbound behavior, exact PKCE/params/state TTL, callback
ticket-only redirect (no code/token in URL), ticket ownership/replay/cross-user
rejection, RS256/JWKS valid + wrong iss/aud/expired/key/malformed cases, token
discard/revocation best effort, DB stores only HMAC metadata, duplicate subject
generic 409, unlink idempotency, outage handling, log/response redaction,
migration shape/chain head and GDPR handling.

`frontend/src/__tests__/identity-verification.test.ts` covers the Settings
card, verify-identity page states/one-shot behavior, safe authorization URL
host/path validation and source contracts. No live DigiLocker calls are made.
