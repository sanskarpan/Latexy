# Email delivery, bounce, and complaint monitoring (F7 / #2117)

Latexy sends transactional and compiled-document email through Resend or SMTP.
Resend delivery evidence is ingested through a signed webhook and summarized in
the admin-only **Email health** tab. The implementation is intentionally
flag-driven: nothing is sent by the monitoring path.

## Endpoint and signature verification

- `POST /webhooks/resend` (also `POST /email/webhooks/resend`)
- Configure `RESEND_WEBHOOK_SECRET` from the Resend webhook detail page. In
  production it is provisioned as the dedicated Modal secret
  `latexy-resend-webhook`, which `modal_app.py` attaches to the backend.
- Resend uses the Svix signature scheme. The endpoint verifies the raw request
  body against `svix-id`, `svix-timestamp`, and `svix-signature` before parsing
  JSON. Standard-webhook `webhook-*` header aliases are accepted for compatible
  relays.
- Signatures older than five minutes are rejected. A missing secret fails
  closed with `503`; invalid or malformed requests get `400`.
- The raw payload is never logged or persisted.

## Outbound ledger and reconciliation

`email_outbound_messages` is the operator-facing outbound ledger. A row is
created when the backend submits a message and receives a durable provider id
(`source = local`), or when the first signed provider event arrives for a
message submitted elsewhere, such as Better Auth verification/reset mail sent
by the frontend (`source = provider`).

- `provider_message_id` and `idempotency_key` each have a unique
  `(provider, …)` constraint, so replayed webhooks and retried submissions
  update one row.
- `status` follows `queued → accepted → delayed → delivered`, with
  `bounced`, `complained`, `failed`, `rejected` and `suppressed` as terminal
  provider outcomes. A late delayed notice cannot downgrade a delivered row.
- `stream` is `transactional` or `marketing`; `category` is a bounded label
  such as `auth_verification`, `auth_password_reset`, `document_delivery` or
  `weekly_digest`. Resend `tags` carry the same labels so provider-only
  messages are classified when imported.
- `attempts`, `provider_status_code` and `failure_code` expose repeated
  submissions and permanent rejections without storing recipient data.
- `recipient_hash` is a one-way SHA-256 digest; no address, subject, body,
  header or provider payload is stored.

Migration `0111_email_outbound_ledger` backfills the ledger from the existing
`email_delivery_events` inbox and `document_email_deliveries` state machine, so
a deployment does not keep showing zero for events that were already ingested.

The admin health response exposes `ledger.match_rate_pct`,
`ledger.unmatched_provider_messages`, `ledger.local_coverage_pct` and
`ledger.parity_ok`. `parity_ok` is true only when every provider message id in
the window maps to either a local ledger row or the document-delivery state
machine. `local_coverage_pct` shows how much of the traffic was recorded by
the backend itself; provider-only rows explain a lower value.

## Event ingestion and idempotency

Events are stored in `email_delivery_events`:

| Field | Purpose |
| --- | --- |
| `provider_event_id` | Signed webhook id; unique per provider, so retries are idempotent. |
| `provider_message_id` | Resend email id (`email_id` / suppression `source_id`). |
| `delivery_id` | Maps to `document_email_deliveries.provider_message_id` when known. |
| `event_type` | Normalized `email.*` / `suppression.*` type, or `unknown`. |
| `bounce_type`, `bounce_subtype` | Bounded operational labels only. |
| `retryable` | True only for a delivery delay or temporary bounce. |
| `recipient_hash` | SHA-256 of the normalized mailbox; never the address. |

Unknown event types are acknowledged and recorded as `unknown` so Resend does
not retry them forever. Duplicate webhook ids return `duplicate` without
creating a second row or repeating suppression/delivery side effects. Genuine
storage outages return `503`, which lets Resend retry the same signed event.
Delivery mapping captures the provider email id returned by Resend when a
compiled document is accepted.

## Retry policy

Only transient failures are retryable:

- Resend `429`, `5xx`, timeouts, and network errors are retryable.
- Validation errors, invalid recipients, authentication/configuration errors,
  and other `4xx` responses are permanent and exhaust the delivery attempt.
- `email.delivery_delayed` and temporary bounces are labelled retryable.
- Hard bounces, complaints, `email.failed`, and suppressions are never retried.

The existing bounded document-delivery backoff remains the only automatic
retry path.

## Suppression and reputation handling

- Resend automatically suppresses addresses after a hard bounce or spam
  complaint. That provider-side suppression remains authoritative.
