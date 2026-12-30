# API surface, hidden operations and aliases

Generated from the runtime FastAPI route table by
`backend/scripts/generate_api_surface.py`. Do not edit by hand.

Interactive `/docs`, `/redoc` and `/openapi.json` are intentionally
disabled in production-like environments. This document is the canonical
inventory for operations excluded from the OpenAPI schema; use the
source-generated schema in non-production (`ENVIRONMENT=development`) or
`app.openapi()` for the public contract.

## Counts

- Registered operations (including hidden): **739**
- Operations excluded from OpenAPI: **40**
- Schema-visible operations: **699**
- Handlers registered at more than one path: **36**
- Operations contributed by alias groups: **86**
- Duplicate schema-visible operationIds: **0**

Hidden operations are either admin-only exports/maintenance actions or
infrastructure probes. They remain reachable and authenticated even
though they are omitted from the public client schema.

## Operations excluded from OpenAPI

| Method | Path | Handler |
|---|---|---|
| `GET` | `/admin/access-review/export.csv` | `export_admin_access_review_csv` |
| `GET` | `/admin/analytics/ats-scores` | `get_admin_ats_scores_alias` |
| `GET` | `/admin/analytics/career-feature-adoption` | `get_admin_career_feature_adoption` |
| `GET` | `/admin/analytics/dunning-recovery` | `get_admin_dunning_recovery` |
| `GET` | `/admin/analytics/optimization-acceptance/export.csv` | `export_admin_optimization_acceptance_csv` |
| `GET` | `/admin/analytics/paths/export.csv` | `export_admin_path_analysis_csv` |
| `GET` | `/admin/analytics/prompt-versions/export.csv` | `export_admin_ai_prompt_versions_csv` |
| `GET` | `/admin/billing/coupon-student-performance` | `get_coupon_student_performance` |
| `GET` | `/admin/billing/dunning` | `get_admin_dunning_recovery` |
| `GET` | `/admin/billing/dunning/recovery` | `get_admin_dunning_recovery` |
| `GET` | `/admin/billing/revenue-breakdown/export.csv` | `export_admin_billing_revenue_breakdown_csv` |
| `GET` | `/admin/content-library/adoption/export.csv` | `export_admin_content_library_adoption_csv` |
| `GET` | `/admin/dunning` | `get_admin_dunning_recovery` |
| `GET` | `/admin/dunning/recovery` | `get_admin_dunning_recovery` |
| `GET` | `/admin/incidents` | `list_admin_incidents` |
| `POST` | `/admin/incidents` | `create_admin_incident` |
| `GET` | `/admin/incidents/timeline` | `get_admin_incident_timeline` |
| `DELETE` | `/admin/incidents/{incident_id}` | `delete_admin_incident` |
| `GET` | `/admin/incidents/{incident_id}` | `get_admin_incident` |
| `PATCH` | `/admin/incidents/{incident_id}` | `update_admin_incident` |
| `PUT` | `/admin/incidents/{incident_id}` | `update_admin_incident` |
| `POST` | `/admin/incidents/{incident_id}/open` | `reopen_admin_incident` |
| `POST` | `/admin/incidents/{incident_id}/reopen` | `reopen_admin_incident` |
| `POST` | `/admin/incidents/{incident_id}/resolve` | `resolve_admin_incident` |
| `PUT` | `/admin/operations/incidents/{incident_id}` | `update_admin_incident` |
| `POST` | `/admin/operations/incidents/{incident_id}/open` | `reopen_admin_incident` |
| `GET` | `/admin/referrals/summary/export.csv` | `export_admin_referral_summary_csv` |
| `GET` | `/admin/saved-segments` | `list_segments` |
| `POST` | `/admin/saved-segments` | `create_segment` |
| `GET` | `/admin/saved-segments/fields` | `get_segment_fields` |
| `POST` | `/admin/saved-segments/preview` | `preview_segment_definition` |
| `DELETE` | `/admin/saved-segments/{segment_id}` | `delete_segment` |
| `GET` | `/admin/saved-segments/{segment_id}` | `get_segment` |
| `PATCH` | `/admin/saved-segments/{segment_id}` | `update_segment` |
| `GET` | `/admin/saved-segments/{segment_id}/preview` | `preview_saved_segment` |
| `GET` | `/admin/subscriptions/dunning` | `get_admin_dunning_recovery` |
| `GET` | `/admin/templates/performance/export.csv` | `export_admin_template_performance_csv` |
| `GET` | `/livez` | `livez` |
| `GET` | `/metrics` | `metrics` |
| `GET` | `/readyz` | `readyz` |

## Aliased handlers

Alias groups are deliberate migration compatibility (for example
`/subscription/*` to `/billing/dodo/subscription/*` and legacy
`/admin/incidents/*` to `/admin/operations/incidents/*`). Hidden aliases
share the handler and operation semantics; they are listed here so a
client generator is not surprised by the additional paths.

