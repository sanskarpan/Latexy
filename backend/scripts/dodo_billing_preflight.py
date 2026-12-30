"""Read-only, redacted Dodo deployment diagnostics; never contacts Dodo.

Run from the backend image: python scripts/dodo_billing_preflight.py
Exit 0: local readiness checks pass. Exit 1: readable deployment blockers.
Exit 2: diagnostics are incomplete. One allowlisted JSON object is always emitted.
The public catalog is local configuration, not a merchant-catalog verification.
"""
from __future__ import annotations

import ast
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Mapping

from dotenv import dotenv_values
from pydantic import NonNegativeInt, TypeAdapter
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND_ROOT = Path(__file__).resolve().parents[1]
EXPECTED_HEAD = "0129_surface_usage_daily"
# Oldest first. Column checks use the current-head snapshot, so a revision that
# predates a later billing-column addition must subtract that addition below.
DODO_MAINLINE_REVISIONS_ORDERED = (
    "0065", "0066", "0067", "0068", "0069_capability_catalog",
    "0070_plan_catalog", "0071_plan_quotas", "0072_capability_roles",
    "0073_d14_subfeatures", "0074_redis_authority_freeze", "0075_durable_quota_ledger",
    "0076_spare_authority_handover", "0077_admin_control_room", "0078_admin_alerts",
    "0079_tenant_domain_expiry", "0080_queue_snapshots", "0081_compile_latency_dimensions",
    "0082_signup_funnel_providers", "0083_compile_error_taxonomy",
    "0084_subscription_history", "0085_gdpr_requests", "0086_trial_attribution",
    "0087_email_delivery_events", "0088_admin_incidents",
    "0089_ai_latency_retry", "0090_ats_score_baseline", "0091_dunning_history",
    "0092_document_complexity", "0093_admin_saved_views", "0094_template_health",
    "0096_retention_controls", "0097_two_person_approvals", "0099_tenant_domain_health",
    "0100_daily_metrics", "0101_view_as_user", "0102_admin_user_notes",
    "0103_abuse_review", "0104_refund_requests", "0106_admin_experiments",
    "0108_cohort_sync", "0109_error_alerts", "0111_email_outbound_ledger",
    "0112_analytics_cohort", "0113_entitlement_matrix",
    "0114_tenant_branding_updated_at", "0115_pdf_accessibility_status",
    "0116_release_events", "0117_payment_billing_country",
    "0118_in_app_surveys", "0119_product_feedback", "0120_feature_voting",
    "0121_ai_routing_prompt_telemetry", "0122_synthetic_checks",
    "0123_tenant_benchmark_opt_in", "0124_campaign_cost_reporting",
    "0125_application_outcome_signals", "0126_legal_cases_and_exports",
    "0127_cdp_export_propagation", "0128_identity_verifications",
    "0129_surface_usage_daily",
)
DODO_MAINLINE_REVISIONS = set(DODO_MAINLINE_REVISIONS_ORDERED)
BILLING_COLUMNS_ADDED_BY_REVISION = {
    "0077_admin_control_room": {
        "billing_webhook_events": {
            "acknowledged_at", "acknowledged_by", "acknowledgement_note",
            "reconcile_attempts", "last_reconcile_at", "last_reconcile_error",
            "last_reconcile_outcome",
        },
    },
    "0089_ai_latency_retry": {
        "llm_call_attempts": {
            "id", "occurred_at", "provider", "model", "feature", "plan", "run_ref",
            "attempt_number", "status", "retry_reason", "error_class", "latency_ms",
        },
    },
    "0091_dunning_history": {
        "subscription_status_history": {
            "id", "user_id", "subscription_id", "plan_id", "status", "previous_status",
            "event_type", "reason", "source", "provider_event_at", "provider_event_id",
            "applied", "recorded_at",
        },
    },
    "0092_document_complexity": {},
    "0113_entitlement_matrix": {
        "users": {"trial_started_at", "trial_ends_at", "trial_plan", "trial_converted_at"},
    },
    "0117_payment_billing_country": {
        "payments": {"billing_country"},
    },
    "0121_ai_routing_prompt_telemetry": {
        "llm_call_attempts": {
            "requested_provider", "requested_model", "fallback_reason",
            "prompt_id", "prompt_version", "input_tokens", "output_tokens",
            "cost_usd",
        },
    },
}
# Diagnostic-only ISO 4217 current-code snapshot, published 2026-09-17 by
# SIX (the ISO maintenance agency). This does not alter runtime sale settings.
# https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml
ISO4217_CURRENT_CODES = (
    'AED', 'AFN', 'ALL', 'AMD', 'AOA', 'ARS', 'AUD', 'AWG', 'AZN', 'BAM', 'BBD', 'BDT',
    'BHD', 'BIF', 'BMD', 'BND', 'BOB', 'BOV', 'BRL', 'BSD', 'BTN', 'BWP', 'BYN', 'BZD',
    'CAD', 'CDF', 'CHE', 'CHF', 'CHW', 'CLF', 'CLP', 'CNY', 'COP', 'COU', 'CRC', 'CUP',
    'CVE', 'CZK', 'DJF', 'DKK', 'DOP', 'DZD', 'EGP', 'ERN', 'ETB', 'EUR', 'FJD', 'FKP',
    'GBP', 'GEL', 'GHS', 'GIP', 'GMD', 'GNF', 'GTQ', 'GYD', 'HKD', 'HNL', 'HTG', 'HUF',
    'IDR', 'ILS', 'INR', 'IQD', 'IRR', 'ISK', 'JMD', 'JOD', 'JPY', 'KES', 'KGS', 'KHR',
    'KMF', 'KPW', 'KRW', 'KWD', 'KYD', 'KZT', 'LAK', 'LBP', 'LKR', 'LRD', 'LSL', 'LYD',
    'MAD', 'MDL', 'MGA', 'MKD', 'MMK', 'MNT', 'MOP', 'MRU', 'MUR', 'MVR', 'MWK', 'MXN',
    'MXV', 'MYR', 'MZN', 'NAD', 'NGN', 'NIO', 'NOK', 'NPR', 'NZD', 'OMR', 'PAB', 'PEN',
    'PGK', 'PHP', 'PKR', 'PLN', 'PYG', 'QAR', 'RON', 'RSD', 'RUB', 'RWF', 'SAR', 'SBD',
    'SCR', 'SDG', 'SEK', 'SGD', 'SHP', 'SLE', 'SOS', 'SRD', 'SSP', 'STN', 'SVC', 'SYP',
    'SZL', 'THB', 'TJS', 'TMT', 'TND', 'TOP', 'TRY', 'TTD', 'TWD', 'TZS', 'UAH', 'UGX',
    'USD', 'USN', 'UYI', 'UYU', 'UYW', 'UZS', 'VED', 'VES', 'VND', 'VUV', 'WST', 'XAD',
    'XAF', 'XAG', 'XAU', 'XBA', 'XBB', 'XBC', 'XBD', 'XCD', 'XCG', 'XDR', 'XOF', 'XPD',
    'XPF', 'XPT', 'XSU', 'XTS', 'XUA', 'XXX', 'YER', 'ZAR', 'ZMW', 'ZWG',
)
PRODUCT_KEYS = {
    "basic": "BASIC_MONTHLY", "basic_annual": "BASIC_ANNUAL",
    "pro": "PRO_MONTHLY", "pro_annual": "PRO_ANNUAL",
    "byok": "BYOK_MONTHLY", "byok_annual": "BYOK_ANNUAL",
    "student": "STUDENT", "team": "TEAM", "weekly": "WEEKLY", "lifetime": "LIFETIME",
}
ENV_KEYS = {
    "BILLING_MODE", "DODO_MODE", "ENVIRONMENT", "DEPLOY_TARGET", "SKIP_ENV_VALIDATION", "DATABASE_URL", "SUBSCRIPTION_PLANS",
    "WEEKLY_AMOUNT_MINOR", "LIFETIME_AMOUNT_MINOR", "BILLING_CURRENCY",
    *(f"DODO_{mode}_{kind}" for mode in ("TEST", "LIVE") for kind in ("API_KEY", "WEBHOOK_KEY", "BUSINESS_ID")),
    *(f"DODO_{mode}_PRODUCT_{key}" for mode in ("TEST", "LIVE") for key in PRODUCT_KEYS.values()),
}
PAID_PLANS = (*PRODUCT_KEYS, "basic_monthly", "pro_monthly", "byok_monthly", "student_monthly", "team_monthly")
TABLES = ("users", "subscriptions", "team_seats", "alembic_version", "resume_optimization_runs",
          "render_artifact_manifests", "billing_webhook_events", "payment_refunds", "payments", "coupon_redemptions",
          "feature_flags", "plan_features", "plan_catalog", "plan_catalog_revisions",
          "plan_quota_overrides", "plan_quota_revisions", "role_features",
          "redis_authority_control", "quota_ledger_accounts", "quota_ledger_reservations",
          "admin_audit_log", "admin_refund_requests", "admin_alerts", "subscription_history",
          "gdpr_requests", "gdpr_request_events", "gdpr_legal_holds", "trial_attributions",
          "email_delivery_events", "email_recipient_suppressions", "admin_incidents",
          "llm_call_attempts", "subscription_status_history", "admin_saved_views",
          "admin_segments", "template_health_checks", "retention_policies",
          "retention_policy_revisions", "retention_runs", "admin_approvals",
          "tenant_domain_events", "admin_daily_metrics", "admin_view_as_sessions",
          "admin_user_notes", "admin_user_tags", "abuse_review_items",
          "admin_experiments", "admin_experiment_assignments",
          "admin_experiment_exposures", "feature_cohorts", "feature_cohort_members",
          "feature_cohort_flag_mappings", "admin_error_groups", "email_outbound_messages", "usage_analytics",
          "tenants", "compilations", "deployment_events", "survey_definitions",
          "survey_responses", "survey_dismissals", "product_feedback",
          "feature_requests", "feature_request_votes", "synthetic_check_results",
          "tenant_benchmark_opt_ins", "campaign_costs", "resume_optimization_stages",
          "employer_integrations", "application_outcome_events",
          "application_candidate_signals", "application_submissions",
          "legal_cases", "legal_case_exports", "posthog_propagation_jobs",
          "identity_verifications", "surface_usage_daily")