- Latexy mirrors suppression locally in `email_recipient_suppressions`, keyed by
  a one-way recipient digest. `suppression.added` / `suppression.removed`,
  hard bounces, complaints, and explicit provider suppressions update this state.
- Before a compiled-document email is submitted, the document delivery route
  and recovery worker check local suppression and refuse to send to a suppressed
  mailbox. The admin support verification/reset paths apply the same check and
  return an honest "suppressed" result instead of claiming the mail was sent.
- Transient bounces do **not** suppress an address.
- Review thresholds surfaced by the admin view: complaint rate at or above
  `0.1%`, bounce rate at or above `2%`, or delayed messages at or above `1%`
  of attempted outcomes puts health in `review`. Any bounce/complaint/delay/
  failed event below that shows `watch`.
- Durable admin alerts open on the same thresholds over a rolling seven-day
  window: `email.bounce_rate` (high), `email.complaint_rate` (critical) and
  `email.delay_rate` (high). Alerts are aggregate-only and auto-resolve when
  the condition clears.
- Alerts are scoped to the **transactional** stream: messages whose ledger row
  is tagged `stream=marketing` are excluded from the bounce/complaint/delay
  numerators and denominators. Messages with no known stream stay in the
  transactional bucket (counting an unknown message is safer than hiding it).
  The admin health response exposes per-stream ledger counts under `streams`
  (`transactional`, `marketing`, `unknown`) so the two streams can be reviewed
  separately without mixing reputation decisions.
- A suppression row linked to a document delivery is deleted with that
  delivery through the existing foreign-key cascade. Resend's own suppression
  list remains authoritative for addresses used outside document delivery and
  must be managed in Resend.

Operational response:

1. Check **Admin → Email health** for the window's rates, recent failures and
   suppression status.
2. Confirm the cause in Resend (hard bounce, complaint, domain reputation or
   suppression) without copying recipient data into tickets.
3. Do not remove provider suppression for a hard bounce or complaint unless the
   mailbox owner explicitly requests it and the address has been re-verified.
4. If complaints exceed `0.1%`, pause non-essential email, review list quality
   and sending volume, then re-check the trend before resuming.

## Admin view and privacy

`GET /admin/email/health?days=30` requires an admin actor. It returns:

- aggregate outbound acceptance counts and event counts;
- per-stream ledger counts (`streams.transactional`, `.marketing`, `.unknown`)
  including delivered/bounced/complained/delayed/failed/pending;
- delivery, bounce and complaint rates with a five-outcome minimum sample
  (rates are `null` and `rates_withheld=true` below five);
- recent failure metadata (event type, bounce labels, retryable flag, whether a
  delivery was mapped, delivery status and time);
- active suppression count, additions/removals in the period, review thresholds
  and the local/provider policy.

The response and UI never include recipient addresses, subjects, message
bodies, provider payloads, raw webhook ids, document content, or secrets.

## Live verification

Verified on production `8cd47ffa` on 2026-12-04:

- The production key is send-capable. Live messages from
  `Latexy <support@latexy.xyz>` to `delivered@resend.dev`,
  `bounced@resend.dev` and `complained@resend.dev` all returned HTTP 200.
- The production webhook at `POST /webhooks/resend` received and verified
  `email.sent`, `email.delivered`, `email.bounced` (permanent) and
  `email.complained` for those messages. The outbound ledger reconciled to
  `delivered`, `bounced` and `complained`, and the hard bounce/complaint
  created a local suppression.
- A signed synthetic `email.delivery_delayed` event was accepted and mapped.
- All test events, ledger rows and suppressions were deleted afterwards.

Still required before closing the issue's live criteria:

1. Confirm the `latexy.xyz` domain and DKIM/SPF/DMARC state in the Resend
   dashboard. The production key is restricted to sending, so `GET /domains`
   and `GET /emails` return `401 restricted_api_key`; live sends prove sending
   but not the dashboard's reported domain status. The code defaults are
   `noreply@latexy.xyz`; the production backend env currently overrides the
   sender to `support@latexy.xyz`, so align the frontend env to the same
   address if it is not already set.
2. Exclude owner/test traffic and re-check the seven-day delivered rate
   (`>98%`), bounce rate (`<2%`), complaint rate (`<0.1%`) and delayed rate
   (`<1%`).
3. Confirm a real verification email and password reset arrive end-to-end,
   and that the ledger's `local_coverage_pct` reflects the frontend and backend
   senders.
4. Keep marketing/lifecycle mail on `EMAIL_MARKETING_FROM` /
   `RESEND_MARKETING_API_KEY` once a separate verified subdomain or key exists.