| Handler | Visible path | Aliases |
|---|---|---|
| `admin_dunning_routes.get_admin_dunning_recovery` | `GET /admin/billing/dunning-recovery` | `GET /admin/analytics/dunning-recovery` *(hidden)*<br>`GET /admin/billing/dunning` *(hidden)*<br>`GET /admin/billing/dunning/recovery` *(hidden)*<br>`GET /admin/dunning` *(hidden)*<br>`GET /admin/dunning/recovery` *(hidden)*<br>`GET /admin/subscriptions/dunning` *(hidden)* |
| `admin_incident_routes.create_admin_incident` | `POST /admin/operations/incidents` | `POST /admin/incidents` *(hidden)* |
| `admin_incident_routes.delete_admin_incident` | `DELETE /admin/operations/incidents/{incident_id}` | `DELETE /admin/incidents/{incident_id}` *(hidden)* |
| `admin_incident_routes.get_admin_incident` | `GET /admin/operations/incidents/{incident_id}` | `GET /admin/incidents/{incident_id}` *(hidden)* |
| `admin_incident_routes.get_admin_incident_timeline` | `GET /admin/operations/incidents/timeline` | `GET /admin/incidents/timeline` *(hidden)* |
| `admin_incident_routes.list_admin_incidents` | `GET /admin/operations/incidents` | `GET /admin/incidents` *(hidden)* |
| `admin_incident_routes.reopen_admin_incident` | `POST /admin/operations/incidents/{incident_id}/reopen` | `POST /admin/incidents/{incident_id}/open` *(hidden)*<br>`POST /admin/incidents/{incident_id}/reopen` *(hidden)*<br>`POST /admin/operations/incidents/{incident_id}/open` *(hidden)* |
| `admin_incident_routes.resolve_admin_incident` | `POST /admin/operations/incidents/{incident_id}/resolve` | `POST /admin/incidents/{incident_id}/resolve` *(hidden)* |
| `admin_incident_routes.update_admin_incident` | `PATCH /admin/operations/incidents/{incident_id}` | `PATCH /admin/incidents/{incident_id}` *(hidden)*<br>`PUT /admin/incidents/{incident_id}` *(hidden)*<br>`PUT /admin/operations/incidents/{incident_id}` *(hidden)* |
| `admin_revenue_lifecycle_routes.get_coupon_student_performance` | `GET /admin/revenue/coupon-student-performance` | `GET /admin/billing/coupon-student-performance` *(hidden)* |
| `admin_routes.update_kill_switch` | `PATCH /admin/entitlements/global/{key}` | *(none)* |
| `admin_saved_views_routes.create_segment` | `POST /admin/segments` | `POST /admin/saved-segments` *(hidden)* |
| `admin_saved_views_routes.delete_segment` | `DELETE /admin/segments/{segment_id}` | `DELETE /admin/saved-segments/{segment_id}` *(hidden)* |
| `admin_saved_views_routes.get_segment` | `GET /admin/segments/{segment_id}` | `GET /admin/saved-segments/{segment_id}` *(hidden)* |
| `admin_saved_views_routes.get_segment_fields` | `GET /admin/segments/fields` | `GET /admin/saved-segments/fields` *(hidden)* |
| `admin_saved_views_routes.list_segments` | `GET /admin/segments` | `GET /admin/saved-segments` *(hidden)* |
| `admin_saved_views_routes.preview_saved_segment` | `GET /admin/segments/{segment_id}/preview` | `GET /admin/saved-segments/{segment_id}/preview` *(hidden)* |
| `admin_saved_views_routes.preview_segment_definition` | `POST /admin/segments/preview` | `POST /admin/saved-segments/preview` *(hidden)* |
| `admin_saved_views_routes.update_segment` | `PATCH /admin/segments/{segment_id}` | `PATCH /admin/saved-segments/{segment_id}` *(hidden)* |
| `admin_stuck_job_routes.cancel_admin_stuck_job` | `POST /admin/jobs/{job_id}/cancel` | *(none)* |
| `admin_stuck_job_routes.fence_admin_stuck_job` | `POST /admin/jobs/{job_id}/fence` | *(none)* |
| `admin_stuck_job_routes.list_admin_stuck_jobs` | `GET /admin/jobs/stuck` | *(none)* |
| `admin_stuck_job_routes.requeue_admin_stuck_job` | `POST /admin/jobs/{job_id}/requeue` | *(none)* |
| `admin_stuck_job_routes.retry_admin_stuck_job` | `POST /admin/jobs/{job_id}/retry` | *(none)* |
| `email_webhook_routes.resend_email_webhook` | `POST /email/webhooks/resend` | *(none)* |
| `export_routes.export_canva` | `GET /export/builder/v1/{resume_id}/canva` | *(none)* |
| `export_routes.export_figma` | `GET /export/builder/v1/{resume_id}/figma` | *(none)* |
| `export_routes.export_resume` | `GET /export/builder/v1/{resume_id}/{fmt}` | *(none)* |
| `resume_routes.create_builder_resume` | `POST /resumes/builder` | *(none)* |
| `resume_routes.get_builder_resume` | `GET /resumes/{resume_id}/builder` | *(none)* |
| `resume_routes.seed_builder_from_upload` | `POST /resumes/builder/seed-upload` | *(none)* |
| `routes.cancel_subscription` | `POST /billing/dodo/subscription/cancel` | *(none)* |
| `routes.create_subscription` | `POST /billing/dodo/subscription/create` | *(none)* |
| `routes.dodo_webhook` | `POST /billing/dodo/webhook` | *(none)* |
| `routes.reconcile_subscription` | `POST /billing/dodo/subscription/reconcile` | *(none)* |
| `routes.verify_student_subscription` | `GET /billing/dodo/subscription/student/verify/{token}` | *(none)* |
