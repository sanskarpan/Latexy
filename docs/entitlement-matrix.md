# Entitlement matrix and effective-plan resolver

**Source of truth:** [`backend/app/core/plan_capability_matrix.json`](../backend/app/core/plan_capability_matrix.json)
**Seeder:** `backend/alembic/versions/0110_entitlement_matrix.py`
**Resolver:** `EntitlementService.resolve_effective_plan_state()` in
`backend/app/services/entitlement_service.py`

The JSON document is a **lower bound**. A database `plan_features` cell may
narrow a plan further (for example during an incident), but a missing/stale cell
or an accidental `enabled=true` may not widen a plan beyond the reviewed
baseline. An audited per-user `entitlement_overrides` grant is the only way to
grant one account beyond the baseline.

## Capability baseline

| Capability group | Free / anonymous | Basic | Pro / Student | BYOK | Team |
|---|---|---|---|---|---|
| Core editor, compilation, collaboration, integrations, developer API | yes | yes | yes | yes | yes |
| Personal analytics (`analytics`, `h06`, `h07`) | no | yes | yes | yes | yes |
| Deep AI ATS (`ats_deep`, `d20`, `d21`) | yes (metered trial) | yes | yes | yes | yes |
| BYOK key management (`byok`, `d25`) | no | no | no | yes | no |
| Team workspaces (`team_workspaces`, `f08`–`f11`) | no | no | no | no | yes |
| Team seats | 1 | 1 | 1 | 1 | 5 |

The concrete SKUs inherit their family: `basic_annual` → Basic,
`pro_annual` / `student` / `weekly` / `lifetime` → Pro, `byok_annual` → BYOK.
Anonymous callers resolve to Free.

`historyRetention` is also enforced: Free retains no optimization/checkpoint
history, Basic 30 days, Pro/BYOK/Team 365 days. Read endpoints filter by the
effective plan's cutoff and a daily cleanup task deletes expired rows.

## Effective plan states

`resolve_effective_plan_state()` is the single authority used by capability
gates, quota meters, queue priority, `/subscription/current`, and pricing copy:

| Stored / provider state | Effective plan | Display |
|---|---|---|
| Active paid subscription | stored SKU | `active` |
| `trialing` with `trial_ends_at` in the future | trial SKU | `trialing`, “Trial ends on …” |
| `trialing` with no future end | Free | `trialing`, conversion prompt |
| `past_due` / `cancel_scheduled` inside the paid term | stored SKU (grace) | `past_due` / `cancel_scheduled` |
| `past_due` / `cancel_scheduled` after the paid term | Free | dunning prompt |
| `cancelled`, `expired`, `refunded`, `paused`, `on_hold`, `failed` | Free | dunning prompt when a paid SKU was stored |
| Team member without an active paid owner seat | Free | `team_seat_inactive` |
| Lookup failure | Free (fails closed) | availability warning |

Trial fields live on `users`: `trial_started_at`, `trial_ends_at`,
`trial_plan`, `trial_converted_at`. `trial_used` remains the eligibility latch.

## Kill-switch semantics

The admin API uses **`disabled: true` = killed**. The database retains the
historical `feature_flags.enabled` column, but it is inverted exactly once at the
service boundary. `/admin/entitlements` returns `global_disabled` (true means
killed) and the plan matrix projected through the baseline. An operator must
send `expected_disabled` to detect a stale read; a mismatch returns 409. The
legacy `/admin/feature-flags` surface is restricted to the six operational flags
and rejects product capability keys so the enabled/killed polarity cannot leak
back in through that route.

## Export / restore

`GET /admin/entitlements/export` returns a complete snapshot with a canonical
SHA-256. `POST /admin/entitlements/restore` requires every gateable key and
rejects partial, widening, or hash-mismatched snapshots. The same functions are
available as `EntitlementService.export_snapshot()` /
`restore_snapshot()` for tests and scripts.

## Client-only controls

Thirteen product controls are local browser behavior rather than server
admissions (`a06`, `c02`, `c03`, `c04`, `c06`, `c10`, `c11`, `c15`, `c17`,
`c18`, `c19`, `c24`, `e13`). They are marked **always on** in
`capability_catalog.json` with a documented reason. Their server side-effects
still require the ordinary gated capabilities (for example, automatic
compilation still requires `c05`; extension capture still requires `e05`/`e12`).
