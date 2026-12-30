# Power vs churned cohorts (`power_churn_v1`)

This document defines the versioned observational cohort comparison returned by
`GET /admin/analytics/power-churn` and rendered on the admin Product tab. The
report is aggregate-only and correlational; it is not a causal model.

## Versioned definitions (`power_churn_v1`)

- **Audience:** authenticated accounts (`users`). Anonymous rows are always
  excluded. Internal/test accounts (`users.is_test_account = true`) and
  internal/test event rows (`usage_analytics.is_test_event = true`) are
  excluded unless `include_internal=true`.
- **Qualifying activity:** `usage_analytics` rows, completed compilations
  (`compilations.status = 'completed'`), optimizations, and
  `resumes.updated_at`.
- **Power cohort:** a non-churned account with **at least 5 distinct UTC ISO
  weeks** containing qualifying activity **and at least 3 distinct allowlisted
  canonical features** in the **fixed trailing 84-day qualification lookback**.
  Canonical features are taken from the shared feature adoption taxonomy
  (`admin_feature_adoption_service`), not arbitrary event metadata values.
- **Churned cohort:** an account with a **paid cancellation** in
  `subscription_history` within the trailing 90 days **OR** **30-day
  inactivity** from the latest qualifying activity (`users.created_at` fallback
  when no qualifying activity exists). Accounts younger than 30 days are not
  inactive-churned.
  - Paid cancellation requires a cancellation transition (`event_type =
    'cancelled'`, `status = 'cancelled'`) from a paid state/non-free plan.
  - `expired`, `refunded` and `cancel_scheduled` are **not** counted as paid
    cancellations.
  - Churn takes precedence over power classification: a churned account is
    never emitted as power.
- **Metric window:** `days=7`, `30` or `90` (the route also accepts bounded
  admin ranges `1..365`) controls **only** the metric observation window.
  Cohort denominators and the fixed classification lookbacks (84-day
  qualification, 90-day paid cancellation, 30-day inactivity) do not change
  with `days`.

## Metrics

For each visible cohort, over the selected metric window unless noted:

- **Feature breadth:** mean and median distinct allowlisted canonical features
  per cohort account (zero when the account has no canonical feature event in
  the window).
- **Feature depth:** mean and median canonical feature events per cohort
  account (zero when none in the window).
- **Activation speed:** median days from `users.created_at` to the first
  core-value event (earliest completed compilation, optimization, or core
  feature/export event such as `compile`, `llm_optimize` or `exports`) across
  all available history, plus the percentage of the cohort whose first
  core-value event occurred within 7 days (and the same percentage among
  activated accounts).
- **Plan mix:** current subscription-derived plan buckets. Plan cells below 5
  accounts have their counts and shares suppressed.
- **AI usage:** accounts with at least one optimization or canonical AI feature
  event in the metric window, with optimization and feature-event counts.
- **Exports:** accounts with an export usage event (`action` matching export)
  or canonical `exports` feature event in the metric window.
- **First-party support signals:** active admin notes, active admin tags,
  refund/goodwill requests linked to the account's payments, and allowlisted
  support audit actions in the metric window. Only aggregate counts are
  returned; note bodies, reasons, email addresses and email content are never
  selected or exposed.

## Statistics, suppression and caveats

- **Suppression:** cohorts with fewer than 5 accounts are suppressed entirely
  (counts, rates, plan mix and differences are withheld). Plan cells with
  fewer than 5 accounts have suppressed counts and shares.
- **Proportion intervals:** Wilson 95% score intervals are reported for cohort
  proportions. Difference intervals (Newcombe hybrid-score 95%) compare power
  minus churned and are emitted only when both cohorts are visible
  (`n >= 5` each). Values and differences are in percentage points.
- **Continuous metrics:** means, medians and differences are descriptive only
  and carry no confidence interval or hypothesis test.
- **Privacy:** no per-user ids, emails, labels, note/email content or raw event
  metadata are returned.
- **Caveat:** this is an observational comparison of existing first-party data.
  It can identify leading indicators worth testing, but it does not establish
  causation.