CURRENT_BILLING_COLUMNS = {
    "users": {"id", "subscription_plan", "subscription_status", "subscription_id"},
    "subscriptions": {"id", "user_id", "plan_id", "status", "provider", "razorpay_subscription_id", "provider_subscription_id",
                      "provider_checkout_session_id", "provider_customer_id", "provider_product_id", "provider_event_at",
                      "quoted_amount", "discount_percent", "quoted_tax_inclusive", "current_period_start", "current_period_end"},
    "payments": {"id", "user_id", "subscription_id", "provider", "razorpay_payment_id", "provider_payment_id", "provider_event_at",
                 "amount", "currency", "status", "billing_country"},
    "billing_webhook_events": {"id", "provider", "event_id", "event_type", "payload_sha256", "event_at", "status",
                               "attempts", "last_error", "received_at", "processed_at", "event_resource_id",
                               "acknowledged_at", "acknowledged_by", "acknowledgement_note", "reconcile_attempts",
                               "last_reconcile_at", "last_reconcile_error", "last_reconcile_outcome"},
    "payment_refunds": {"id", "payment_id", "provider", "provider_refund_id", "amount", "currency", "status", "reason", "created_at"},
    "coupon_redemptions": {"id", "coupon_id", "user_id", "subscription_id", "status", "redeemed_at"},
    "team_seats": {"owner_user_id", "member_user_id", "status"},
    "llm_call_attempts": {"id", "occurred_at", "provider", "model", "feature", "plan", "run_ref",
                          "attempt_number", "status", "retry_reason", "error_class", "latency_ms",
                          "requested_provider", "requested_model", "fallback_reason",
                          "prompt_id", "prompt_version", "input_tokens", "output_tokens", "cost_usd"},
    "subscription_status_history": {"id", "user_id", "subscription_id", "plan_id", "status", "previous_status",
                                    "event_type", "reason", "source", "provider_event_at", "provider_event_id",
                                    "applied", "recorded_at"},
}
DATABASE_FAILURE_REASONS = {
    "configuration": "rollout_database_configuration_failed",
    "engine": "rollout_database_engine_failed",
    "connect": "rollout_database_connect_failed",
    "read_only_setup": "rollout_database_read_only_setup_failed",
    "schema_metadata": "rollout_database_schema_metadata_failed",
    "schema_revision": "rollout_database_schema_revision_failed",
    "aggregate_counts": "rollout_database_aggregate_counts_failed",
    "cleanup": "rollout_database_cleanup_failed",
}


class DatabaseDiagnosticFailure(Exception):
    """A fixed code-position marker; never carries driver or customer details."""

    def __init__(self, stage: str):
        self.stage = canonical_choice(stage, tuple(DATABASE_FAILURE_REASONS))
        if self.stage == "invalid":
            raise ValueError("Invalid database diagnostic stage")
        super().__init__("Database diagnostic failed")


@contextmanager
def database_step(stage: str):
    try:
        yield
    except Exception:
        raise DatabaseDiagnosticFailure(stage) from None


