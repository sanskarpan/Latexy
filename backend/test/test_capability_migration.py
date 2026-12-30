"""Real upgrade preservation for the frozen capability/SKU seed migration."""
import importlib.util
from pathlib import Path

from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import delete, insert, select, update

from app.core.feature_registry import FEATURE_REGISTRY, PLAN_MATRIX_KEYS
from app.database.models import FeatureFlag, PlanFeature
from app.services.entitlement_service import entitlement_service


async def test_capability_upgrade_preserves_denials_and_baselines(db_session):
    flags = [dict(row) for row in (await db_session.execute(select(FeatureFlag.__table__))).mappings()]
    matrix = [dict(row) for row in (await db_session.execute(select(PlanFeature.__table__))).mappings()]
    path = Path(__file__).parents[1] / "alembic/versions/0069_capability_catalog.py"
    spec = importlib.util.spec_from_file_location("capability_seed_migration", path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    async def run(*operations):
        def apply(connection):
            with Operations.context(MigrationContext.configure(connection)):
                for operation in operations:
                    operation()
        await (await db_session.connection()).run_sync(apply)
        await db_session.commit()

    try:
        await db_session.execute(delete(PlanFeature))
        await db_session.execute(delete(FeatureFlag))
        db_session.add(FeatureFlag(key="llm_optimize", enabled=False, label="Existing admin label"))
        db_session.add(FeatureFlag(key="b01", enabled=False, label="Creation paused"))
        db_session.add(PlanFeature(plan_family="free", feature_key="llm_optimize", enabled=False))
        db_session.add(PlanFeature(plan_family="pro", feature_key="c01", enabled=False))
        await db_session.commit()
        await run(migration.upgrade)

        switches = dict((await db_session.execute(select(FeatureFlag.key, FeatureFlag.enabled))).all())
        grants = {(row.plan_family, row.feature_key): row.enabled for row in (await db_session.execute(select(PlanFeature))).scalars()}
        assert set(switches) == set(migration.KEYS)
        assert set(grants) == {(plan, key) for plan in PLAN_MATRIX_KEYS for key in migration.KEYS}
        assert not switches["llm_optimize"] and not grants["free", "llm_optimize"]
        assert not switches["b01"] and not grants["pro", "c01"]
        assert all(
            feature.key not in switches
            for feature in FEATURE_REGISTRY
            if not feature.gateable and feature.key not in set(migration.KEYS)
        )
        assert await db_session.scalar(select(FeatureFlag.label).where(FeatureFlag.key == "llm_optimize")) == "Existing admin label"
        assert not await entitlement_service.has_feature("d01", user=None)
        assert await entitlement_service.has_feature("compile", user=None)
        assert await entitlement_service.has_feature("c05", user=None)
        assert await entitlement_service.has_feature("a04", user=None)

        await db_session.execute(update(FeatureFlag).where(FeatureFlag.key == "d18").values(enabled=False))
        await db_session.execute(update(PlanFeature).where(PlanFeature.plan_family == "student", PlanFeature.feature_key == "d01").values(enabled=False))
        await db_session.commit()
        await run(migration.downgrade, migration.upgrade)
        assert await db_session.scalar(select(FeatureFlag.enabled).where(FeatureFlag.key == "d18")) is False
        assert await db_session.scalar(select(PlanFeature.enabled).where(PlanFeature.plan_family == "student", PlanFeature.feature_key == "d01")) is False
        assert await db_session.scalar(select(FeatureFlag.enabled).where(FeatureFlag.key == "llm_optimize")) is False
        assert await db_session.scalar(select(FeatureFlag.enabled).where(FeatureFlag.key == "b01")) is False
        assert await db_session.scalar(select(PlanFeature.enabled).where(PlanFeature.plan_family == "pro", PlanFeature.feature_key == "c01")) is False
    finally:
        # This test uses only the isolated test DB and restores prior settings so
        # module order cannot affect unrelated admissions in the aggregate suite.
        await db_session.rollback()
        await db_session.execute(delete(PlanFeature))
        await db_session.execute(delete(FeatureFlag))
        if flags:
            await db_session.execute(insert(FeatureFlag.__table__), flags)
        if matrix:
            await db_session.execute(insert(PlanFeature.__table__), matrix)
        await db_session.commit()


def test_alembic_revision_chain_follows_main_and_has_one_head():
    backend = Path(__file__).parents[1]
    config = Config()
    config.set_main_option("script_location", str(backend / "alembic"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["0129_surface_usage_daily"]
    expected = {
        "0069_capability_catalog": "0068",
        "0070_plan_catalog": "0069_capability_catalog",
        "0071_plan_quotas": "0070_plan_catalog",
        "0072_capability_roles": "0071_plan_quotas",
        "0073_d14_subfeatures": "0072_capability_roles",
        "0074_redis_authority_freeze": "0073_d14_subfeatures",
        "0075_durable_quota_ledger": "0074_redis_authority_freeze",
        "0076_spare_authority_handover": "0075_durable_quota_ledger",
        "0077_admin_control_room": "0076_spare_authority_handover",
        "0078_admin_alerts": "0077_admin_control_room",
        "0079_tenant_domain_expiry": "0078_admin_alerts",
        "0080_queue_snapshots": "0079_tenant_domain_expiry",
        "0081_compile_latency_dimensions": "0080_queue_snapshots",
        "0082_signup_funnel_providers": "0081_compile_latency_dimensions",
        "0083_compile_error_taxonomy": "0082_signup_funnel_providers",
        "0084_subscription_history": "0083_compile_error_taxonomy",
        "0085_gdpr_requests": "0084_subscription_history",
        "0086_trial_attribution": "0085_gdpr_requests",
        "0087_email_delivery_events": "0086_trial_attribution",
        "0088_admin_incidents": "0087_email_delivery_events",
        "0089_ai_latency_retry": "0088_admin_incidents",
        "0090_ats_score_baseline": "0089_ai_latency_retry",
        "0091_dunning_history": "0090_ats_score_baseline",
        "0092_document_complexity": "0091_dunning_history",
        "0093_admin_saved_views": "0092_document_complexity",
        "0094_template_health": "0093_admin_saved_views",
        "0096_retention_controls": "0094_template_health",
        "0097_two_person_approvals": "0096_retention_controls",
        "0099_tenant_domain_health": "0097_two_person_approvals",
        "0100_daily_metrics": "0099_tenant_domain_health",
        "0101_view_as_user": "0100_daily_metrics",
        "0102_admin_user_notes": "0101_view_as_user",
        "0103_abuse_review": "0102_admin_user_notes",
        "0104_refund_requests": "0103_abuse_review",
        "0106_admin_experiments": "0104_refund_requests",
        "0108_cohort_sync": "0106_admin_experiments",
        "0109_error_alerts": "0108_cohort_sync",
        "0111_email_outbound_ledger": "0109_error_alerts",
        "0112_analytics_cohort": "0111_email_outbound_ledger",
        "0113_entitlement_matrix": "0112_analytics_cohort",
        "0114_tenant_branding_updated_at": "0113_entitlement_matrix",
        "0115_pdf_accessibility_status": "0114_tenant_branding_updated_at",
        "0116_release_events": "0115_pdf_accessibility_status",
        "0117_payment_billing_country": "0116_release_events",
        "0118_in_app_surveys": "0117_payment_billing_country",
        "0119_product_feedback": "0118_in_app_surveys",
        "0120_feature_voting": "0119_product_feedback",
        "0121_ai_routing_prompt_telemetry": "0120_feature_voting",
        "0122_synthetic_checks": "0121_ai_routing_prompt_telemetry",
        "0123_tenant_benchmark_opt_in": "0122_synthetic_checks",
        "0124_campaign_cost_reporting": "0123_tenant_benchmark_opt_in",
        "0125_application_outcome_signals": "0124_campaign_cost_reporting",
        "0126_legal_cases_and_exports": "0125_application_outcome_signals",
        "0127_cdp_export_propagation": "0126_legal_cases_and_exports",
        "0128_identity_verifications": "0127_cdp_export_propagation",
        "0129_surface_usage_daily": "0128_identity_verifications",
    }
    for revision, parent in expected.items():
        assert scripts.get_revision(revision).down_revision == parent
