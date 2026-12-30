"""Catalog policy tests require no provider calls, Redis or live payments."""
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.plan_catalog_routes import PlanCatalogUpdate, get_plan_catalog, update_plan_catalog
from app.core.config import PLAN_QUOTAS, get_plan_config, settings
from app.core.feature_registry import CAPABILITY_ROLES, FEATURE_REGISTRY, PLAN_MATRIX_KEYS
from app.services.plan_catalog_service import CatalogConflict, PlanCatalogService


@pytest.fixture(autouse=True)
def no_quota_overrides(monkeypatch):
    monkeypatch.setattr("app.services.plan_catalog_service.quota_policy_service.catalog_overrides", AsyncMock(return_value={}))


def state():
    keys = [feature.key for feature in FEATURE_REGISTRY if feature.gateable]
    return {
        "registry": [{"key": feature.key, "label": feature.label, "gateable": feature.gateable} for feature in FEATURE_REGISTRY],
        "global_disabled": dict.fromkeys(keys, False),
        "matrix": {family: dict.fromkeys(keys, True) for family in PLAN_MATRIX_KEYS},
        "role_matrix": {role: dict.fromkeys(keys, True) for role in CAPABILITY_ROLES},
    }


def catalog_row(service, sku="pro", **changes):
    return SimpleNamespace(**(service.defaults(sku) | {"updated_at": datetime.now(timezone.utc)} | changes))


def db_with_row(row):
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    result.scalar_one.return_value = row
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.commit = AsyncMock()
    db.rollback = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_public_and_admin_share_names_prices_order_and_capabilities(monkeypatch):
    service = PlanCatalogService()
    row = catalog_row(service, name="Pro for applications", description="Reviewed copy", display_order=50)
    entitlements = state()
    entitlements["matrix"]["pro"]["developer_api"] = False
    monkeypatch.setattr(service, "_rows", AsyncMock(return_value={"pro": row}))
    with patch("app.services.plan_catalog_service.entitlement_service.get_state", AsyncMock(return_value=entitlements)):
        public = await service.list_plans(MagicMock(), provider_available=True)
        admin = await service.list_plans(MagicMock(), provider_available=True, public=False)
    for field in ("name", "description", "price", "currency", "features", "capabilities", "display_order"):
        assert public["pro"][field] == admin["pro"][field]
    assert public["pro"]["features"]["apiAccess"] is False
    assert "provider_product_id" not in public["pro"]
    assert "provider" not in public["pro"]
    assert admin["pro"]["provider"] == "dodo"
    assert "provider_product_id" in admin["pro"]
    assert "i04" not in public["pro"]["capability_labels"]  # admin access is not a purchasable capability
    assert admin["pro"]["commercial_fields_read_only"] is True
    assert public["free"]["features"]["apiAccess"] is True
    assert public["free"]["features"]["apiDailyLimit"] == settings.DEV_API_DAILY_LIMIT_FREE == 10
    assert public["free"]["features"]["compilations"] == "10 / day"


@pytest.mark.asyncio
async def test_catalog_honors_sku_and_parent_restrictions(monkeypatch):
    service = PlanCatalogService()
    entitlements = state()
    entitlements["matrix"]["pro_annual"]["developer_api"] = False
    entitlements["global_disabled"]["byok"] = True
    monkeypatch.setattr(service, "_rows", AsyncMock(return_value={}))
    with patch("app.services.plan_catalog_service.entitlement_service.get_state", AsyncMock(return_value=entitlements)):
        plans = await service.list_plans(MagicMock(), provider_available=True)
    assert plans["pro"]["features"]["apiAccess"] is True
    assert plans["pro_annual"]["features"]["apiAccess"] is False
    assert plans["byok"]["features"]["customModels"] is False
    for feature in FEATURE_REGISTRY:
        if feature.parent_key == "byok":
            assert plans["byok"]["capabilities"][feature.key] is False