CAPABILITY_SCHEMA_COLUMNS = {
    "0069_capability_catalog": {
        "feature_flags": {"key", "enabled", "label", "description", "updated_at"},
        "plan_features": {"plan_family", "feature_key", "enabled", "updated_at"},
    },
    "0070_plan_catalog": {
        "plan_catalog": {"sku", "name", "description", "visible", "purchase_enabled", "display_order", "version", "updated_by", "updated_at"},
        "plan_catalog_revisions": {"sku", "version", "snapshot", "changed_by", "created_at"},
    },
    "0071_plan_quotas": {
        "plan_quota_overrides": {"sku", "dimension", "limit_value", "version", "updated_by", "updated_at"},
        "plan_quota_revisions": {"sku", "dimension", "limit_value", "version", "changed_by", "created_at"},
    },
    "0072_capability_roles": {
        "role_features": {"role", "feature_key", "enabled", "updated_at"},
    },
    # Insert-only seed migration: no new tables or columns. The ordered entry
    # still requires every preceding capability and billing fingerprint.
    "0073_d14_subfeatures": {},
    # These are disabled Redis cutover foundations. The preflight must still
    # verify their actual schema before accepting the current Alembic stamp.
    "0074_redis_authority_freeze": {
        "redis_authority_control": {
            "id", "generation", "phase", "active_backend", "freeze_reason", "freeze_id", "updated_at",
        },
    },
    "0075_durable_quota_ledger": {
        "quota_ledger_accounts": {
            "user_id", "dimension", "period", "status", "used", "opening_used", "source_ref",
            "source_sha256", "reconciled_at", "created_at", "updated_at",
        },
        "quota_ledger_reservations": {
            "id", "user_id", "dimension", "period", "window", "intent_fingerprint",
            "cost", "limit_value", "state", "used_after", "created_at", "refunded_at", "settled_at",
        },
    },
    # Constraint-only widening for a declared spare handover: no new tables
    # or columns. The ordered entry still requires every preceding fingerprint.
    "0076_spare_authority_handover": {},
    "0077_admin_control_room": {
        "admin_audit_log": {
            "id", "actor_user_id", "actor_email", "action", "target_type", "target_id", "reason",
            "request_id", "ip_address", "before", "after", "event_metadata", "created_at",
        },
        "admin_refund_requests": {
            "id", "payment_id", "status", "amount", "currency", "provider_item_id", "tax_inclusive",
            "reason", "decision_note", "requested_by", "requested_email", "approved_by", "approved_email",
            "executed_by", "provider_refund_id", "last_error", "requested_at", "decided_at", "executed_at",
            "updated_at",
        },
    },
    "0078_admin_alerts": {
        "admin_alerts": {
            "id", "kind", "severity", "owner", "title", "dedupe_key", "payload", "runbook_url",
            "state", "occurrence_count", "first_seen_at", "last_seen_at", "acknowledged_by",
            "acknowledged_at", "acknowledgement_note", "snoozed_by", "snoozed_at", "snooze_until",
            "resolved_at", "resolution", "created_at", "updated_at",
        },
    },
    # Adds tenant domain-expiry metadata only; the ordered entry still requires
    # every preceding capability and billing fingerprint.
    "0079_tenant_domain_expiry": {},
    # Adds the operational queue-snapshot table only.
    "0080_queue_snapshots": {},
    # Adds aggregate compile-latency attribution columns only.
    "0081_compile_latency_dimensions": {},
    # Adds the signup-funnel event table and users.auth_provider only.
    "0082_signup_funnel_providers": {},
    # Adds the allowlisted compile-error class column/index only.
    "0083_compile_error_taxonomy": {},
    # Adds the append-only subscription-history ledger and baseline rows.
    "0084_subscription_history": {
        "subscription_history": {
            "id", "user_id", "subscription_id", "plan_id", "previous_plan_id",
            "status", "previous_status", "current_period_start",
            "current_period_end", "event_type", "reason", "source",
            "effective_at", "recorded_at",
        },
    },
    # Adds the GDPR request queue, append-only transitions and legal holds.
    "0085_gdpr_requests": {
        "gdpr_requests": {
            "id", "user_id", "request_type", "status", "legal_review_status",
            "identity_verified_at", "reauthenticated_at", "confirmed_at",
            "legal_reviewed_by", "legal_reviewed_at", "legal_review_note",
            "legal_hold_blocked", "export_token_hash", "export_issued_at",
            "export_expires_at", "export_downloaded_at", "export_sha256",
            "export_size_bytes", "failure_code", "failure_detail", "table_results",
            "retention_exceptions", "attempts", "created_at", "updated_at", "finished_at",
        },
        "gdpr_request_events": {
            "id", "request_id", "event", "actor_type", "actor_user_id",
            "from_status", "to_status", "reason", "event_metadata", "created_at",
        },
        "gdpr_legal_holds": {
            "id", "user_id", "reason", "placed_by", "placed_email", "placed_at",
            "active", "released_by", "released_email", "released_at", "release_reason",
        },
    },
    # Adds consented trial attribution and trial-to-user/subscription linkage.
    "0086_trial_attribution": {
        "trial_attributions": {
            "id", "trial_id", "user_id", "subscription_id", "consent_granted",
            "acquisition_source", "acquisition_medium", "acquisition_campaign",
            "acquisition_content", "acquisition_term", "referrer_host", "landing_path",
            "plan_id", "trial_started_at", "signup_at", "paid_at", "created_at", "updated_at",
        },
    },
    # Adds signed email delivery/bounce/complaint events and suppression rows.
    "0087_email_delivery_events": {
        "email_delivery_events": {
            "id", "provider_event_id", "event_type", "provider", "provider_message_id",
            "recipient_hash", "bounce_type", "bounce_subtype", "retryable",
            "delivery_id", "occurred_at", "received_at",
        },
        "email_recipient_suppressions": {
            "id", "recipient_hash", "reason", "source_event_id", "provider",
            "delivery_id", "created_at", "updated_at",
        },
    },
    # Adds the administrative incident timeline.
    "0088_admin_incidents": {
        "admin_incidents": {
            "id", "status", "severity", "title", "summary", "services", "owner",
            "links", "related_alert_keys", "deploy_sha", "deploy_url", "started_at",
            "ended_at", "created_by", "updated_by", "created_at", "updated_at",
        },
    },
    "0089_ai_latency_retry": {
        "llm_call_attempts": {
            "id", "occurred_at", "provider", "model", "feature", "plan", "run_ref",
            "attempt_number", "status", "retry_reason", "error_class", "latency_ms",
        },
    },
    "0091_dunning_history": {
        "subscription_status_history": {
            "id", "user_id", "subscription_id", "plan_id", "status", "previous_status",
            "event_type", "reason", "source", "provider_event_at", "provider_event_id",
            "applied", "recorded_at",
        },
    },
    "0092_document_complexity": {},
    "0093_admin_saved_views": {
        "admin_saved_views": {
            "id", "owner_user_id", "name", "name_key", "scope", "filters",
            "columns", "sort", "range_days", "shared", "is_default", "version",
            "created_at", "updated_at", "deleted_at",
        },
        "admin_segments": {
            "id", "owner_user_id", "name", "name_key", "description", "definition",
            "shared", "version", "created_at", "updated_at", "deleted_at",
        },
    },
    "0094_template_health": {
        "template_health_checks": {
            "id", "template_id", "status", "error_class", "visual_test", "commit_sha",
            "ci_run_id", "source", "assets_present", "compile_samples",
            "compile_failures", "status_detail", "idempotency_key", "checked_at",
        },
    },
    "0096_retention_controls": {
        "retention_policies": {
            "data_class", "configured_hours", "schedule_hours", "enabled", "version",
            "updated_by", "updated_at", "change_reason",
        },
        "retention_policy_revisions": {
            "data_class", "version", "snapshot", "changed_by", "reason", "created_at",
        },
        "retention_runs": {
            "id", "data_class", "mode", "status", "retention_hours", "effective_hours",
            "cutoff_at", "scanned", "eligible", "protected_active_jobs",
            "protected_legal_hold", "protected_immutable", "recent", "affected",
            "batch_limit", "has_more", "started_by", "reason", "detail",
            "idempotency_key", "started_at", "finished_at",
        },
    },
    "0097_two_person_approvals": {
        "admin_approvals": {
            "id", "request_type", "resource_type", "resource_id", "payload_hash",
            "payload", "reason", "status", "requested_by", "approved_by",
            "decision_note", "execution_note", "executed_by", "result", "requested_at",
            "expires_at", "decided_at", "executed_at", "audit_request_id",
            "audit_decision_id", "audit_execution_id", "created_at", "updated_at",
        },
    },
    "0099_tenant_domain_health": {
        "tenant_domain_events": {
            "id", "tenant_id", "domain", "event_type", "error_class", "checked_at",
        },
    },
    "0100_daily_metrics": {
        "admin_daily_metrics": {
            "metric_date", "new_users", "active_users", "usage_events",
            "compilations", "completed_compilations", "failed_compilations",
            "optimizations", "payments_count", "gross_revenue_minor",
            "refunds_count", "refund_amount_minor", "refreshed_at",
        },
    },
    "0101_view_as_user": {
        "admin_view_as_sessions": {
            "id", "approval_id", "admin_user_id", "target_user_id", "token_hash",
            "scope", "reason", "created_at", "expires_at", "ended_at", "ended_by",
            "end_reason",
        },
    },
    "0102_admin_user_notes": {
        "admin_user_notes": {
            "id", "target_user_id", "author_user_id", "author_role", "body", "tags",
            "visibility", "version", "updated_by", "edited_at", "created_at",
            "updated_at", "deleted_at", "deleted_by", "delete_reason",
        },
        "admin_user_tags": {
            "id", "target_user_id", "tag", "created_by", "created_by_role",
            "created_at", "removed_at", "removed_by", "remove_reason",
        },
    },
    "0103_abuse_review": {
        "abuse_review_items": {
            "id", "signal_type", "subject_type", "subject_key", "severity", "status",
            "dedupe_key", "occurrence_count", "window_days", "first_seen_at",
            "last_seen_at", "evidence", "evidence_links", "assigned_to", "assigned_by",
            "assigned_at", "decision", "decided_by", "decided_at", "decision_reason",
            "enforcement_action", "approval_id", "execution_count", "last_executed_at",
            "created_at", "updated_at",
        },
    },
    "0104_refund_requests": {
        "admin_refund_requests": {
            "id", "payment_id", "status", "amount", "currency", "provider_item_id",
            "request_kind", "evidence", "tax_inclusive", "reason", "decision_note",
            "requested_by", "requested_email", "approved_by", "approved_email",
            "executed_by", "provider_refund_id", "last_error", "requested_at",
            "decided_at", "executed_at", "updated_at",
        },
    },
    "0106_admin_experiments": {
        "admin_experiments": {
            "id", "experiment_key", "name", "hypothesis", "primary_metric",
            "guardrail_metrics", "variants", "flag_key", "posthog_insight_url",
            "minimum_sample_per_variant", "status", "registration_hash",
            "created_by", "started_by", "stopped_by", "started_at", "stopped_at",
            "stop_reason", "created_at", "updated_at",
        },
        "admin_experiment_assignments": {
            "id", "experiment_id", "user_id", "variant", "bucket", "assigned_at",
            "reverted_at",
        },
        "admin_experiment_exposures": {
            "id", "experiment_id", "assignment_id", "user_id", "variant",
            "window_date", "source", "exposed_at",
        },
    },
    "0108_cohort_sync": {
        "feature_cohorts": {
            "id", "key", "name", "description", "tenant_id", "posthog_cohort_id",
            "minimum_size", "stale_after_seconds", "sync_state", "synced_size",
            "last_sync_attempt_at", "last_synced_at", "last_sync_error",
            "created_at", "updated_at",
        },
        "feature_cohort_members": {"cohort_id", "user_id", "synced_at"},
        "feature_cohort_flag_mappings": {"cohort_id", "flag_key", "created_at"},
    },
    "0109_error_alerts": {
        "admin_error_groups": {
            "id", "source", "route", "release", "error_class", "occurrence_count",
            "window_events", "window_started_at", "first_seen_at", "last_seen_at",
            "last_alerted_at", "alert_count", "created_at", "updated_at",
        },
    },
    "0111_email_outbound_ledger": {
        "email_outbound_messages": {
            "id", "provider", "provider_message_id", "idempotency_key", "stream",
            "category", "source", "recipient_hash", "status", "retryable",
            "provider_status_code", "failure_code", "attempts", "accepted_at",
            "delivered_at", "delayed_at", "bounced_at", "complained_at",
            "failed_at", "last_event_at", "created_at", "updated_at",
        },
    },
    "0112_analytics_cohort": {
        "users": {"is_test_account"},
        "usage_analytics": {"is_test_event"},
    },
    "0113_entitlement_matrix": {},
    "0114_tenant_branding_updated_at": {
        "tenants": {"branding_updated_at"},
    },
    "0115_pdf_accessibility_status": {
        "compilations": {"pdf_accessibility"},
    },
    "0116_release_events": {
        "deployment_events": {
            "id", "commit_sha", "environment", "deployed_at", "release_label",
            "source", "idempotency_key", "recorded_at",
        },
    },
    "0117_payment_billing_country": {},
    "0118_in_app_surveys": {
        "survey_definitions": {
            "id", "key", "name", "prompt", "kind", "status",
            "target_plan_families", "target_feature_keys", "trigger_event",
            "surface", "cooldown_days", "display_cap", "version", "created_at",
            "updated_at", "activated_at", "archived_at", "created_by", "updated_by",
        },
        "survey_responses": {
            "id", "survey_id", "respondent_key", "score", "plan_family",
            "feature_key", "trigger_event", "surface", "consent_evidence",
            "consent_verified_at", "created_at",
        },
        "survey_dismissals": {
            "id", "survey_id", "respondent_key", "dismissed_at", "snoozed_until",
        },
    },
    "0119_product_feedback": {
        "product_feedback": {
            "id", "submitter_user_id", "tenant_id", "category", "message",
            "status", "assignee_user_id", "tags", "route", "analytics_session_id",
            "analytics_consent_granted", "consent_recorded_at", "version",
            "created_at", "updated_at", "resolved_at", "resolved_by",
        },
    },
    "0120_feature_voting": {
        "feature_requests": {
            "id", "title", "body", "author_user_id", "visibility", "tenant_id",
            "status", "merged_into_request_id", "version", "created_at",
            "updated_at", "closed_at", "moderated_at", "moderated_by", "deleted_at",
        },
        "feature_request_votes": {
            "id", "request_id", "user_id", "created_at",
        },
    },
    "0121_ai_routing_prompt_telemetry": {
        "llm_call_attempts": {
            "requested_provider", "requested_model", "fallback_reason",
            "prompt_id", "prompt_version", "input_tokens", "output_tokens",
            "cost_usd",
        },
        "resume_optimization_stages": {"prompt_id", "prompt_version"},
    },
    "0122_synthetic_checks": {
        "synthetic_check_results": {
            "id", "run_key", "tool", "environment", "check_key", "required",
            "status", "latency_ms", "observed_at", "failure_code",
            "failure_summary", "created_at",
        },
    },
    "0123_tenant_benchmark_opt_in": {
        "tenant_benchmark_opt_ins": {
            "tenant_id", "opted_in", "updated_at",
        },
    },
    "0124_campaign_cost_reporting": {
        "campaign_costs": {
            "id", "campaign", "source", "period_start", "period_end",
            "spend_minor", "currency", "notes", "created_by", "updated_by",
            "created_at", "updated_at",
        },
    },
    "0125_application_outcome_signals": {
        "employer_integrations": {
            "id", "name", "provider", "company_token", "key_prefix", "key_hash",
            "is_active", "created_by", "last_used_at", "request_count",
            "created_at", "updated_at",
        },
        "application_outcome_events": {
            "id", "application_id", "user_id", "source", "event", "reason_code",
            "note", "occurred_at", "received_at", "employer_integration_id",
            "external_event_id",
        },
        "application_candidate_signals": {
            "application_id", "user_id", "priority", "visible_to_employer",
            "share_token", "share_token_created_at", "created_at", "updated_at",
        },
        "application_submissions": {
            "external_application_id", "applicant_email_hash",
        },
    },
    "0126_legal_cases_and_exports": {
        "legal_cases": {
            "id", "case_number", "title", "description", "created_by",
            "created_by_email", "created_at",
        },
        "legal_case_exports": {
            "id", "case_id", "status", "reason", "created_by", "created_by_email",
            "created_at", "expires_at", "downloaded_at", "downloaded_by",
            "downloaded_email", "revoked_at", "revoked_by", "revoked_email",
            "revoke_reason", "token_hash", "payload_sha256", "bundle_sha256",
            "size_bytes", "scope_snapshot", "row_counts", "failure_code",
        },
        "gdpr_legal_holds": {"case_id", "scope_type", "scope_id"},
    },
    "0127_cdp_export_propagation": {
        "posthog_propagation_jobs": {
            "id", "action", "subject_digest", "subject_id", "status",
            "attempts", "last_error_code", "requested_by", "next_attempt_at",
            "created_at", "updated_at", "completed_at",
        },
    },
    "0128_identity_verifications": {
        "identity_verifications": {
            "user_id", "provider", "issuer", "subject_hash", "assurance_level",
            "verified_at", "created_at", "updated_at",
        },
    },
    "0129_surface_usage_daily": {
        "surface_usage_daily": {
            "id", "day", "surface", "route", "status_class", "user_id",
            "requests", "quota_units", "metered_requests", "last_request_at",
        },
    },
}


