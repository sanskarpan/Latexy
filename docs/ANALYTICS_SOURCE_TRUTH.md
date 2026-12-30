# Analytics source-truth definitions

Status: authoritative for the admin Analytics/Revenue dashboards (2026-12).
Related trackers: #2301–#2306. Implementation: `backend/app/services/analytics_definitions.py`.

Every admin KPI must use these definitions. When two dashboards disagree, this
page and the shared helper module win.

## Payments

| Concept | Definition |
| --- | --- |
| Settled payment | `payments.status IN ('paid', 'captured', 'succeeded', 'partially_refunded')` |
| Gross revenue | Sum of `payments.amount` for settled payments **plus** `refunded` payments (the refund is subtracted separately, so gross and net stay auditable) |
| Failed/declined/cancelled/pending payment | Never revenue, never a paid conversion |
| Paid conversion | A distinct user with at least one settled payment in the selected period. A subscription status alone is not money. |
| Comped subscription | A subscription in an active state whose owner has no settled payment. Counted and labelled separately; excluded from paid conversions and MRR. |

## Refunds

**Policy: refund date.** A refund is attributed to `payment_refunds.created_at`
(the UTC timestamp of the refund event), never to the original payment date.
This is applied in:

- `analytics_service.get_system_analytics` / `get_admin_timeseries`
- `admin_daily_metrics_service` (rollup and base-table fallback)
- `admin_revenue_service` (Revenue tab and plan mix)

Only `payment_refunds.status = 'succeeded'` reduces net revenue. Failed or
pending refund attempts remain visible in the ledger but never move revenue.
A refund that arrives in a later period therefore reduces that later period in
all three surfaces.

## Chargebacks and disputes

**Policy: Revenue aggregate, latest event per provider resource.** A dispute is
a `billing_webhook_events.event_type` containing `dispute` or `chargeback`.
Events are grouped by `event_resource_id`; the latest status wins, so a
`dispute.opened` followed by `dispute.lost` deducts the linked payment once.
The disputed amount is the linked local `payments.amount` (nothing is deducted
when the payment cannot be matched). Test-mode providers, identifiers and
plans are ignored.

`admin_revenue_service.chargeback_totals` is the shared aggregate. It is
applied in:

- `analytics_service.get_system_analytics` (`chargebacks_inr`,
  `chargebacks_count`, net `total_revenue_inr`)
- `analytics_service.get_admin_timeseries` (`chargebacks_inr` per day)
- `admin_daily_metrics_service.daily_series` and `daily_metrics_report`
  (overlaid on both rollup and base-table sources)
- `admin_revenue_service.revenue_analytics` (`net_revenue_after_chargebacks_minor`)

The Analytics Revenue KPI therefore deducts the same chargeback aggregate as
the Revenue tab; for the same live ledger rows it equals
`net_revenue_after_chargebacks_minor`, while still exposing refunds and
chargebacks separately for audit.

## Subscriptions and MRR

| State | MRR | Reporting |
| --- | --- | --- |
| `active`, `cancel_scheduled` with an open current period and a settled payment | Included (annual ÷ 12, weekly × 52/12, lifetime excluded) | Active subscriptions |
| Same state but no settled payment | Excluded | `comped` classification |
| `past_due`, `on_hold`, `paused` | Excluded | Risk / dunning counts |
| `trialing` | Excluded | Trial count |
| `cancelled`, `expired`, `failed`, `refunded` | Excluded | Churn / terminal classification |

`/admin/subscriptions/analytics` derives active subscriptions, plan mix and MRR
from the current `subscriptions` + `payments` state. Movement and churn remain
history-derived; when the ledger has no rows the payload labels
`history_available=false` instead of reporting a live subscription set as zero.
Migration `0112_analytics_cohort` backfills one `backfill` history snapshot for
subscriptions that predate the ledger.

## Trial conversion

**Definition: converted trials ÷ eligible trials**, both over the same period.

- Eligible trials: `device_trials.created_at` inside the window (internal
  accounts excluded by default).
- Converted trials: an eligible trial whose consent-gated
  `trial_attributions.paid_at` is set. The attribution link is only persisted
  when a settled payment exists, so a comped subscription cannot create a paid
  conversion.
- The numerator is a subset of the denominator, so the rate cannot exceed 100%.
- The previous "new users ÷ trials" ratio is retained as
  `new_users_per_trial_device`, never under a paid/trial-conversion label.

## Internal/test cohort

`users.is_test_account` is the authoritative flag; first-party events carry
`usage_analytics.is_test_event`. Migration 0112 backfills the synthetic domains
used by the audit (`audit+*`, `@example.test`, `@example.invalid`,
`@latexy.test`, `@test.latexy.xyz`); ordinary `@example.com` fixtures are not
reclassified.

