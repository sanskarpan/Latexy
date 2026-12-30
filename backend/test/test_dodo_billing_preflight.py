"""Redaction and read-only guarantees for operator-run Dodo diagnostics."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, event, text

from scripts import dodo_billing_preflight as preflight


def configuration_report(env):
    return preflight.configuration_report(*preflight.configuration_inputs(env))


def known_revisions():
    # The in-progress parent migration files 0114-0121 land separately; the
    # test validates the final chain entries even before those files are present.
    return preflight.known_revisions() | set(preflight.DODO_MAINLINE_REVISIONS)


def live_environment():
    return {"ENVIRONMENT": "production", "BILLING_MODE": "required", "DODO_MODE": "live",
            "DODO_LIVE_API_KEY": "private-api-sentinel", "DODO_LIVE_WEBHOOK_KEY": "private-webhook-sentinel",
            "DODO_LIVE_PRODUCT_PRO_MONTHLY": "private-product-sentinel", "DATABASE_URL": "postgresql://fixture"}


def current_columns():
    columns = {**{table: set(names) for table, names in preflight.CURRENT_BILLING_COLUMNS.items()},
               "render_artifact_manifests": {"artifact_id"}, "resume_optimization_runs": {"id"}}
    for revision in preflight.CAPABILITY_SCHEMA_COLUMNS.values():
        for table, names in revision.items():
            columns.setdefault(table, set()).update(names)
    for additions in preflight.BILLING_COLUMNS_ADDED_BY_REVISION.values():
        for table, names in additions.items():
            columns.setdefault(table, set()).update(names)
    return columns


def test_public_catalog_matches_current_runtime_defaults():
    from app.core.config import get_plan_config
    report, blockers = configuration_report(live_environment())
    assert blockers == []
    assert set(report["skus"]) == set(preflight.PRODUCT_KEYS)
    for key, sku in report["skus"].items():
        expected = get_plan_config(key)
        assert (sku["price_minor"], sku["currency"], sku["interval"]) == (
            expected["price"], expected["currency"], expected["interval"],
        )
    assert report["skus"]["pro"]["configured"] is True
    assert report["skus"]["weekly"]["configured"] is False
    output = json.dumps(report)
    assert "sentinel" not in output
    assert "not_provider_verified" in output


@pytest.mark.parametrize("mode", ["test", "live", "secret-invalid-mode"])
def test_only_active_mode_credential_presence_is_reported(mode):
    env = live_environment() | {"DODO_MODE": mode}
    report, blockers = configuration_report(env)
    assert report["active_api_key_present"] is (mode == "live")
    assert report["active_webhook_key_present"] is (mode == "live")
    assert "secret-invalid-mode" not in json.dumps(report)
    if mode != "live":
        assert "production_requires_live_mode" in blockers


def test_optional_sku_public_override_never_emits_product_ids():
    env = live_environment() | {"DODO_LIVE_PRODUCT_LIFETIME": "secret-lifetime-id",
                               "LIFETIME_AMOUNT_MINOR": "12500", "BILLING_CURRENCY": "usd"}
    report, _ = configuration_report(env)
    assert report["skus"]["lifetime"] == {"product_id_configured": True, "configured": True,
                                          "price_minor": 12500, "currency": "USD", "interval": "lifetime", "tax_inclusive": True}
    assert "secret-lifetime-id" not in json.dumps(report)


@pytest.mark.parametrize("override", ["invalid-secret-json", '[]', '{"pro":{"price":"secret","currency":"secret","interval":"secret"}}'])
def test_invalid_catalog_is_redacted_and_blocks_readiness(override):
    report, blockers = configuration_report(live_environment() | {"SUBSCRIPTION_PLANS": override})
    assert blockers
    assert "secret" not in json.dumps(report)
    assert not report["skus"]["pro"]["configured"]


def test_environment_precedence_is_allowlisted_without_startup(tmp_path):
    backend = tmp_path / "backend"
    backend.mkdir()
    (tmp_path / ".env").write_text("BILLING_MODE=disabled\nDODO_MODE=test\nUNRELATED_SECRET=never-read-out\n")
    (backend / ".env").write_text("BILLING_MODE=auto\nDODO_MODE=live\n")
    values = preflight.read_environment({"BILLING_MODE": "required", "ANOTHER_SECRET": "hidden"}, backend)
    assert values == {"BILLING_MODE": "required", "DODO_MODE": "live"}


@pytest.mark.parametrize("revision,columns,expected", [
    ("0059", {"users": set(), "subscriptions": set()}, "known_mainline_pre_dodo"),
    ("0061", {"render_artifact_manifests": set(), "resume_optimization_runs": set()}, "known_mainline_pre_dodo"),
    ("0061", {"subscriptions": {"provider", "provider_subscription_id"}, "billing_webhook_events": set(), "payment_refunds": set()},
     "legacy_dodo_0061_requires_bridge_validation"),
    ("0061", current_columns(), "ambiguous_0061_requires_review"),
    ("0067", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0068", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0069_capability_catalog", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0070_plan_catalog", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0071_plan_quotas", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0072_capability_roles", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0073_d14_subfeatures", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0074_redis_authority_freeze", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0075_durable_quota_ledger", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0076_spare_authority_handover", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0077_admin_control_room", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0078_admin_alerts", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0079_tenant_domain_expiry", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0080_queue_snapshots", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0081_compile_latency_dimensions", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0082_signup_funnel_providers", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0083_compile_error_taxonomy", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0084_subscription_history", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0085_gdpr_requests", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0086_trial_attribution", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0087_email_delivery_events", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0088_admin_incidents", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0089_ai_latency_retry", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0090_ats_score_baseline", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0091_dunning_history", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0092_document_complexity", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0100_daily_metrics", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0109_error_alerts", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0111_email_outbound_ledger", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0112_analytics_cohort", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0113_entitlement_matrix", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0114_tenant_branding_updated_at", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0115_pdf_accessibility_status", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0116_release_events", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0117_payment_billing_country", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0118_in_app_surveys", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0119_product_feedback", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0120_feature_voting", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0121_ai_routing_prompt_telemetry", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0122_synthetic_checks", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0123_tenant_benchmark_opt_in", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0124_campaign_cost_reporting", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0125_application_outcome_signals", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0126_legal_cases_and_exports", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0127_cdp_export_propagation", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0128_identity_verifications", current_columns(), "known_mainline_dodo_upgrade_required"),
    ("0129_surface_usage_daily", current_columns(), "current_dodo_head"),
    ("0068", {}, "schema_revision_mismatch_requires_review"),
    ("secret", current_columns(), "unknown_requires_review"),
])
def test_revision_collision_classification(revision, columns, expected):
    assert preflight.classify_schema([revision], columns, known_revisions()) == expected


def test_revision_before_0077_does_not_require_0077_webhook_columns():
    columns = current_columns()
    for column in preflight.BILLING_COLUMNS_ADDED_BY_REVISION["0077_admin_control_room"]["billing_webhook_events"]:
        columns["billing_webhook_events"].remove(column)
    known = known_revisions()
    assert preflight.classify_schema(
        ["0076_spare_authority_handover"], columns, known
    ) == "known_mainline_dodo_upgrade_required"
    assert preflight.classify_schema(
        ["0077_admin_control_room"], columns, known
    ) == "schema_revision_mismatch_requires_review"


def test_revision_before_0078_does_not_require_admin_alerts_table():
    columns = current_columns()
    del columns["admin_alerts"]
    known = known_revisions()
    assert preflight.classify_schema(
        ["0077_admin_control_room"], columns, known
    ) == "known_mainline_dodo_upgrade_required"
    assert preflight.classify_schema(
        ["0078_admin_alerts"], columns, known
    ) == "schema_revision_mismatch_requires_review"


@pytest.mark.parametrize("revision,table", [
    ("0069_capability_catalog", "feature_flags"),
    ("0070_plan_catalog", "plan_catalog"),
    ("0071_plan_quotas", "plan_quota_overrides"),
    ("0072_capability_roles", "role_features"),
    ("0074_redis_authority_freeze", "redis_authority_control"),
    ("0075_durable_quota_ledger", "quota_ledger_accounts"),
    ("0075_durable_quota_ledger", "quota_ledger_reservations"),
])
def test_stamped_capability_revision_requires_its_schema(revision, table):
    columns = current_columns()
    del columns[table]
    assert preflight.classify_schema([revision], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


@pytest.mark.parametrize("revision,table,column", [
    ("0069_capability_catalog", "plan_features", "enabled"),
    ("0070_plan_catalog", "plan_catalog", "purchase_enabled"),
    ("0071_plan_quotas", "plan_quota_revisions", "limit_value"),
    ("0072_capability_roles", "role_features", "feature_key"),
    ("0074_redis_authority_freeze", "redis_authority_control", "generation"),
    ("0075_durable_quota_ledger", "quota_ledger_accounts", "opening_used"),
    ("0075_durable_quota_ledger", "quota_ledger_reservations", "id"),
    ("0075_durable_quota_ledger", "quota_ledger_reservations", "window"),
    ("0075_durable_quota_ledger", "quota_ledger_reservations", "intent_fingerprint"),
    ("0075_durable_quota_ledger", "quota_ledger_reservations", "settled_at"),
])
def test_stamped_capability_revision_rejects_partial_columns(revision, table, column):
    columns = current_columns()
    columns[table].remove(column)
    assert preflight.classify_schema([revision], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


def test_d14_insert_only_revision_reuses_previous_schema_without_new_tables():
    assert preflight.EXPECTED_HEAD == "0129_surface_usage_daily"
    assert preflight.CAPABILITY_SCHEMA_COLUMNS["0073_d14_subfeatures"] == {}
    previous_columns = {
        **{table: set(names) for table, names in preflight.CURRENT_BILLING_COLUMNS.items()},
        "render_artifact_manifests": {"artifact_id"}, "resume_optimization_runs": {"id"},
        **{table: set(names) for revision, tables in preflight.CAPABILITY_SCHEMA_COLUMNS.items()
           if revision not in {"0073_d14_subfeatures", "0074_redis_authority_freeze", "0075_durable_quota_ledger",
                               "0076_spare_authority_handover", "0077_admin_control_room",
                               "0078_admin_alerts", "0084_subscription_history", "0085_gdpr_requests", "0086_trial_attribution", "0087_email_delivery_events", "0088_admin_incidents", "0089_ai_latency_retry", "0090_ats_score_baseline", "0091_dunning_history", "0092_document_complexity", "0093_admin_saved_views", "0094_template_health", "0096_retention_controls", "0097_two_person_approvals", "0099_tenant_domain_health", "0100_daily_metrics", "0101_view_as_user", "0102_admin_user_notes", "0103_abuse_review", "0104_refund_requests", "0106_admin_experiments", "0108_cohort_sync", "0109_error_alerts", "0111_email_outbound_ledger", "0112_analytics_cohort", "0114_tenant_branding_updated_at", "0115_pdf_accessibility_status", "0116_release_events", "0117_payment_billing_country", "0118_in_app_surveys", "0119_product_feedback", "0120_feature_voting", "0121_ai_routing_prompt_telemetry", "0122_synthetic_checks", "0123_tenant_benchmark_opt_in", "0124_campaign_cost_reporting", "0125_application_outcome_signals", "0126_legal_cases_and_exports", "0127_cdp_export_propagation", "0128_identity_verifications", "0129_surface_usage_daily"}
           for table, names in tables.items()},
    }
    previous_tables = {
        "redis_authority_control", "quota_ledger_accounts", "quota_ledger_reservations",
        "admin_audit_log", "admin_refund_requests", "admin_alerts",
        "subscription_history", "gdpr_requests", "gdpr_request_events",
        "gdpr_legal_holds", "trial_attributions", "email_delivery_events",
        "email_recipient_suppressions", "admin_incidents", "admin_daily_metrics",
        "admin_experiments", "admin_experiment_assignments",
        "admin_experiment_exposures", "admin_saved_views", "admin_segments",
        "template_health_checks", "retention_policies", "retention_policy_revisions",
        "retention_runs", "admin_approvals", "tenant_domain_events",
        "admin_view_as_sessions", "admin_user_notes", "admin_user_tags",
        "abuse_review_items", "feature_cohorts", "feature_cohort_members",
        "feature_cohort_flag_mappings", "admin_error_groups",
        "email_outbound_messages",
        "deployment_events", "survey_definitions", "survey_responses",
        "survey_dismissals", "product_feedback", "feature_requests",
        "feature_request_votes", "synthetic_check_results",
        "tenant_benchmark_opt_ins",
        "campaign_costs",
        "legal_cases",
        "legal_case_exports",
        "identity_verifications",
        "surface_usage_daily",
    }
    expected_columns = current_columns()
    expected_columns["gdpr_legal_holds"].difference_update(
        preflight.CAPABILITY_SCHEMA_COLUMNS["0126_legal_cases_and_exports"]["gdpr_legal_holds"]
    )
    expected_columns["users"].discard("is_test_account")
    expected_columns["users"].difference_update(
        preflight.BILLING_COLUMNS_ADDED_BY_REVISION["0113_entitlement_matrix"]["users"]
    )
    expected_columns["tenants"].difference_update(
        preflight.CAPABILITY_SCHEMA_COLUMNS["0114_tenant_branding_updated_at"]["tenants"]
    )
    expected_columns["compilations"].difference_update(
        preflight.CAPABILITY_SCHEMA_COLUMNS["0115_pdf_accessibility_status"]["compilations"]
    )
    expected_columns.pop("tenants", None)
    expected_columns.pop("compilations", None)
    expected_columns.pop("usage_analytics", None)
    expected_columns.pop("email_outbound_messages", None)
    expected_columns.pop("synthetic_check_results", None)
    expected_columns.pop("tenant_benchmark_opt_ins", None)
    expected_columns.pop("employer_integrations", None)
    expected_columns.pop("application_outcome_events", None)
    expected_columns.pop("application_candidate_signals", None)
    expected_columns.pop("application_submissions", None)
    expected_columns.pop("legal_cases", None)
    expected_columns.pop("legal_case_exports", None)
    expected_columns.pop("posthog_propagation_jobs", None)
    expected_columns.pop("identity_verifications", None)
    expected_columns.pop("surface_usage_daily", None)
    expected_columns.pop("campaign_costs", None)
    expected_columns.pop("resume_optimization_stages", None)
    assert previous_columns == {table: names for table, names in expected_columns.items()
                                if table not in previous_tables}
    known = known_revisions()
    assert preflight.classify_schema(["0072_capability_roles"], previous_columns, known) == "known_mainline_dodo_upgrade_required"
    assert preflight.classify_schema(["0073_d14_subfeatures"], previous_columns, known) == "known_mainline_dodo_upgrade_required"
    assert preflight.classify_schema(["0074_redis_authority_freeze"], previous_columns, known) == "schema_revision_mismatch_requires_review"
    assert preflight.classify_schema(["0075_durable_quota_ledger"], previous_columns, known) == "schema_revision_mismatch_requires_review"
    assert preflight.classify_schema(["0076_spare_authority_handover"], previous_columns, known) == "schema_revision_mismatch_requires_review"
    assert preflight.classify_schema(["0077_admin_control_room"], previous_columns, known) == "schema_revision_mismatch_requires_review"
    assert preflight.classify_schema(["0078_admin_alerts"], previous_columns, known) == "schema_revision_mismatch_requires_review"
    # No revision aliases, unknown stamps or multiple heads become accepted.
    assert preflight.classify_schema(["0073_d14_child_controls"], previous_columns, known) == "unknown_requires_review"
    assert preflight.classify_schema(["0072_capability_roles", "0073_d14_subfeatures"], previous_columns, known) == "unknown_requires_review"


def test_future_revision_is_not_implicitly_approved_by_known_files():
    future = "0083_unreviewed"
    known = known_revisions() | {future}
    assert preflight.classify_schema([future], current_columns(), known) == "schema_revision_mismatch_requires_review"
    assert {"redis_authority_control", "quota_ledger_accounts", "quota_ledger_reservations"} <= set(preflight.TABLES)


@pytest.mark.parametrize("table,column", [
    (table, column) for tables in preflight.CAPABILITY_SCHEMA_COLUMNS.values()
    for table, columns in tables.items() for column in sorted(columns)
])
def test_current_head_requires_every_prior_capability_column(table, column):
    columns = current_columns()
    columns[table].remove(column)
    assert preflight.classify_schema([preflight.EXPECTED_HEAD], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


@pytest.mark.parametrize("table", [
    table for tables in preflight.CAPABILITY_SCHEMA_COLUMNS.values() for table in tables
])
def test_current_head_requires_every_prior_capability_table(table):
    columns = current_columns()
    del columns[table]
    assert preflight.classify_schema([preflight.EXPECTED_HEAD], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


def fake_engine(columns=None, revision=preflight.EXPECTED_HEAD, historical=0):
    columns = current_columns() if columns is None else columns
    connection = MagicMock()
    transaction = connection.begin.return_value
    captured = []

    def execute(statement, params=None):
        sql = str(statement)
        captured.append(sql)
        if "information_schema.columns" in sql:
            return [(table, column) for table, names in columns.items() for column in names]
        if "historical_paid_pointer_users" in sql:
            return SimpleNamespace(mappings=lambda: SimpleNamespace(one=lambda: {
                "paid_pointer_users": historical, "historical_paid_pointer_users": historical,
                "historical_team_owners": 0,
            }))
        return None

    connection.execute.side_effect = execute
    connection.scalar.side_effect = lambda statement, *_args: "on" if "transaction_read_only" in str(statement) else 0
    connection.scalars.return_value = [revision]
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = connection
    return engine, connection, transaction, captured


def test_database_transaction_is_read_only_rolled_back_and_aggregated():
    engine, connection, transaction, captured = fake_engine()
    factory = MagicMock(return_value=engine)
    report = preflight.database_report(
        "postgresql+asyncpg://user:secret@db.example.test/database"
        "?sslmode=require&options=-c%20endpoint%3Dep-fixture",
        engine_factory=factory,
    )
    assert captured[:3] == [
        "SET TRANSACTION READ ONLY",
        "SET LOCAL statement_timeout = '10s'",
        "SET LOCAL lock_timeout = '2s'",
    ]
    assert factory.call_args.kwargs["hide_parameters"] is True
    assert factory.call_args.kwargs["connect_args"] == {"connect_timeout": 5}
    assert factory.call_args.kwargs["isolation_level"] == "REPEATABLE READ"
    assert factory.call_args.kwargs["execution_options"] == {"postgresql_readonly": True}
    routed_url = factory.call_args.args[0]
    assert routed_url.drivername == "postgresql+psycopg2"
    assert routed_url.host == "db.example.test"
    assert routed_url.query == {"sslmode": "require", "options": "-c endpoint=ep-fixture"}
    transaction.rollback.assert_called_once()
    transaction.commit.assert_not_called()
    engine.dispose.assert_called_once()
    assert report["status"] == "read_only_complete"
    assert all("SELECT *" not in sql for sql in captured)
    assert "secret" not in json.dumps(report)


def test_pre_migration_schema_uses_legacy_columns_without_provider_assumptions():
    columns = current_columns()
    columns["subscriptions"] = {"id", "user_id", "status", "razorpay_subscription_id"}
    columns.pop("billing_webhook_events")
    columns.pop("payment_refunds")
    columns.pop("payments")
    engine, _, _, captured = fake_engine(columns, "0064", historical=3)
    report = preflight.database_report("postgresql://fixture", engine_factory=lambda *_a, **_k: engine)
    query = next(sql for sql in captured if "historical_paid_pointer_users" in sql)
    assert "s.provider =" not in query
    assert "s.provider_subscription_id" not in query
    assert "s.razorpay_subscription_id = u.subscription_id" in query
    assert "^(sub_|order_)" in query
    assert report["counts"]["historical_paid_pointer_users"] == 3


@pytest.mark.parametrize("historical,expected_exit", [(0, 0), (2, 1)])
def test_report_exit_code_distinguishes_readiness_and_cutover_blockers(monkeypatch, historical, expected_exit):
    monkeypatch.setattr(preflight, "read_environment", lambda *_: live_environment())
    engine, _, _, _ = fake_engine(historical=historical)
    report, exit_code = preflight.collect_report(engine_factory=lambda *_a, **_k: engine)
    assert exit_code == expected_exit
    assert report["status"] == ("ready" if not historical else "blocked")
    assert "sentinel" not in json.dumps(report)


def test_driver_failures_never_emit_exception_text_and_always_roll_back(monkeypatch):
    monkeypatch.setattr(preflight, "read_environment", lambda *_: live_environment())
    engine, connection, transaction, _ = fake_engine()
    connection.execute.side_effect = RuntimeError("password=secret-user-data")
    report, code = preflight.collect_report(engine_factory=lambda *_a, **_k: engine)
    assert code == 2
    assert "secret-user-data" not in json.dumps(report)
    assert "RuntimeError" not in json.dumps(report)
    transaction.rollback.assert_called_once()
    engine.dispose.assert_called_once()


def test_cli_survives_settings_startup_errors_without_emitting_secrets():
    env = {key: value for key, value in os.environ.items() if key not in preflight.ENV_KEYS}
    env.update(live_environment(), DATABASE_URL="unsupported://secret-database-password", SKIP_ENV_VALIDATION="false",
               JWT_SECRET_KEY="", API_KEY_ENCRYPTION_KEY="")
    result = subprocess.run([sys.executable, str(preflight.BACKEND_ROOT / "scripts/dodo_billing_preflight.py")],
                            env=env, capture_output=True, text=True, check=False)
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["dodo_mode"] == "live"
    assert report["active_api_key_present"] is True
    assert "sentinel" not in result.stdout + result.stderr
    assert "secret-database-password" not in result.stdout + result.stderr
    assert not result.stderr


@pytest.mark.asyncio
async def test_real_postgres_read_only_report_contains_only_aggregate_counts(db_session):
    uid, sid = str(uuid.uuid4()), str(uuid.uuid4())
    await db_session.execute(text("""INSERT INTO users(id,email,name,email_verified,subscription_plan,subscription_status,subscription_id,trial_used)
        VALUES(:id,:email,'Preflight privacy',true,'team','active',:sid,false)"""),
        {"id": uid, "email": f"test_{uid}@example.com", "sid": sid})
    await db_session.execute(text("""INSERT INTO subscriptions(id,user_id,provider,provider_subscription_id,plan_id,status)
        VALUES(:id,:uid,'razorpay',:pid,'team','active')"""),
        {"id": sid, "uid": uid, "pid": f"sub_{uid}"})
    await db_session.commit()
    before = (await db_session.execute(text("""SELECT u.subscription_plan,u.subscription_id,s.status,s.provider
        FROM users u JOIN subscriptions s ON s.user_id=u.id WHERE u.id=:uid AND s.id=:sid"""),
        {"uid": uid, "sid": sid})).one()
    await db_session.rollback()
    statements = []
    transaction_settings_seen = []

    def factory(*args, **kwargs):
        engine = create_engine(*args, **kwargs)

        @event.listens_for(engine, "before_cursor_execute")
        def record(_connection, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement)
            if statement.lstrip().upper().startswith("SELECT"):
                transaction_settings_seen.append((
                    _connection.exec_driver_sql("SHOW transaction_read_only").scalar_one(),
                    _connection.exec_driver_sql("SHOW transaction_isolation").scalar_one(),
                    _connection.exec_driver_sql("SHOW statement_timeout").scalar_one(),
                    _connection.exec_driver_sql("SHOW lock_timeout").scalar_one(),
                ))
        return engine

    report = preflight.database_report(os.environ["DATABASE_URL"], engine_factory=factory)
    assert transaction_settings_seen
    assert all(value == ("on", "repeatable read", "10s", "2s") for value in transaction_settings_seen)
    assert report["schema_classification"] == "current_dodo_head"
    assert report["counts"]["historical_paid_pointer_users"] >= 1
    assert report["counts"]["historical_team_owners"] >= 1
    assert all(not sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE", "ALTER", "CREATE", "DROP")) for sql in statements)
    assert uid not in json.dumps(report) and sid not in json.dumps(report)
    after = (await db_session.execute(text("""SELECT u.subscription_plan,u.subscription_id,s.status,s.provider
        FROM users u JOIN subscriptions s ON s.user_id=u.id WHERE u.id=:uid AND s.id=:sid"""),
        {"uid": uid, "sid": sid})).one()
    await db_session.rollback()
    assert tuple(after) == tuple(before)


@pytest.mark.parametrize("billing,mode,api,webhook,startup_valid,checkout_available", [
    ("disabled", "test", False, False, True, False),
    ("disabled", "test", True, False, True, False),
    ("disabled", "test", True, True, True, False),
    ("auto", "test", False, False, True, False),
    ("auto", "live", False, False, True, False),
    ("auto", "live", True, False, False, False),
    ("required", "live", False, False, False, False),
    ("required", "test", True, True, False, False),
    ("required", "live", True, True, True, True),
])
def test_billing_startup_and_sales_availability_are_distinct(billing, mode, api, webhook, startup_valid, checkout_available):
    env = {"ENVIRONMENT": "production", "BILLING_MODE": billing, "DODO_MODE": mode,
           "SKIP_ENV_VALIDATION": "true", f"DODO_{mode.upper()}_PRODUCT_PRO_MONTHLY": "private-product"}
    if api:
        env[f"DODO_{mode.upper()}_API_KEY"] = "private-api"
    if webhook:
        env[f"DODO_{mode.upper()}_WEBHOOK_KEY"] = "private-webhook"
    report, _ = configuration_report(env)
    assert report["startup_configuration_valid"] is startup_valid
    assert report["checkout_configuration_available"] is checkout_available
    assert report["skip_env_validation"] is True
    assert report["startup_validation_scope"] == "strict_billing_rules_only_without_skip_bypass"


def test_unknown_environment_and_tax_expectations_are_redacted():
    env = live_environment() | {"ENVIRONMENT": "private-env-sentinel", "DEPLOY_TARGET": "private-target-sentinel",
                               "SUBSCRIPTION_PLANS": json.dumps({"pro": {
                                   "price": 100, "currency": "INR", "interval": "month", "tax_inclusive": "private-tax-sentinel",
                               }})}
    report, blockers = configuration_report(env)
    assert report["environment"] == "invalid" and report["deploy_target"] == "invalid"
    assert report["skus"]["pro"]["tax_inclusive"] is None
    assert "invalid_configured_sku_expectations" in blockers
    assert "sentinel" not in json.dumps(report)


def test_disposable_pre_dodo_database_reports_history_without_changing_it():
    """Fixture setup/cleanup writes only a new disposable test DB; preflight does not."""
    from sqlalchemy.engine import make_url

    source_url = make_url(os.environ["DATABASE_URL"]).set(drivername="postgresql+psycopg2")
    assert source_url.database.endswith("_test")
    name = f"latexy_preflight_{uuid.uuid4().hex}_test"
    admin = create_engine(source_url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    fixture = None
    created = False
    try:
        with admin.connect() as connection:
            connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
            created = True
        fixture_url = source_url.set(database=name)
        fixture = create_engine(fixture_url, hide_parameters=True)
        with fixture.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE alembic_version(version_num varchar(32))")
            connection.exec_driver_sql("INSERT INTO alembic_version VALUES ('0064')")
            connection.exec_driver_sql("CREATE TABLE users(id text,subscription_plan text,subscription_id text)")
            connection.exec_driver_sql("CREATE TABLE subscriptions(id text,user_id text,razorpay_subscription_id text,status text)")
            connection.exec_driver_sql("CREATE TABLE team_seats(owner_user_id text,member_user_id text,status text)")
            connection.exec_driver_sql("CREATE TABLE render_artifact_manifests(id text)")
            connection.exec_driver_sql("CREATE TABLE resume_optimization_runs(id text)")
            connection.exec_driver_sql("""INSERT INTO users VALUES
                ('owner','team','sub_fixture'),('member','team_member',NULL),
                ('pro','pro','local-fixture-id'),('orphan','lifetime','order_fixture')""")
            connection.exec_driver_sql("""INSERT INTO subscriptions VALUES
                ('team-local','owner','sub_fixture','active'),('local-fixture-id','pro','sub_other','cancelled'),
                ('orphan-local','not-pointed-at','sub_unresolved','authenticated')""")
            connection.exec_driver_sql("INSERT INTO team_seats VALUES ('owner','member','active')")
        with fixture.connect() as connection:
            before = {table: connection.exec_driver_sql(f"SELECT * FROM {table}").all()
                      for table in ("users", "subscriptions", "team_seats", "alembic_version")}
        report = preflight.database_report(fixture_url.render_as_string(hide_password=False))
        assert report["schema_classification"] == "known_mainline_pre_dodo"
        assert report["alembic_revisions"] == ["0064"]
        assert report["counts"] == {"paid_pointer_users": 3, "historical_paid_pointer_users": 3,
                                    "historical_team_owners": 1, "active_seats_inheriting_historical_owners": 1,
                                    "historical_live_mandate_users": 2, "existing_dodo_live_intent_users": 0,
                                    "suspect_legacy_billing_rows": 0}
        with fixture.connect() as connection:
            after = {table: connection.exec_driver_sql(f"SELECT * FROM {table}").all()
                     for table in before}
        assert before == after
        assert "sub_fixture" not in json.dumps(report)
        assert "local-fixture-id" not in json.dumps(report)
    finally:
        if fixture is not None:
            fixture.dispose()
        if created:
            with admin.connect() as connection:
                connection.exec_driver_sql(f'DROP DATABASE "{name}" WITH (FORCE)')
        admin.dispose()


@pytest.mark.parametrize("table,column", [
    (table, column) for table, columns in preflight.CURRENT_BILLING_COLUMNS.items() for column in sorted(columns)
])
def test_current_revision_with_missing_billing_column_is_not_ready(table, column):
    columns = current_columns()
    columns[table].remove(column)
    assert preflight.classify_schema([preflight.EXPECTED_HEAD], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


@pytest.mark.parametrize("table", list(preflight.CURRENT_BILLING_COLUMNS))
def test_current_revision_with_missing_billing_table_is_not_ready(table):
    columns = current_columns()
    del columns[table]
    assert preflight.classify_schema([preflight.EXPECTED_HEAD], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


@pytest.mark.parametrize("revision", ["0059", "0060", "0061", "0064"])
def test_pre_dodo_revision_with_partial_provider_columns_requires_review(revision):
    columns = {"subscriptions": {"provider"}, "resume_optimization_runs": {"id"}, "render_artifact_manifests": {"id"}}
    assert "requires_review" in preflight.classify_schema([revision], columns, known_revisions())


@pytest.mark.parametrize("revision", ["0060", "0061", "0062", "0063", "0064"])
def test_pre_dodo_revision_requires_its_engine_markers(revision):
    assert "requires_review" in preflight.classify_schema([revision], {}, known_revisions())


def test_unpointed_historical_mandates_block_readiness(monkeypatch):
    monkeypatch.setattr(preflight, "read_environment", lambda *_: live_environment())
    engine, connection, _, _ = fake_engine()
    connection.scalar.side_effect = lambda statement, *_args: (
        "on" if "transaction_read_only" in str(statement) else 1 if "COUNT(DISTINCT s.user_id)" in str(statement) else 0
    )
    report, code = preflight.collect_report(engine_factory=lambda *_a, **_k: engine)
    assert code == 1
    assert report["database"]["counts"]["historical_paid_pointer_users"] == 0
    assert report["database"]["counts"]["historical_live_mandate_users"] == 1
    assert "historical_live_mandates_require_cutover_review" in report["blockers"]


def test_suspect_legacy_billing_rows_block_rollout_without_exposing_ids(monkeypatch):
    monkeypatch.setattr(preflight, "read_environment", lambda *_: live_environment())
    engine, connection, _, _ = fake_engine()
    connection.scalar.side_effect = lambda statement, *_args: (
        "on" if "transaction_read_only" in str(statement)
        else 2 if "IS DISTINCT FROM razorpay_subscription_id" in str(statement)
        else 0
    )
    report, code = preflight.collect_report(engine_factory=lambda *_a, **_k: engine)
    assert code == 1
    assert report["database"]["counts"]["suspect_legacy_billing_rows"] == 2
    assert "suspect_legacy_billing_rows_require_review" in report["blockers"]
    assert "rollout_suspect_legacy_billing_rows_present" in preflight.rollout_assessment(report)["reasons"]
    assert "razorpay_subscription_id" not in json.dumps(preflight.public_report(report))


@pytest.mark.parametrize("key", ["WEEKLY_AMOUNT_MINOR", "LIFETIME_AMOUNT_MINOR"])
@pytest.mark.parametrize("value", ["secret-invalid-amount", "-1"])
@pytest.mark.parametrize("billing", ["required", "disabled"])
def test_optional_amounts_must_pass_startup_validation_even_when_unmapped(key, value, billing):
    report, blockers = configuration_report(live_environment() | {key: value, "BILLING_MODE": billing})
    assert not report["startup_configuration_valid"]
    assert not report["checkout_configuration_available"]
    assert "invalid_optional_sku_amount" in report["startup_configuration_reasons"]
    assert "invalid_optional_sku_amount" in blockers
    assert "secret-invalid-amount" not in json.dumps(report)


@pytest.mark.parametrize("catalog", ["bad-secret-json", "[]", '"secret-string"'])
def test_invalid_catalog_shape_is_a_startup_blocker_even_when_sales_disabled(catalog):
    report, _ = configuration_report(live_environment() | {"SUBSCRIPTION_PLANS": catalog, "BILLING_MODE": "disabled"})
    assert not report["startup_configuration_valid"]
    assert "invalid_local_catalog" in report["startup_configuration_reasons"]
    assert "secret" not in json.dumps(report)


def test_optional_integer_parsing_matches_pydantic_runtime():
    report, _ = configuration_report(live_environment() | {"WEEKLY_AMOUNT_MINOR": "123.0"})
    assert report["startup_configuration_valid"]
    assert report["skus"]["weekly"]["price_minor"] == 123


def complete_public_report():
    report, blockers = configuration_report(live_environment())
    report.update(status="ready", blockers=blockers, database={
        "status": "read_only_complete", "alembic_revisions": [preflight.EXPECTED_HEAD],
        "schema_classification": "current_dodo_head", "counts": dict.fromkeys(preflight.PUBLIC_COUNT_FIELDS, 0),
    })
    return report


def test_public_configuration_inputs_exclude_all_raw_credentials_and_identifiers():
    public_values, presence = preflight.configuration_inputs(live_environment())
    assert set(public_values) <= preflight.PUBLIC_ENV_KEYS
    assert "DATABASE_URL" not in public_values
    assert "sentinel" not in json.dumps(public_values)
    assert presence["api"] is True and presence["webhook"] is True
    assert presence["products"]["pro"] is True
    assert "sentinel" not in json.dumps(presence)


def test_public_enums_return_canonical_constants_instead_of_input_objects():
    literal = "required"
    original = "".join(("re", "quired"))
    assert original is not literal
    assert preflight.canonical_choice(original, ("auto", literal, "disabled")) is literal
    assert preflight.canonical_choice("sensitive-mode-sentinel", ("auto", literal, "disabled")) == "invalid"


def test_public_report_rebuilds_an_independent_known_schema():
    source = complete_public_report()
    result = preflight.public_report(source)
    assert result == source
    assert result is not source
    assert result["skus"] is not source["skus"]
    assert result["database"] is not source["database"]
    source["skus"]["pro"]["currency"] = "modified-after-validation"
    assert result["skus"]["pro"]["currency"] == "INR"


@pytest.mark.parametrize("malformed", [
    "unexpected_field", "nested_identifier", "key_presence_string", "mode_string", "reason_string",
    "count_string", "count_bool", "price_string", "currency_long", "interval_string", "tax_string", "sku_unknown",
    "revision_unknown", "status_unknown", "missing_field",
])
def test_public_stdout_boundary_rejects_invalid_report_without_echoing_any_value(monkeypatch, capsys, malformed):
    report = complete_public_report()
    sentinel = "do-not-log-this-private-sentinel"
    if malformed == "unexpected_field":
        report["unexpected"] = sentinel
    elif malformed == "nested_identifier":
        report["skus"]["pro"]["customer_id"] = sentinel
    elif malformed == "key_presence_string":
        report["active_api_key_present"] = sentinel
    elif malformed == "mode_string":
        report["billing_mode"] = sentinel
    elif malformed == "reason_string":
        report["blockers"] = [sentinel]
    elif malformed in {"count_string", "count_bool"}:
        report["database"]["counts"]["paid_pointer_users"] = sentinel if malformed == "count_string" else True
    elif malformed == "price_string":
        report["skus"]["pro"]["price_minor"] = sentinel
    elif malformed == "currency_long":
        report["skus"]["pro"]["currency"] = sentinel
    elif malformed == "interval_string":
        report["skus"]["pro"]["interval"] = sentinel
    elif malformed == "tax_string":
        report["skus"]["pro"]["tax_inclusive"] = sentinel
    elif malformed == "sku_unknown":
        report["skus"][sentinel] = {}
    elif malformed == "revision_unknown":
        report["database"]["alembic_revisions"] = [sentinel]
    elif malformed == "status_unknown":
        report["status"] = sentinel
    else:
        del report["production_like"]
    monkeypatch.setattr(preflight, "collect_report", lambda: (report, 0))
    assert preflight.main() == 2
    output = capsys.readouterr()
    assert sentinel not in output.out + output.err
    assert not output.err
    assert json.loads(output.out) == {"status": "diagnostic_error", "blockers": ["diagnostics_incomplete"],
                                     "database": {"status": "unavailable_or_unsupported"}}


def test_unknown_public_currency_requires_review_without_altering_runtime_settings():
    report = complete_public_report()
    report["skus"]["pro"]["currency"] = "XYZ"
    with pytest.raises(ValueError, match="Invalid public diagnostic report"):
        preflight.public_report(report)
    env = live_environment() | {"BILLING_CURRENCY": "XYZ"}
    result, blockers = configuration_report(env)
    assert "invalid_local_currency_expectation" in blockers
    assert not result["checkout_configuration_available"]
    assert result["startup_configuration_valid"]  # Runtime Settings still accepts a string.
    assert env["BILLING_CURRENCY"] == "XYZ"


@pytest.mark.parametrize("code", preflight.ISO4217_CURRENT_CODES)
def test_complete_iso_currency_snapshot_emits_canonical_public_values(code):
    env = live_environment() | {"BILLING_CURRENCY": code, "LIFETIME_AMOUNT_MINOR": "100",
                               "DODO_LIVE_PRODUCT_LIFETIME": "private-product"}
    report, blockers = configuration_report(env)
    assert not blockers
    assert report["skus"]["lifetime"]["currency"] == code
    complete = complete_public_report()
    complete["skus"]["lifetime"] = report["skus"]["lifetime"]
    assert preflight.public_report(complete)["skus"]["lifetime"]["currency"] == code


def test_iso_snapshot_has_178_unique_current_codes_and_source_provenance():
    assert len(preflight.ISO4217_CURRENT_CODES) == len(set(preflight.ISO4217_CURRENT_CODES)) == 178
    assert {"INR", "USD", "EUR", "XAD", "XCG", "ZWG"} <= set(preflight.ISO4217_CURRENT_CODES)
    assert "2026-09-17" in (preflight.BACKEND_ROOT / "scripts/dodo_billing_preflight.py").read_text()


def rollout_report(*, sales_mode="disabled", mode="test", api=False, webhook=False, revision="0064",
                   schema="known_mainline_pre_dodo"):
    env = {"ENVIRONMENT": "production", "DEPLOY_TARGET": "modal", "BILLING_MODE": sales_mode, "DODO_MODE": mode}
    if api:
        env[f"DODO_{mode.upper()}_API_KEY"] = "synthetic-api"
    if webhook:
        env[f"DODO_{mode.upper()}_WEBHOOK_KEY"] = "synthetic-webhook"
    if api and webhook:
        env[f"DODO_{mode.upper()}_PRODUCT_PRO_MONTHLY"] = "synthetic-product"
    report, blockers = configuration_report(env)
    report.update(status="blocked" if blockers else "ready", blockers=blockers, database={
        "status": "read_only_complete", "alembic_revisions": [revision], "schema_classification": schema,
        "counts": dict.fromkeys(preflight.PUBLIC_COUNT_FIELDS, 0),
    })
    return report


@pytest.mark.parametrize("sales_mode,mode,api,hook", [
    ("disabled", "test", False, False), ("disabled", "test", True, True),
    ("disabled", "test", True, False), ("disabled", "live", True, True),
    ("auto", "test", False, False), ("auto", "live", False, False),
])
def test_rollout_allows_explicitly_safe_disabled_sales(sales_mode, mode, api, hook):
    report = rollout_report(sales_mode=sales_mode, mode=mode, api=api, webhook=hook)
    assert not report["checkout_configuration_available"]
    result = preflight.rollout_assessment(report)
    assert result == {"safe_to_rollout": True, "sales_state": "safe_disabled", "reasons": [],
                      "live_sales_acceptance": "unverified"}


@pytest.mark.parametrize("revision,schema", [
    ("0059", "known_mainline_pre_dodo"), ("0061", "known_mainline_pre_dodo"),
    ("0064", "known_mainline_pre_dodo"), ("0065", "known_mainline_dodo_upgrade_required"),
    ("0066", "known_mainline_dodo_upgrade_required"), ("0067", "known_mainline_dodo_upgrade_required"),
    ("0068", "known_mainline_dodo_upgrade_required"),
    ("0069_capability_catalog", "known_mainline_dodo_upgrade_required"),
    ("0070_plan_catalog", "known_mainline_dodo_upgrade_required"),
    ("0071_plan_quotas", "known_mainline_dodo_upgrade_required"),
    ("0072_capability_roles", "known_mainline_dodo_upgrade_required"),
    ("0073_d14_subfeatures", "known_mainline_dodo_upgrade_required"),
    ("0074_redis_authority_freeze", "known_mainline_dodo_upgrade_required"),
    ("0075_durable_quota_ledger", "known_mainline_dodo_upgrade_required"),
    ("0076_spare_authority_handover", "known_mainline_dodo_upgrade_required"),
    ("0077_admin_control_room", "known_mainline_dodo_upgrade_required"),
    ("0078_admin_alerts", "known_mainline_dodo_upgrade_required"),
    ("0079_tenant_domain_expiry", "known_mainline_dodo_upgrade_required"),
    ("0080_queue_snapshots", "known_mainline_dodo_upgrade_required"),
    ("0081_compile_latency_dimensions", "known_mainline_dodo_upgrade_required"),
    ("0082_signup_funnel_providers", "known_mainline_dodo_upgrade_required"),
    ("0083_compile_error_taxonomy", "known_mainline_dodo_upgrade_required"),
    ("0084_subscription_history", "known_mainline_dodo_upgrade_required"),
    ("0085_gdpr_requests", "known_mainline_dodo_upgrade_required"),
    ("0086_trial_attribution", "known_mainline_dodo_upgrade_required"),
    ("0087_email_delivery_events", "known_mainline_dodo_upgrade_required"),
    ("0089_ai_latency_retry", "known_mainline_dodo_upgrade_required"),
    ("0090_ats_score_baseline", "known_mainline_dodo_upgrade_required"),
    ("0092_document_complexity", "known_mainline_dodo_upgrade_required"),
    ("0100_daily_metrics", "known_mainline_dodo_upgrade_required"),
    ("0109_error_alerts", "known_mainline_dodo_upgrade_required"),
    ("0111_email_outbound_ledger", "known_mainline_dodo_upgrade_required"),
    ("0112_analytics_cohort", "known_mainline_dodo_upgrade_required"),
    ("0113_entitlement_matrix", "known_mainline_dodo_upgrade_required"),
    ("0114_tenant_branding_updated_at", "known_mainline_dodo_upgrade_required"),
    ("0115_pdf_accessibility_status", "known_mainline_dodo_upgrade_required"),
    ("0116_release_events", "known_mainline_dodo_upgrade_required"),
    ("0117_payment_billing_country", "known_mainline_dodo_upgrade_required"),
    ("0118_in_app_surveys", "known_mainline_dodo_upgrade_required"),
    ("0119_product_feedback", "known_mainline_dodo_upgrade_required"),
    ("0120_feature_voting", "known_mainline_dodo_upgrade_required"),
    ("0121_ai_routing_prompt_telemetry", "known_mainline_dodo_upgrade_required"),
    ("0122_synthetic_checks", "known_mainline_dodo_upgrade_required"),
    ("0123_tenant_benchmark_opt_in", "known_mainline_dodo_upgrade_required"),
    ("0124_campaign_cost_reporting", "known_mainline_dodo_upgrade_required"),
    ("0125_application_outcome_signals", "known_mainline_dodo_upgrade_required"),
    ("0126_legal_cases_and_exports", "known_mainline_dodo_upgrade_required"),
    ("0127_cdp_export_propagation", "known_mainline_dodo_upgrade_required"),
    ("0128_identity_verifications", "known_mainline_dodo_upgrade_required"),
    ("0129_surface_usage_daily", "current_dodo_head"),
])
def test_rollout_allows_recognized_ordinary_mainline_migration_paths(revision, schema):
    assert preflight.rollout_assessment(rollout_report(revision=revision, schema=schema))["safe_to_rollout"]


@pytest.mark.parametrize("revision,schema", [
    ("0072_capability_roles", "current_dodo_head"),
    ("0080_queue_snapshots", "current_dodo_head"),
    ("0092_document_complexity", "current_dodo_head"),
    ("0113_entitlement_matrix", "current_dodo_head"),
    ("0124_campaign_cost_reporting", "current_dodo_head"),
    ("0129_surface_usage_daily", "known_mainline_dodo_upgrade_required"),
    ("0073_d14_subfeatures", "current_dodo_head"),
])
def test_rollout_rejects_head_revision_classification_mismatch(revision, schema):
    result = preflight.rollout_assessment(rollout_report(revision=revision, schema=schema))
    assert not result["safe_to_rollout"]
    assert "rollout_database_revision_unverified" in result["reasons"]


@pytest.mark.parametrize("schema", [
    "ambiguous_0061_requires_review", "legacy_dodo_0061_requires_bridge_validation",
    "unknown_requires_review", "schema_revision_mismatch_requires_review",
])
def test_rollout_never_bypasses_ambiguous_or_legacy_schema(schema):
    result = preflight.rollout_assessment(rollout_report(revision="0061", schema=schema), allow_configured_live=True)
    assert not result["safe_to_rollout"]
    assert "rollout_database_schema_requires_review" in result["reasons"]


@pytest.mark.parametrize("revisions", [[], ["0064", "0065"], ["unrecognized"]])
def test_rollout_rejects_missing_multihead_and_unrecognized_revision(revisions):
    report = rollout_report()
    report["database"]["alembic_revisions"] = revisions
    assert not preflight.rollout_assessment(report)["safe_to_rollout"]


@pytest.mark.parametrize("field", [
    "historical_paid_pointer_users", "historical_live_mandate_users", "historical_team_owners",
    "active_seats_inheriting_historical_owners", "suspect_legacy_billing_rows",
])
def test_rollout_blocks_each_historical_access_risk_even_with_operator_acceptance(field):
    report = rollout_report(sales_mode="required", mode="live", api=True, webhook=True)
    report["database"]["counts"][field] = 1
    assert not preflight.rollout_assessment(report, allow_configured_live=True)["safe_to_rollout"]


def test_current_dodo_paid_owners_are_not_misclassified_as_historical_risk():
    report = rollout_report(revision=preflight.EXPECTED_HEAD, schema="current_dodo_head")
    report["database"]["counts"]["paid_pointer_users"] = 10
    assert preflight.rollout_assessment(report)["safe_to_rollout"]


@pytest.mark.parametrize("field,value", [
    ("environment", "development"), ("environment", "invalid"), ("production_like", False),
    ("deploy_target", "local"), ("deploy_target", "invalid"), ("startup_configuration_valid", False),
    ("startup_configuration_reasons", ["invalid_optional_sku_amount"]),
])
def test_rollout_requires_strict_startup_and_main_environment_context(field, value):
    report = rollout_report()
    report[field] = value
    assert not preflight.rollout_assessment(report, allow_configured_live=True)["safe_to_rollout"]


@pytest.mark.parametrize("sales_mode,mode,api,hook", [
    ("required", "live", False, False), ("auto", "live", True, False),
    ("required", "test", True, True), ("auto", "test", True, True),
])
def test_rollout_rejects_actual_startup_failure_modes(sales_mode, mode, api, hook):
    report = rollout_report(sales_mode=sales_mode, mode=mode, api=api, webhook=hook)
    assert not preflight.rollout_assessment(report, allow_configured_live=True)["safe_to_rollout"]


def test_configured_live_requires_explicit_operator_acceptance_not_sales_readiness_alone():
    report = rollout_report(sales_mode="required", mode="live", api=True, webhook=True)
    assert report["checkout_configuration_available"]
    held = preflight.rollout_assessment(report)
    assert not held["safe_to_rollout"]
    assert held["reasons"] == ["configured_live_requires_operator_acceptance"]
    assert held["live_sales_acceptance"] == "unverified"
    accepted = preflight.rollout_assessment(report, allow_configured_live=True)
    assert accepted == {"safe_to_rollout": True, "sales_state": "configured_live", "reasons": [],
                        "live_sales_acceptance": "operator_accepted"}
    report["checkout_configuration_available"] = False
    assert not preflight.rollout_assessment(report, allow_configured_live=True)["safe_to_rollout"]


def test_rollout_assessment_is_pure_and_does_not_mutate_public_report(monkeypatch):
    report = rollout_report()
    before = json.dumps(report, sort_keys=True)
    monkeypatch.setattr(preflight, "read_environment", lambda *_a, **_k: pytest.fail("environment read"))
    monkeypatch.setattr(preflight, "database_report", lambda *_a, **_k: pytest.fail("database read"))
    monkeypatch.setattr(preflight, "known_revisions", lambda *_a, **_k: pytest.fail("filesystem read"))
    assert preflight.rollout_assessment(report)["safe_to_rollout"]
    assert json.dumps(report, sort_keys=True) == before


@pytest.mark.parametrize("revision", ["0065", "0066", "0067"])
def test_upgrade_schema_must_contain_its_versioned_billing_columns(revision):
    columns = current_columns()
    columns["billing_webhook_events"].discard("event_resource_id")
    if revision < "0067":
        columns["coupon_redemptions"] -= {"subscription_id", "status"}
    if revision < "0066":
        columns["subscriptions"].discard("quoted_tax_inclusive")
    assert preflight.classify_schema([revision], columns, known_revisions()) == "known_mainline_dodo_upgrade_required"
    columns["payments"].remove("provider_payment_id")
    assert preflight.classify_schema([revision], columns, known_revisions()) == "schema_revision_mismatch_requires_review"


@pytest.mark.parametrize("sales_mode,mode,api,hook,allowed", [
    ("disabled", "test", False, False, False), ("disabled", "test", True, True, False),
    ("auto", "live", False, False, False), ("disabled", "live", True, False, False),
    ("disabled", "live", True, True, True),
])
def test_existing_dodo_intents_keep_servicing_requirements_when_sales_disabled(sales_mode, mode, api, hook, allowed):
    report = rollout_report(sales_mode=sales_mode, mode=mode, api=api, webhook=hook,
                            revision=preflight.EXPECTED_HEAD, schema="current_dodo_head")
    report["database"]["counts"]["existing_dodo_live_intent_users"] = 1
    result = preflight.rollout_assessment(report)
    assert result["safe_to_rollout"] is allowed
    if not allowed:
        assert "existing_dodo_servicing_unavailable" in result["reasons"]


def test_pending_dodo_count_does_not_require_a_provider_subscription_id():
    engine, connection, _, _ = fake_engine()
    report = preflight.database_report("postgresql://fixture", engine_factory=lambda *_a, **_k: engine)
    call = next(call for call in connection.scalar.call_args_list if "s.provider='dodo'" in str(call.args[0]))
    query = str(call.args[0])
    assert "provider_subscription_id" not in query
    assert {"checkout_pending", "checkout_unknown", "active", "cancel_scheduled"} <= set(call.args[1]["live_statuses"])
    assert report["counts"]["existing_dodo_live_intent_users"] == 0


DATABASE_FAILURE_CASES = [
    ("missing_url", "configuration"), ("invalid_url", "configuration"),
    ("unsupported_url", "configuration"), ("engine", "engine"),
    ("connect", "connect"), ("enter", "connect"),
    ("begin", "read_only_setup"), ("set_read_only", "read_only_setup"),
    ("show_read_only", "read_only_setup"), ("read_only_off", "read_only_setup"),
    ("set_statement_timeout", "read_only_setup"), ("set_lock_timeout", "read_only_setup"),
    ("metadata_query", "schema_metadata"), ("metadata_rows", "schema_metadata"),
    ("revision_query", "schema_revision"), ("revision_rows", "schema_revision"),
    ("revision_files", "schema_revision"), ("schema_classification", "schema_revision"),
    ("aggregate_query", "aggregate_counts"), ("aggregate_schema", "aggregate_counts"),
    ("aggregate_seats", "aggregate_counts"), ("aggregate_mandates", "aggregate_counts"),
    ("aggregate_dodo", "aggregate_counts"),
    ("rollback", "cleanup"), ("exit", "cleanup"), ("dispose", "cleanup"),
]


@pytest.mark.parametrize("failure_point,stage", DATABASE_FAILURE_CASES)
def test_each_database_failure_stage_is_fixed_redacted_and_blocks_rollout(monkeypatch, capsys, failure_point, stage):
    sentinel = "private-password-host-customer-SQL-sentinel"
    error = RuntimeError(sentinel)
    engine, connection, transaction, captured = fake_engine()
    factory = MagicMock(return_value=engine)
    env = live_environment() | {"DEPLOY_TARGET": "modal", "BILLING_MODE": "disabled"}
    execute = connection.execute.side_effect
    scalar = connection.scalar.side_effect

    def fail(*_args, **_kwargs):
        raise error

    def broken_rows():
        raise error
        yield  # Iterator failures must be classified while consuming rows.

    query_failures = {
        "set_read_only": "SET TRANSACTION", "metadata_query": "information_schema.columns",
        "aggregate_query": "historical_paid_pointer_users",
        "set_statement_timeout": "SET LOCAL statement_timeout",
        "set_lock_timeout": "SET LOCAL lock_timeout",
    }
    if failure_point == "missing_url":
        env.pop("DATABASE_URL")
    elif failure_point == "invalid_url":
        env["DATABASE_URL"] = sentinel
    elif failure_point == "unsupported_url":
        env["DATABASE_URL"] = "sqlite:///" + sentinel
    elif failure_point == "engine":
        factory.side_effect = error
    elif failure_point == "connect":
        engine.connect.side_effect = error
    elif failure_point == "enter":
        engine.connect.return_value.__enter__.side_effect = error
    elif failure_point == "begin":
        connection.begin.side_effect = error
    elif failure_point in query_failures:
        def execute_failure(statement, params=None):
            if query_failures[failure_point] in str(statement):
                raise error
            return execute(statement, params)
        connection.execute.side_effect = execute_failure
    elif failure_point == "show_read_only":
        connection.scalar.side_effect = error
    elif failure_point == "read_only_off":
        connection.scalar.return_value = "off"
        connection.scalar.side_effect = None
    elif failure_point == "metadata_rows":
        connection.execute.side_effect = lambda statement, params=None: (
            broken_rows() if "information_schema.columns" in str(statement) else execute(statement, params)
        )
    elif failure_point == "revision_query":
        connection.scalars.side_effect = error
    elif failure_point == "revision_rows":
        connection.scalars.return_value = broken_rows()
    elif failure_point == "revision_files":
        monkeypatch.setattr(preflight, "known_revisions", fail)
    elif failure_point == "schema_classification":
        monkeypatch.setattr(preflight, "classify_schema", fail)
    elif failure_point == "aggregate_schema":
        connection.execute.side_effect = lambda statement, params=None: (
            [] if "information_schema.columns" in str(statement) else execute(statement, params)
        )
    elif failure_point in {"aggregate_seats", "aggregate_mandates", "aggregate_dodo"}:
        needle = {"aggregate_seats": "team_seats", "aggregate_mandates": "razorpay", "aggregate_dodo": "s.provider='dodo'"}[failure_point]
        def scalar_failure(statement, params=None):
            if needle in str(statement):
                raise error
            return scalar(statement, params)
        connection.scalar.side_effect = scalar_failure
    elif failure_point == "rollback":
        transaction.rollback.side_effect = error
    elif failure_point == "exit":
        engine.connect.return_value.__exit__.side_effect = error
    elif failure_point == "dispose":
        engine.dispose.side_effect = error
    else:
        pytest.fail("Uncovered failure injection")

    monkeypatch.setattr(preflight, "read_environment", lambda *_: env)
    report, code = preflight.collect_report(engine_factory=factory)
    public = preflight.public_report(report)
    assert code == 2
    assert public["database"] == {"status": "unavailable_or_unsupported", "failure_stage": stage}
    assert public["status"] == "diagnostic_error"
    for accepted in (False, True):
        result = preflight.rollout_assessment(public, allow_configured_live=accepted)
        assert result == {
            "safe_to_rollout": False, "sales_state": "unsafe", "live_sales_acceptance": "unverified",
            "reasons": ["rollout_diagnostics_incomplete", "rollout_database_diagnostics_incomplete",
                        preflight.DATABASE_FAILURE_REASONS[stage]],
        }
    monkeypatch.setattr(preflight, "collect_report", lambda: (report, code))
    assert preflight.main() == 2
    output = capsys.readouterr()
    assert json.loads(output.out) == public
    assert output.err == ""
    assert sentinel not in json.dumps(public) + output.out
    assert "RuntimeError" not in output.out
    transaction.commit.assert_not_called()
    if stage in {"configuration", "engine"}:
        engine.connect.assert_not_called()
    else:
        engine.dispose.assert_called_once()
    if stage == "read_only_setup":
        assert not any("information_schema" in sql or "historical_paid_pointer_users" in sql for sql in captured)
    if stage not in {"configuration", "engine", "connect"} and failure_point != "begin":
        transaction.rollback.assert_called_once()


@pytest.mark.parametrize("cleanup", ["rollback", "exit", "dispose"])
def test_cleanup_failure_is_reported_even_when_an_earlier_query_also_fails(monkeypatch, cleanup):
    engine, connection, transaction, _ = fake_engine()
    connection.execute.side_effect = RuntimeError("private-query-sentinel")
    target = {"rollback": transaction.rollback, "exit": engine.connect.return_value.__exit__, "dispose": engine.dispose}[cleanup]
    target.side_effect = RuntimeError("private-cleanup-sentinel")
    monkeypatch.setattr(preflight, "read_environment", lambda *_: live_environment())
    report, code = preflight.collect_report(engine_factory=lambda *_a, **_k: engine)
    assert code == 2
    assert report["database"]["failure_stage"] == "cleanup"
    assert "sentinel" not in json.dumps(preflight.public_report(report))


@pytest.mark.parametrize("stage", list(preflight.DATABASE_FAILURE_REASONS) + [None])
@pytest.mark.parametrize("minimal", [False, True])
def test_valid_incomplete_database_reports_never_cascade_to_invalid_report(stage, minimal):
    report = {} if minimal else rollout_report()
    report.update(status="diagnostic_error", blockers=["diagnostics_incomplete"],
                  database={"status": "unavailable_or_unsupported"})
    if stage is not None:
        report["database"]["failure_stage"] = stage
    result = preflight.rollout_assessment(preflight.public_report(report), allow_configured_live=True)
    assert result["safe_to_rollout"] is False
    assert "rollout_database_diagnostics_incomplete" in result["reasons"]
    assert "rollout_public_report_invalid" not in result["reasons"]


@pytest.mark.parametrize("stage", ["private-stage-sentinel", "", None, False, 1, [], {"value": "private-stage-sentinel"}])
def test_unknown_database_failure_stages_never_cross_stdout_boundary(monkeypatch, capsys, stage):
    report = rollout_report()
    report.update(status="diagnostic_error", blockers=["diagnostics_incomplete"],
                  database={"status": "unavailable_or_unsupported", "failure_stage": stage})
    with pytest.raises(ValueError, match="Invalid public diagnostic report"):
        preflight.public_report(report)
    monkeypatch.setattr(preflight, "collect_report", lambda: (report, 2))
    assert preflight.main() == 2
    output = capsys.readouterr()
    assert "sentinel" not in output.out + output.err
    assert json.loads(output.out) == {"status": "diagnostic_error", "blockers": ["diagnostics_incomplete"],
                                    "database": {"status": "unavailable_or_unsupported"}}


@pytest.mark.parametrize("state", ["ready", "blocked", "diagnostic_error"])
def test_failure_stage_is_not_permitted_on_complete_database_report(state):
    report = complete_public_report()
    report["status"] = state
    report["database"]["failure_stage"] = "connect"
    with pytest.raises(ValueError, match="Invalid public diagnostic report"):
        preflight.public_report(report)


def test_stage_reporting_does_not_turn_schema_or_history_holds_into_failures(monkeypatch):
    engine, _, _, _ = fake_engine(revision="0061", historical=3)
    monkeypatch.setattr(preflight, "read_environment", lambda *_: live_environment())
    report, code = preflight.collect_report(engine_factory=lambda *_a, **_k: engine)
    assert code == 1
    assert report["database"]["schema_classification"] == "ambiguous_0061_requires_review"
    assert "failure_stage" not in report["database"]
    assert "historical_paid_accounts_require_cutover_review" in report["blockers"]