def read_environment(environ: Mapping[str, str] | None = None, backend_root: Path = BACKEND_ROOT) -> dict[str, str]:
    """Match Settings file precedence without initializing Settings or the app."""
    values: dict[str, str] = {}
    for path in (backend_root.parent / ".env", backend_root / ".env"):
        if path.is_file():
            values.update({k: v for k, v in dotenv_values(path).items() if k in ENV_KEYS and k != "SKIP_ENV_VALIDATION" and v is not None})
    values.update({k: v for k, v in (os.environ if environ is None else environ).items() if k in ENV_KEYS})
    return values


def public_defaults(backend_root: Path = BACKEND_ROOT) -> dict[str, Any]:
    # Literal evaluation never runs configuration code, validators or imports.
    tree = ast.parse((backend_root / "app/core/config.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    field = next(n for n in cls.body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)
                 and n.target.id == "SUBSCRIPTION_PLANS")
    return ast.literal_eval(next(k.value for k in field.value.keywords if k.arg == "default"))


def known_revisions(backend_root: Path = BACKEND_ROOT) -> set[str]:
    revisions = set()
    for path in (backend_root / "alembic/versions").glob("*.py"):
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "revision" for t in node.targets):
                revisions.add(ast.literal_eval(node.value))
    return revisions


PUBLIC_ENV_KEYS = {
    "BILLING_MODE", "DODO_MODE", "ENVIRONMENT", "DEPLOY_TARGET", "SKIP_ENV_VALIDATION",
    "SUBSCRIPTION_PLANS", "WEEKLY_AMOUNT_MINOR", "LIFETIME_AMOUNT_MINOR", "BILLING_CURRENCY",
}