All admin KPI payloads exclude the cohort by default and return:

```json
"cohort": {
  "include_test_accounts": false,
  "excluded_test_accounts": 17,
  "filter": "internal/test accounts excluded (users.is_test_account = false)"
}
```

The Analytics tab has an **Include test/internal accounts** toggle
(`include_internal=true` on the API). The daily rollup is computed for the live
cohort only; requesting the internal cohort recomputes from base tables and
labels `source="base_tables"`.

The same toggle and predicate cover the growth tab's activation, retention,
feature depth, dimension-filtered series, AI usage and AI cost endpoints. The
signup funnel uses the identical account predicate, so activation and
signup-conversion denominators cannot disagree.

The peripheral dashboard drill-downs use the same predicate and expose the same
`include_internal` toggle and `cohort` block: referral analytics, coupon and
student performance, career adoption, ATS score distribution, credential mix,
feature adoption, editor modes, integrations, document complexity,
PDF accessibility/tagging status, optimization acceptance, team seats, traffic sources, privacy breakdowns,
onboarding, dunning recovery, path analysis and share/portfolio performance.
Event-scoped surfaces also
filter `usage_analytics.is_test_event`; owner-scoped surfaces exclude
`users.is_test_account`; no response shape loses its existing fields. CSV/PDF
exports accept
`include_internal` on both the signed-request body and the stream query; the
billing and user-cohort reports default to the live cohort, and every export
records `include_test_accounts` plus `excluded_test_accounts` in its metadata.
The operator audit report is intentionally not cohort-filtered because it
contains admin actions, not user KPIs.

## PDF accessibility and tagging status (#2149)

**Source and retention.** `GET /admin/analytics/pdf-accessibility` reads only
completed `compilations` rows and the bounded
`compilations.pdf_accessibility` JSONB column written at compile finalization
(migration `0115_pdf_accessibility_status`). Accessibility status is durable
with the compilation row and does **not** expire with the 40-day
`job_finalizations.result_payload`. Rows created before the migration stay
`NULL` and are counted as `missing_reports` with `tagged=unknown` /
`pdfua_status=unavailable`; they are never silently dropped by an inner join.
The admin API caps queries at 366 days (`days <= 366` and date-range checks).

**Definitions.** `tagged=yes` only when the latest parsed PDF catalog (resolved
through pdfminer in an isolated bounded child process, including xref/object
streams and incremental updates, with a hard deadline and resource limits)
declares `/MarkInfo /Marked true`; `no` when the catalog parsed
without tagging markers; `unknown` when the catalog could not be parsed or the
report is missing. `structure_tree` is `present` when the catalog declares
`/StructTreeRoot` that resolves to a dictionary, `missing` on a parsed catalog
without it, and `unknown` otherwise (including dangling indirect pointers).
`pdfua_status` is `pass`/`fail` only when a persisted veraPDF
result was recorded; everything else is `not_validated` or `unavailable` and
is never a pass. `/Lang` is normalized to a BCP 47 primary language plus an
optional allowlisted region; scripts/variants/extensions/private-use subtags
and non-standard raw tags are never returned raw and are folded into the
`other` language bucket. Failure codes are allowlisted; compiler identity is
the persisted compiler, log/probe/known-profile version and engine
fingerprint (null when honestly unavailable). Production veraPDF installation
is optional but required for `pass`/`fail` evidence; see the
[PDF accessibility/veraPDF runbook](operations/pdf-accessibility-verapdf.md).

**Suppression.** Every template, plan and template+plan group requires at
least 5 compilations. The filtered selection is suppressed when it has fewer
than 5 compilations, and complementary suppression hides all metrics whenever
**any** template, plan or group bucket is hidden so totals minus visible rows
cannot isolate a suppressed cohort. Language and compiler-identity buckets
under 5 compilations are folded into an explicit `other` bucket with a clear
label. Whenever suppression applies, reconciliation numeric counts
(`rows_scanned`, `joined_finalizations`, `missing_reports`,
`invalid_reports`, `missing_or_invalid_reports`, `invalid_records`) are
`null` while booleans (`rows_truncated`, `hidden_by_suppression`) remain
visible. Missing reports and invalid reports are counted separately.

## Direct compiles

`POST /compile` charges quota and now writes exactly one `compilations` row
(unique `job_id`) plus one `compile` usage event. Failed compiles are persisted
with `status='failed'` and the quota is refunded. The asynchronous job path
keeps the same terminal row identity; a retried terminal callback is idempotent
on `compile:<job_id>:<status>`.