@pytest.mark.asyncio
async def test_pricing_summary_honors_granular_child_controls(monkeypatch):
    service = PlanCatalogService()
    entitlements = state()
    entitlements["matrix"]["free"]["h09"] = False
    entitlements["matrix"]["pro"]["d01"] = False
    entitlements["matrix"]["byok"]["d25"] = False
    monkeypatch.setattr(service, "_rows", AsyncMock(return_value={}))
    with patch("app.services.plan_catalog_service.entitlement_service.get_state", AsyncMock(return_value=entitlements)):
        plans = await service.list_plans(MagicMock(), provider_available=True)
    assert plans["free"]["features"]["apiAccess"] is False
    assert plans["pro"]["features"]["optimizations"] == "Unavailable"
    assert plans["byok"]["features"]["customModels"] is False


@pytest.mark.asyncio
async def test_hidden_offer_is_not_public_but_admin_can_review_it(monkeypatch):
    service = PlanCatalogService()
    monkeypatch.setattr(service, "_rows", AsyncMock(return_value={"pro": catalog_row(service, visible=False)}))
    with patch("app.services.plan_catalog_service.entitlement_service.get_state", AsyncMock(return_value=state())):
        public = await service.list_plans(MagicMock(), provider_available=True)
        admin = await service.list_plans(MagicMock(), provider_available=True, public=False)
    assert "pro" not in public
    assert "pro" in admin


@pytest.mark.asyncio
async def test_disabled_offer_remains_readable_and_existing_subscriptions_untouched(monkeypatch):
    service = PlanCatalogService()
    monkeypatch.setattr(
        "app.services.feature_flag_service.feature_flag_service.get_flag",
        AsyncMock(return_value=True),
    )
    row = catalog_row(service, purchase_enabled=False)
    monkeypatch.setattr(service, "_rows", AsyncMock(return_value={"pro": row}))
    original = deepcopy(settings.SUBSCRIPTION_PLANS)
    quota_original = deepcopy(PLAN_QUOTAS)
    db = db_with_row(row)
    with patch("app.services.plan_catalog_service.entitlement_service.get_state", AsyncMock(return_value=state())):
        plans = await service.list_plans(db, provider_available=True)
    assert plans["pro"]["purchasable"] is False
    assert plans["pro"]["capabilities"]["developer_api"] is True
    with pytest.raises(HTTPException) as exc:
        await service.require_new_purchase(db, "pro")
    assert exc.value.status_code == 409
    assert settings.SUBSCRIPTION_PLANS == original
    assert PLAN_QUOTAS == quota_original
    assert get_plan_config("pro")["price"] == plans["pro"]["price"]
    db.commit.assert_not_awaited()
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_unknown_sku_rejected_before_database_or_provider_access():
    db = db_with_row(None)
    with pytest.raises(HTTPException) as exc:
        await PlanCatalogService().require_new_purchase(db, "pro_fake")
    assert exc.value.status_code == 400
    db.execute.assert_not_awaited()


@pytest.mark.parametrize("field", ["price", "currency", "plan_family", "provider_plan_id", "provider_product_id", "features", "quotas", "interval", "id"])
def test_commercial_and_entitlement_overrides_are_rejected(field):
    with pytest.raises(ValidationError):
        PlanCatalogUpdate.model_validate({"version": 1, field: "changed"})


@pytest.mark.parametrize("payload", [{"version": 1, "name": " "}, {"version": 1, "purchase_enabled": "false"}, {"version": 1, "display_order": -1}, {"version": 1.5, "name": "New"}])
def test_invalid_catalog_values_rejected(payload):
    with pytest.raises(ValidationError):
        PlanCatalogUpdate.model_validate(payload)