def canonical_choice(value: Any, choices: tuple[str, ...], fallback: str = "invalid") -> str:
    """Return a public constant, never the caller's original input string."""
    if type(value) is str:
        for choice in choices:
            if value == choice:
                return choice
    return fallback


def configuration_inputs(env: Mapping[str, str]) -> tuple[dict[str, str], dict[str, Any]]:
    """Separate public settings from credentials before report construction.

    Raw credentials, product identifiers and the database URL never enter the
    public settings mapping. Only explicit presence booleans cross this boundary.
    """
    mode = (env.get("DODO_MODE") or "test").strip().lower()
    prefix = "DODO_LIVE" if mode == "live" else "DODO_TEST"
    valid_mode = mode in {"test", "live"}
    presence = {
        "api": bool(valid_mode and env.get(prefix + "_API_KEY")),
        "webhook": bool(valid_mode and env.get(prefix + "_WEBHOOK_KEY")),
        "business": bool(valid_mode and env.get(prefix + "_BUSINESS_ID")),
        "products": {sku: bool(valid_mode and env.get(prefix + "_PRODUCT_" + key))
                     for sku, key in PRODUCT_KEYS.items()},
    }
    return {name: env[name] for name in PUBLIC_ENV_KEYS if name in env}, presence


def configuration_report(env: Mapping[str, str], presence: Mapping[str, Any],
                         backend_root: Path = BACKEND_ROOT) -> tuple[dict, list[str]]:
    sales_mode = canonical_choice((env.get("BILLING_MODE") or "auto").strip().lower(), ("auto", "required", "disabled"))
    mode = canonical_choice((env.get("DODO_MODE") or "test").strip().lower(), ("test", "live"))
    environment = canonical_choice((env.get("ENVIRONMENT") or "development").strip().lower(),
                                   ("development", "dev", "test", "testing", "staging", "production"))
    deploy_target = canonical_choice((env.get("DEPLOY_TARGET") or "local").strip().lower(), ("local", "modal"))
    production = environment in {"production", "staging"}
    valid_mode = mode in {"test", "live"}
    report = {
        "billing_mode": sales_mode,
        "dodo_mode": mode, "production_like": production,
        "environment": environment,
        "deploy_target": deploy_target,
        "skip_env_validation": env.get("SKIP_ENV_VALIDATION") == "true",
        "active_business_id_present": presence["business"] is True,
        "active_api_key_present": presence["api"] is True,
        "active_webhook_key_present": presence["webhook"] is True,
        "catalog_verification": "local_expectations_only_not_provider_verified", "skus": {},
    }
    startup_reasons = []
    optional_amounts = {}
    for sku in ("weekly", "lifetime"):
        try:
            optional_amounts[sku] = TypeAdapter(NonNegativeInt).validate_python(env.get(f"{sku.upper()}_AMOUNT_MINOR", "0"))
        except Exception:
            optional_amounts[sku] = None
            startup_reasons.append("invalid_optional_sku_amount")
    if report["billing_mode"] == "invalid" or not valid_mode:
        startup_reasons.append("invalid_billing_mode")
    any_key = report["active_api_key_present"] or report["active_webhook_key_present"]
    both_keys = report["active_api_key_present"] and report["active_webhook_key_present"]
    if sales_mode != "disabled" and production and any_key and mode != "live":
        startup_reasons.append("production_test_credentials_not_allowed")
    if sales_mode == "required" and not both_keys:
        startup_reasons.append("required_credentials_missing")
    if sales_mode != "disabled" and any_key and not both_keys:
        startup_reasons.append("partial_active_credentials")
    report.update(startup_configuration_valid=not startup_reasons,
                  startup_configuration_reasons=startup_reasons,
                  startup_validation_scope="strict_billing_rules_only_without_skip_bypass")
    blockers = list(startup_reasons)
    if report["environment"] == "invalid" or report["deploy_target"] == "invalid":
        blockers.append("unrecognized_environment_context")
    if sales_mode == "disabled":
        blockers.append("billing_disabled")
    if production and mode != "live":
        blockers.append("production_requires_live_mode")
    if not report["active_api_key_present"] or not report["active_webhook_key_present"]:
        blockers.append("active_credentials_incomplete")
    catalog = public_defaults(backend_root)
    try:
        if "SUBSCRIPTION_PLANS" in env:
            catalog = json.loads(env["SUBSCRIPTION_PLANS"])
        if not isinstance(catalog, dict):
            raise ValueError
    except (ValueError, TypeError):
        catalog = {}
        startup_reasons.append("invalid_local_catalog")
        blockers.append("invalid_local_catalog")
    for sku in PRODUCT_KEYS:
        plan = catalog.get(sku, {})
        if not isinstance(plan, dict):
            plan = {}
        price, currency, interval = plan.get("price"), plan.get("currency"), plan.get("interval")
        if sku in {"weekly", "lifetime"}:
            price = optional_amounts[sku]
            currency = env.get("BILLING_CURRENCY", "INR").upper()
        price = price if type(price) is int and 0 <= price < 10**12 else None
        if currency is not None:
            currency = canonical_choice(currency, ISO4217_CURRENT_CODES, fallback="invalid")
            if currency == "invalid":
                currency = None
                blockers.append("invalid_local_currency_expectation")
        interval = interval if isinstance(interval, str) and interval in {"day", "week", "month", "year", "lifetime"} else None
        tax = plan.get("tax_inclusive", True)
        tax = tax if type(tax) is bool else None
        mapped = bool(valid_mode and presence["products"].get(sku) is True)
        valid = price is not None and price > 0 and currency is not None and interval is not None and tax is not None
        report["skus"][sku] = {"product_id_configured": mapped, "configured": bool(mapped and valid),
                               "price_minor": price, "currency": currency, "interval": interval, "tax_inclusive": tax}
        if mapped and not valid:
            blockers.append("invalid_configured_sku_expectations")
    if not any(sku["configured"] for sku in report["skus"].values()):
        blockers.append("no_paid_sku_configured")
    blockers = list(dict.fromkeys(blockers))
    report.update(checkout_configuration_available=not blockers, checkout_configuration_reasons=list(blockers),
                  startup_configuration_valid=not startup_reasons,
                  startup_configuration_reasons=list(dict.fromkeys(startup_reasons)))
    return report, blockers


def billing_columns_for_revision(revision: str) -> dict[str, set[str]]:
    """Return the billing columns that a stamped mainline revision must have."""
    required = {table: set(names) for table, names in CURRENT_BILLING_COLUMNS.items()}
    position = DODO_MAINLINE_REVISIONS_ORDERED.index(revision)
    for added_revision, additions in BILLING_COLUMNS_ADDED_BY_REVISION.items():
        if position < DODO_MAINLINE_REVISIONS_ORDERED.index(added_revision):
            for table, columns in additions.items():
                required[table] -= columns
    return required


def classify_schema(revisions: list[str], columns: dict[str, set[str]], known: set[str]) -> str:
    if len(revisions) != 1 or revisions[0] not in known:
        return "unknown_requires_review"
    revision = revisions[0]
    dodo = {"provider", "provider_subscription_id"}.issubset(columns.get("subscriptions", set()))
    engine = {"render_artifact_manifests", "resume_optimization_runs"}.issubset(columns)
    any_dodo_columns = any(name == "provider" or name.startswith("provider_")
                           for table in ("subscriptions", "payments") for name in columns.get(table, set()))
    any_dodo_schema = any_dodo_columns or bool({"billing_webhook_events", "payment_refunds"} & columns.keys())
    if revision == "0061":
        if dodo and not engine and {"billing_webhook_events", "payment_refunds"}.issubset(columns):
            return "legacy_dodo_0061_requires_bridge_validation"
        if engine and not any_dodo_schema:
            return "known_mainline_pre_dodo"
        return "ambiguous_0061_requires_review"
    if revision in DODO_MAINLINE_REVISIONS:
        if not dodo or not engine:
            return "schema_revision_mismatch_requires_review"
        required_columns = billing_columns_for_revision(revision)
        if revision in {"0065", "0066", "0067"}:
            required_columns["billing_webhook_events"].discard("event_resource_id")
        if revision in {"0065", "0066"}:
            required_columns["coupon_redemptions"] -= {"subscription_id", "status"}
        if revision == "0065":
            required_columns["subscriptions"].discard("quoted_tax_inclusive")
        if not all(required <= columns.get(table, set()) for table, required in required_columns.items()):
            return "schema_revision_mismatch_requires_review"
        capability_revisions = tuple(CAPABILITY_SCHEMA_COLUMNS)
        if revision in capability_revisions:
            through_revision = capability_revisions.index(revision)
            for capability_revision in capability_revisions[:through_revision + 1]:
                if any(not required <= columns.get(table, set())
                       for table, required in CAPABILITY_SCHEMA_COLUMNS[capability_revision].items()):
                    return "schema_revision_mismatch_requires_review"
        return "current_dodo_head" if revision == EXPECTED_HEAD else "known_mainline_dodo_upgrade_required"
    engine_expected = revision in {"0060", "0062", "0063", "0064"}
    engine_present = "resume_optimization_runs" in columns if revision == "0060" else engine
    if any_dodo_schema or (engine_expected and not engine_present):
        return "schema_revision_mismatch_requires_review"
    return "known_mainline_pre_dodo"


def aggregate_counts(connection, columns: dict[str, set[str]]) -> dict[str, int]:
    if not {"id", "subscription_plan", "subscription_id"}.issubset(columns.get("users", set())):
        raise ValueError("unsupported_schema")
    subscription_columns = columns.get("subscriptions", set())
    historical = "FALSE"
    if {"id", "user_id"}.issubset(subscription_columns):
        identity = ["CAST(s.id AS text) = u.subscription_id"]
        for name in ("razorpay_subscription_id", "provider_subscription_id"):
            if name in subscription_columns:
                identity.append(f"s.{name} = u.subscription_id")
        provider = "s.provider = 'razorpay'" if "provider" in subscription_columns else "TRUE"
        historical = ("EXISTS (SELECT 1 FROM public.subscriptions s WHERE s.user_id=u.id AND "
                      + provider + " AND (" + " OR ".join(identity) + "))")
    # Raw pointers remain relevant even if a historical intent row is missing.
    cte = f"""WITH paid AS (
        SELECT u.id, u.subscription_plan FROM public.users u
        WHERE u.subscription_plan = ANY(:paid_plans)
          AND u.subscription_id IS NOT NULL AND u.subscription_id <> ''
          AND (u.subscription_id ~ '^(sub_|order_)' OR {historical})
    ) """
    result = connection.execute(text(cte + """SELECT
        (SELECT COUNT(*) FROM public.users WHERE subscription_plan = ANY(:paid_plans)
          AND subscription_id IS NOT NULL AND subscription_id <> '') AS paid_pointer_users,
        COUNT(*) AS historical_paid_pointer_users,
        COUNT(*) FILTER (WHERE subscription_plan IN ('team','team_monthly')) AS historical_team_owners
        FROM paid"""), {"paid_plans": list(PAID_PLANS)}).mappings().one()
    counts = {key: int(value) for key, value in result.items()}
    if {"owner_user_id", "status", "member_user_id"}.issubset(columns.get("team_seats", set())):
        counts["active_seats_inheriting_historical_owners"] = int(connection.scalar(text(cte + """
            SELECT COUNT(*) FROM public.team_seats t JOIN paid p ON p.id=t.owner_user_id
            WHERE p.subscription_plan IN ('team','team_monthly') AND t.status='active'
              AND t.member_user_id IS NOT NULL"""), {"paid_plans": list(PAID_PLANS)}))
    elif "team_seats" not in columns:
        counts["active_seats_inheriting_historical_owners"] = 0
    else:
        raise ValueError("unsupported_schema")
    mandate_ids = [f"s.{name} IS NOT NULL" for name in ("razorpay_subscription_id", "provider_subscription_id")
                   if name in subscription_columns]
    if mandate_ids and {"user_id", "status"}.issubset(subscription_columns):
        provider_filter = "s.provider='razorpay' AND " if "provider" in subscription_columns else ""
        counts["historical_live_mandate_users"] = int(connection.scalar(text(
            "SELECT COUNT(DISTINCT s.user_id) FROM public.subscriptions s WHERE " + provider_filter
            + "(" + " OR ".join(mandate_ids) + ") AND s.status = ANY(:live_statuses)"
        ), {"live_statuses": ["active", "created", "authenticated", "pending", "halted", "paused", "cancel_scheduled"]}))
    else:
        raise ValueError("unsupported_schema")
    if "provider" in subscription_columns:
        counts["existing_dodo_live_intent_users"] = int(connection.scalar(text(
            "SELECT COUNT(DISTINCT s.user_id) FROM public.subscriptions s "
            "WHERE s.provider='dodo' AND s.status = ANY(:live_statuses)"
        ), {"live_statuses": ["cancel_scheduled", "active", "past_due", "on_hold", "paused", "created", "pending",
                              "checkout_pending", "checkout_unknown"]}))
    else:
        counts["existing_dodo_live_intent_users"] = 0
    payment_columns = columns.get("payments", set())
    subscription_identity = {"provider", "razorpay_subscription_id", "provider_subscription_id"}
    payment_identity = {"provider", "razorpay_payment_id", "provider_payment_id"}
    if subscription_identity <= subscription_columns and payment_identity <= payment_columns:
        counts["suspect_legacy_billing_rows"] = billing_identity_mismatch_count(connection)
    elif "provider" in subscription_columns or "provider" in payment_columns:
        raise ValueError("unsupported_schema")
    else:
        counts["suspect_legacy_billing_rows"] = 0
    return counts


def billing_identity_mismatch_count(connection, *, schema: str = "public") -> int:
    """Count mixed-version writes without returning financial identifiers."""
    if re.fullmatch(r"[a-z][a-z0-9_]*", schema) is None:
        raise ValueError("invalid_schema")
    return int(connection.scalar(text(f"""
        SELECT
          (SELECT COUNT(*) FROM {schema}.subscriptions
           WHERE (provider = 'dodo' AND razorpay_subscription_id IS NOT NULL)
              OR (provider = 'razorpay' AND provider_subscription_id IS DISTINCT FROM razorpay_subscription_id))
        + (SELECT COUNT(*) FROM {schema}.payments
           WHERE (provider = 'dodo' AND razorpay_payment_id IS NOT NULL)
              OR (provider = 'razorpay' AND provider_payment_id IS DISTINCT FROM razorpay_payment_id))
    """)))