@pytest.mark.asyncio
async def test_null_and_empty_updates_rejected():
    with pytest.raises(HTTPException) as exc:
        await update_plan_catalog("pro", PlanCatalogUpdate(version=1, name=None), MagicMock(), "admin")
    assert exc.value.status_code == 422
    with pytest.raises(ValueError):
        await PlanCatalogService().update(MagicMock(), "pro", {}, version=1, admin_id="admin")


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["visible", "purchase_enabled"])
async def test_free_fallback_cannot_be_disabled(field):
    db = db_with_row(None)
    with pytest.raises(ValueError):
        await PlanCatalogService().update(db, "free", {field: False}, version=1, admin_id="admin")
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_is_versioned_audited_and_never_changes_price():
    service = PlanCatalogService()
    row = catalog_row(service)
    db = db_with_row(row)
    before = get_plan_config("pro")
    await service.update(db, "pro", {"name": "Professional", "purchase_enabled": False}, version=1, admin_id="admin")
    assert row.version == 2
    assert row.name == "Professional"
    assert not row.purchase_enabled
    revision = db.add.call_args.args[0]
    assert revision.version == 2
    assert revision.snapshot["purchase_enabled"] is False
    assert get_plan_config("pro") == before
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_stale_admin_edit_does_not_overwrite_newer_version():
    service = PlanCatalogService()
    row = catalog_row(service, version=3)
    db = db_with_row(row)
    with pytest.raises(CatalogConflict):
        await service.update(db, "pro", {"name": "Stale"}, version=2, admin_id="admin")
    assert row.name == "Pro"
    assert row.version == 3
    db.rollback.assert_awaited_once()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_optional_provider_prices_stay_unavailable(monkeypatch):
    monkeypatch.setattr("app.services.plan_catalog_service.is_b57_sku_configured", lambda _sku: False)
    service = PlanCatalogService()
    public = await service.list_plans(None, provider_available=True)
    admin = await service.list_plans(None, provider_available=True, public=False)
    assert "weekly" not in public and "lifetime" not in public
    assert not admin["weekly"]["purchasable"]
    assert not admin["lifetime"]["purchasable"]


@pytest.mark.asyncio
async def test_configured_weekly_catalog_is_a_one_time_7_day_pass(monkeypatch):
    monkeypatch.setattr(
        "app.services.plan_catalog_service.is_b57_sku_configured", lambda sku: sku == "weekly",
    )
    service = PlanCatalogService()
    public = await service.list_plans(None, provider_available=True)
    weekly = public["weekly"]
    assert weekly["purchase_type"] == "one_time"
    assert weekly["access_days"] == 7
    assert weekly["interval"] == "week"
    assert weekly["billing_period"] == "weekly"
    assert weekly["plan_family"] == "pro"
    assert "one-time" in weekly["description"]
    assert "7-day" in weekly["description"]
    assert "auto-renew" in weekly["description"]
    assert service.defaults("weekly")["description"] == weekly["description"]


def test_catalog_guard_only_covers_new_checkout_not_subscription_lifecycle():
    source = (Path(__file__).parents[1] / "app/api/routes.py").read_text()
    assert 'require_new_purchase(db, concrete_sku, user_id=user_id)' in source
    assert 'require_sale_available(db, "student")' in source
    payments = (Path(__file__).parents[1] / "app/services/payment_service.py").read_text()
    assert 'require_new_purchase(db, "student", user_id=data["user_id"])' in payments
    assert payments.count("require_new_purchase") == 2


def test_catalog_admin_routes_always_require_admin():
    for endpoint in (get_plan_catalog, update_plan_catalog):
        dependencies = [value.default for value in __import__("inspect").signature(endpoint).parameters.values()]
        assert any(
            getattr(value, "dependency", None).__name__ in {"require_admin", "require_admin_actor"}
            for value in dependencies
            if getattr(value, "dependency", None)
        )


@pytest.mark.asyncio
async def test_current_subscription_display_includes_retired_sku(monkeypatch):
    from contextlib import asynccontextmanager

    service = PlanCatalogService()

    @asynccontextmanager
    async def isolated_session():
        yield MagicMock()

    monkeypatch.setattr("app.services.plan_catalog_service.get_async_db_session", isolated_session)
    monkeypatch.setattr(service, "list_plans", AsyncMock(return_value={"pro": {"name": "Professional", "features": {"apiAccess": True, "apiDailyLimit": 1000}}}))
    display = await service.current_subscription_display("pro")
    assert display["name"] == "Professional"
    assert display["features"]["apiAccess"] is True
    assert service.list_plans.call_args.kwargs["public"] is False