def database_report(database_url: str, *, backend_root: Path = BACKEND_ROOT, engine_factory=create_engine) -> dict:
    with database_step("configuration"):
        if not database_url:
            raise ValueError("database_unconfigured")
        url = make_url(re.sub(r"^postgres://", "postgresql://", database_url))
        if url.get_backend_name() != "postgresql":
            raise ValueError("unsupported_database")
        url = url.set(drivername="postgresql+psycopg2")
    with database_step("engine"):
        # Preserve URL-supplied TLS/routing options. Poolers may reject injected
        # startup GUCs; enforce read-only state and bounds on this transaction.
        engine = engine_factory(url, echo=False, hide_parameters=True, isolation_level="REPEATABLE READ",
                                execution_options={"postgresql_readonly": True},
                                connect_args={"connect_timeout": 5})
    connection_stage = "connect"
    try:
        with engine.connect() as connection:
            # Once entered, any unwrapped context-manager failure is cleanup.
            # Each database operation below has its own fixed stage marker.
            connection_stage = "cleanup"
            with database_step("read_only_setup"):
                transaction = connection.begin()
            try:
                with database_step("read_only_setup"):
                    connection.execute(text("SET TRANSACTION READ ONLY"))
                    if connection.scalar(text("SHOW transaction_read_only")) != "on":
                        raise ValueError("read_only_required")
                    connection.execute(text("SET LOCAL statement_timeout = '10s'"))
                    connection.execute(text("SET LOCAL lock_timeout = '2s'"))
                with database_step("schema_metadata"):
                    rows = connection.execute(text("""SELECT table_name,column_name FROM information_schema.columns
                        WHERE table_schema='public' AND table_name = ANY(:tables)"""), {"tables": list(TABLES)})
                    columns: dict[str, set[str]] = {}
                    for table, column in rows:
                        columns.setdefault(table, set()).add(column)
                with database_step("schema_revision"):
                    revisions = list(connection.scalars(text("SELECT version_num FROM public.alembic_version ORDER BY version_num")))
                    known = known_revisions(backend_root)
                    schema = classify_schema(revisions, columns, known)
                with database_step("aggregate_counts"):
                    counts = aggregate_counts(connection, columns)
                return {"status": "read_only_complete", "alembic_revisions": [r if r in known else "unrecognized" for r in revisions],
                        "schema_classification": schema, "counts": counts}
            finally:
                with database_step("cleanup"):
                    transaction.rollback()
    except DatabaseDiagnosticFailure:
        raise
    except Exception:
        raise DatabaseDiagnosticFailure(connection_stage) from None
    finally:
        with database_step("cleanup"):
            engine.dispose()


def collect_report(environ: Mapping[str, str] | None = None, *, backend_root: Path = BACKEND_ROOT,
                   engine_factory=create_engine) -> tuple[dict, int]:
    report: dict[str, Any] = {}
    try:
        env = read_environment(environ, backend_root)
        public_env, presence = configuration_inputs(env)
        report, blockers = configuration_report(public_env, presence, backend_root)
        report["database"] = database_report(env.get("DATABASE_URL", ""), backend_root=backend_root,
                                             engine_factory=engine_factory)
        database = report["database"]
        if database["schema_classification"] != "current_dodo_head":
            blockers.append("database_migration_or_review_required")
        if database["counts"]["historical_paid_pointer_users"]:
            blockers.append("historical_paid_accounts_require_cutover_review")
        if database["counts"]["historical_live_mandate_users"]:
            blockers.append("historical_live_mandates_require_cutover_review")
        if database["counts"]["suspect_legacy_billing_rows"]:
            blockers.append("suspect_legacy_billing_rows_require_review")
        report.update(status="blocked" if blockers else "ready", blockers=blockers)
        return report, 1 if blockers else 0
    except DatabaseDiagnosticFailure as failure:
        report.update(status="diagnostic_error", blockers=["diagnostics_incomplete"],
                      database={"status": "unavailable_or_unsupported", "failure_stage": failure.stage})
        return report, 2
    except Exception:
        # Never format exceptions: driver/parser messages may contain credentials,
        # environment values, SQL parameters or customer data.
        report.update(status="diagnostic_error", blockers=["diagnostics_incomplete"],
                      database={"status": "unavailable_or_unsupported"})
        return report, 2


PUBLIC_ENUM_FIELDS = {
    "status": ("ready", "blocked", "diagnostic_error"),
    "billing_mode": ("auto", "required", "disabled", "invalid"),
    "dodo_mode": ("test", "live", "invalid"),
    "environment": ("development", "dev", "test", "testing", "staging", "production", "invalid"),
    "deploy_target": ("local", "modal", "invalid"),
    "catalog_verification": ("local_expectations_only_not_provider_verified",),
    "startup_validation_scope": ("strict_billing_rules_only_without_skip_bypass",),
}
PUBLIC_BOOL_FIELDS = (
    "production_like", "skip_env_validation", "active_business_id_present",
    "active_api_key_present", "active_webhook_key_present", "startup_configuration_valid",
    "checkout_configuration_available",
)
PUBLIC_REASON_FIELDS = ("blockers", "startup_configuration_reasons", "checkout_configuration_reasons")
PUBLIC_REASON_CODES = (
    "invalid_optional_sku_amount", "invalid_billing_mode", "production_test_credentials_not_allowed",
    "required_credentials_missing", "partial_active_credentials", "unrecognized_environment_context",
    "billing_disabled", "production_requires_live_mode", "active_credentials_incomplete", "invalid_local_catalog",
    "invalid_configured_sku_expectations", "no_paid_sku_configured", "database_migration_or_review_required",
    "historical_paid_accounts_require_cutover_review", "historical_live_mandates_require_cutover_review",
    "suspect_legacy_billing_rows_require_review",
    "diagnostics_incomplete", "main_environment_not_production_like", "invalid_local_currency_expectation",
)
PUBLIC_COUNT_FIELDS = (
    "paid_pointer_users", "historical_paid_pointer_users", "historical_team_owners",
    "active_seats_inheriting_historical_owners", "historical_live_mandate_users", "existing_dodo_live_intent_users",
    "suspect_legacy_billing_rows",
)
PUBLIC_SCHEMA_STATES = (
    "unknown_requires_review", "legacy_dodo_0061_requires_bridge_validation", "known_mainline_pre_dodo",
    "ambiguous_0061_requires_review", "schema_revision_mismatch_requires_review", "current_dodo_head",
    "known_mainline_dodo_upgrade_required",
)


def _public_object(value: Any, allowed: set[str], required: set[str]) -> dict:
    if type(value) is not dict or not required <= value.keys() or value.keys() - allowed:
        raise ValueError("Invalid public diagnostic report")
    return value


def _public_bool(value: Any) -> bool:
    if value is True:
        return True
    if value is False:
        return False
    raise ValueError("Invalid public diagnostic report")


def _public_enum(value: Any, choices: tuple[str, ...]) -> str:
    # The selected literal is emitted, not the input object that was compared.
    for choice in choices:
        if type(value) is str and value == choice:
            return choice
    raise ValueError("Invalid public diagnostic report")


def _public_number(value: Any, *, maximum: int = 10**15) -> int:
    if type(value) is int and 0 <= value <= maximum:
        return value
    raise ValueError("Invalid public diagnostic report")