@pytest.mark.asyncio
async def test_catalog_outage_preserves_current_subscription_recovery(monkeypatch):
    from contextlib import asynccontextmanager

    service = PlanCatalogService()

    @asynccontextmanager
    async def broken_session():
        raise RuntimeError("catalog database temporarily unavailable")
        yield

    monkeypatch.setattr("app.services.plan_catalog_service.get_async_db_session", broken_session)
    display = await service.current_subscription_display("pro")
    assert display["name"] == "Pro"
    assert display["features"]["availabilityUnknown"] is True
    assert display["features"]["apiAccess"] is False
    assert display["features"]["optimizations"] == "Unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("sku", ["student", "team"])
async def test_commercial_capability_uses_target_sku(sku, monkeypatch):
    db = db_with_row(None)
    gate = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(
        "app.services.feature_flag_service.feature_flag_service.get_flag",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr("app.services.plan_catalog_service.entitlement_service.has_feature_for_plan", gate)
    with pytest.raises(HTTPException) as exc:
        await PlanCatalogService().require_new_purchase(db, sku)
    assert exc.value.status_code == 403
    assert [call.args[0] for call in gate.await_args_list] == ["i01", "i02"]
    assert all(call.kwargs["plan"] == sku and call.kwargs["user"] is None for call in gate.await_args_list)


@pytest.mark.asyncio
async def test_dodo_annual_catalog_is_configured_from_active_product_mapping(monkeypatch):
    service = PlanCatalogService()
    product_id = "p_test_pro_annual"
    monkeypatch.setattr(
        "app.services.plan_catalog_service.get_dodo_product_id",
        lambda sku: product_id if sku == "pro_annual" else "",
    )
    monkeypatch.setattr("app.services.plan_catalog_service.is_b57_sku_configured", lambda _sku: False)

    public = await service.list_plans(None, provider_available=True)
    admin = await service.list_plans(None, provider_available=True, public=False)

    assert public["pro_annual"]["configured"] is True
    assert public["pro_annual"]["purchasable"] is True
    assert admin["pro_annual"]["provider"] == "dodo"
    assert admin["pro_annual"]["provider_product_id"] == product_id
    assert "provider_plan_id" not in admin["pro_annual"]


@pytest.mark.asyncio
async def test_new_purchase_switch_blocks_paid_offer(monkeypatch):
    db = db_with_row(None)
    gate = AsyncMock(return_value=False)
    monkeypatch.setattr(
        "app.services.feature_flag_service.feature_flag_service.get_flag",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr("app.services.plan_catalog_service.entitlement_service.has_feature_for_plan", gate)
    with pytest.raises(HTTPException) as exc:
        await PlanCatalogService().require_new_purchase(db, "pro", user_id="owner-1")
    assert exc.value.status_code == 403
    gate.assert_awaited_once_with("i01", user="owner-1", plan="pro")


@pytest.mark.asyncio
async def test_purchase_capability_disables_new_checkout_without_hiding_billing_recovery(monkeypatch):
    entitlements = state()
    entitlements["global_disabled"]["i01"] = True
    monkeypatch.setattr(
        "app.services.plan_catalog_service.entitlement_service.get_state",
        AsyncMock(return_value=entitlements),
    )
    service = PlanCatalogService()
    monkeypatch.setattr(service, "_rows", AsyncMock(return_value={}))
    plans = await service.list_plans(MagicMock(), provider_available=True)

    assert plans["pro"]["capabilities"]["i01"] is False
    assert plans["pro"]["purchasable"] is False
    assert plans["pro"]["unavailable_reason"] == "New purchases unavailable"
    assert "free" in plans  # Free fallback remains visible and available.
    assert plans["free"]["purchasable"] is True