def public_report(raw: Any) -> dict[str, Any]:
    """Rebuild the complete public wire schema before either stdout boundary.

    Unknown keys, nested objects, arbitrary reason strings and string-valued
    booleans are rejected rather than echoed. Currency is intentionally public
    catalog metadata, emitted only as a canonical current ISO 4217 constant.
    This validator never accepts credentials, identifiers, URLs or row records.
    """
    allowed = set(PUBLIC_ENUM_FIELDS) | set(PUBLIC_BOOL_FIELDS) | set(PUBLIC_REASON_FIELDS) | {"skus", "database"}
    raw = _public_object(raw, allowed, {"status", "blockers", "database"})
    state = _public_enum(raw["status"], PUBLIC_ENUM_FIELDS["status"])
    if state != "diagnostic_error" and raw.keys() != allowed:
        raise ValueError("Invalid public diagnostic report")
    result: dict[str, Any] = {}
    for name, choices in PUBLIC_ENUM_FIELDS.items():
        if name in raw:
            result[name] = _public_enum(raw[name], choices)
    for name in PUBLIC_BOOL_FIELDS:
        if name in raw:
            result[name] = _public_bool(raw[name])
    for name in PUBLIC_REASON_FIELDS:
        if name in raw:
            values = raw[name]
            if type(values) is not list or len(values) > len(PUBLIC_REASON_CODES):
                raise ValueError("Invalid public diagnostic report")
            result[name] = [_public_enum(value, PUBLIC_REASON_CODES) for value in values]
    if "skus" in raw:
        rows = _public_object(raw["skus"], set(PRODUCT_KEYS), set(PRODUCT_KEYS))
        result["skus"] = {}
        sku_fields = {"product_id_configured", "configured", "price_minor", "currency", "interval", "tax_inclusive"}
        for sku in PRODUCT_KEYS:
            row = _public_object(rows[sku], sku_fields, sku_fields)
            currency = row["currency"]
            if currency is not None:
                currency = _public_enum(currency, ISO4217_CURRENT_CODES)
            result["skus"][sku] = {
                "product_id_configured": _public_bool(row["product_id_configured"]),
                "configured": _public_bool(row["configured"]),
                "price_minor": None if row["price_minor"] is None else _public_number(row["price_minor"], maximum=10**12 - 1),
                "currency": currency,
                "interval": None if row["interval"] is None else _public_enum(row["interval"], ("day", "week", "month", "year", "lifetime")),
                "tax_inclusive": None if row["tax_inclusive"] is None else _public_bool(row["tax_inclusive"]),
            }
    database = _public_object(raw["database"], {"status", "alembic_revisions", "schema_classification", "counts", "failure_stage"}, {"status"})
    database_state = _public_enum(database["status"], ("read_only_complete", "unavailable_or_unsupported"))
    result["database"] = {"status": database_state}
    if database_state == "read_only_complete":
        if database.keys() != {"status", "alembic_revisions", "schema_classification", "counts"}:
            raise ValueError("Invalid public diagnostic report")
        revisions = database["alembic_revisions"]
        if type(revisions) is not list or len(revisions) > 100:
            raise ValueError("Invalid public diagnostic report")
        result["database"].update(
            alembic_revisions=[_public_enum(value, (*sorted(known_revisions()), "unrecognized")) for value in revisions],
            schema_classification=_public_enum(database["schema_classification"], PUBLIC_SCHEMA_STATES),
        )
        counts = _public_object(database["counts"], set(PUBLIC_COUNT_FIELDS), set(PUBLIC_COUNT_FIELDS))
        result["database"]["counts"] = {name: _public_number(counts[name]) for name in PUBLIC_COUNT_FIELDS}
    else:
        if database.keys() - {"status", "failure_stage"} or state != "diagnostic_error":
            raise ValueError("Invalid public diagnostic report")
        if "failure_stage" in database:
            result["database"]["failure_stage"] = _public_enum(database["failure_stage"], tuple(DATABASE_FAILURE_REASONS))
    return result



def rollout_assessment(report: Mapping[str, Any], *, allow_configured_live: bool = False) -> dict[str, Any]:
    """Pure source-rollout policy for an already validated public report.

    Safe-disabled sales may migrate from an identified mainline revision even
    though live checkout is unavailable. An explicit operator-approved flag only
    releases the configured-live acceptance hold; it cannot bypass other guards.
    This function reads no files, environment, database or provider endpoints.
    """
    reasons: list[str] = []
    sales_state = "unsafe"
    acceptance = "unverified"
    try:
        _public_bool(allow_configured_live)
        state = _public_enum(report["status"], PUBLIC_ENUM_FIELDS["status"])
        if state == "diagnostic_error":
            reasons.append("rollout_diagnostics_incomplete")
        database = report["database"]
        if database["status"] == "unavailable_or_unsupported":
            if state != "diagnostic_error":
                raise ValueError("Invalid public diagnostic report")
            _public_object(database, {"status", "failure_stage"}, {"status"})
            reasons.append("rollout_database_diagnostics_incomplete")
            if "failure_stage" in database:
                stage = _public_enum(database["failure_stage"], tuple(DATABASE_FAILURE_REASONS))
                reasons.append(DATABASE_FAILURE_REASONS[stage])
            # Incomplete diagnostics may also lack configuration fields. This
            # valid failure report must block without reading absent metadata.
            return {"safe_to_rollout": False, "sales_state": sales_state,
                    "reasons": list(dict.fromkeys(reasons)), "live_sales_acceptance": acceptance}
        environment = _public_enum(report["environment"], PUBLIC_ENUM_FIELDS["environment"])
        target = _public_enum(report["deploy_target"], PUBLIC_ENUM_FIELDS["deploy_target"])
        if environment not in {"production", "staging"} or report["production_like"] is not True:
            reasons.append("rollout_requires_production_environment")
        if target != "modal":
            reasons.append("rollout_requires_modal_target")
        if report["startup_configuration_valid"] is not True or report["startup_configuration_reasons"] != []:
            reasons.append("rollout_billing_startup_invalid")
        if report["startup_validation_scope"] != "strict_billing_rules_only_without_skip_bypass":
            reasons.append("rollout_startup_assessment_unrecognized")
        if database["status"] != "read_only_complete":
            reasons.append("rollout_database_diagnostics_incomplete")
        schema = _public_enum(database["schema_classification"], PUBLIC_SCHEMA_STATES)
        revisions = database["alembic_revisions"]
        if type(revisions) is not list or len(revisions) != 1 or revisions[0] == "unrecognized":
            reasons.append("rollout_database_revision_unverified")
        elif (
            (schema == "current_dodo_head" and revisions[0] != EXPECTED_HEAD)
            or (schema == "known_mainline_dodo_upgrade_required" and revisions[0] not in DODO_MAINLINE_REVISIONS - {EXPECTED_HEAD})
            or (schema == "known_mainline_pre_dodo" and revisions[0] in DODO_MAINLINE_REVISIONS)
        ):
            reasons.append("rollout_database_revision_unverified")
        if schema not in {"known_mainline_pre_dodo", "known_mainline_dodo_upgrade_required", "current_dodo_head"}:
            reasons.append("rollout_database_schema_requires_review")
        counts = _public_object(database["counts"], set(PUBLIC_COUNT_FIELDS), set(PUBLIC_COUNT_FIELDS))
        for name in PUBLIC_COUNT_FIELDS:
            _public_number(counts[name])
        if counts["historical_paid_pointer_users"]:
            reasons.append("rollout_historical_paid_accounts_present")
        if counts["historical_live_mandate_users"]:
            reasons.append("rollout_historical_live_mandates_present")
        if counts["suspect_legacy_billing_rows"]:
            reasons.append("rollout_suspect_legacy_billing_rows_present")
        if counts["historical_team_owners"] or counts["active_seats_inheriting_historical_owners"]:
            reasons.append("rollout_historical_team_access_present")
        sales_mode = _public_enum(report["billing_mode"], PUBLIC_ENUM_FIELDS["billing_mode"])
        mode = _public_enum(report["dodo_mode"], PUBLIC_ENUM_FIELDS["dodo_mode"])
        api_present = _public_bool(report["active_api_key_present"])
        hook_present = _public_bool(report["active_webhook_key_present"])
        if counts["existing_dodo_live_intent_users"] and not (mode == "live" and api_present and hook_present):
            reasons.append("existing_dodo_servicing_unavailable")
        if sales_mode == "disabled" or (sales_mode == "auto" and not api_present and not hook_present):
            sales_state = "safe_disabled"
        elif sales_mode in {"auto", "required"} and mode == "live" and api_present and hook_present:
            sales_state = "configured_live"
            if not allow_configured_live:
                reasons.append("configured_live_requires_operator_acceptance")
            else:
                acceptance = "operator_accepted"
                if report["checkout_configuration_available"] is not True:
                    reasons.append("rollout_configured_live_settings_incomplete")
        else:
            reasons.append("rollout_billing_configuration_unsafe")
        if mode == "invalid" or sales_mode == "invalid":
            reasons.append("rollout_billing_configuration_unsafe")
    except (KeyError, TypeError, ValueError):
        reasons.append("rollout_public_report_invalid")
    return {"safe_to_rollout": not reasons, "sales_state": sales_state,
            "reasons": list(dict.fromkeys(reasons)), "live_sales_acceptance": acceptance}


def main() -> int:
    report, exit_code = collect_report()
    try:
        output = public_report(report)
    except Exception:
        output = {"status": "diagnostic_error", "blockers": ["diagnostics_incomplete"],
                  "database": {"status": "unavailable_or_unsupported"}}
        exit_code = 2
    print(json.dumps(output, sort_keys=True))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
