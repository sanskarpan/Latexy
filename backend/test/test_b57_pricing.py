"""Operator-configured Weekly and Lifetime Dodo catalog contract."""

from copy import deepcopy

from app.core.config import (
    get_dodo_product_id,
    get_plan_access_days,
    get_plan_config,
    is_b57_sku_configured,
    is_fixed_term_plan,
    is_one_time_plan,
    settings,
)


def test_weekly_one_time_config_and_helpers_are_canonical(monkeypatch):
    monkeypatch.setattr(settings, "WEEKLY_AMOUNT_MINOR", 0)
    monkeypatch.setattr(settings, "LIFETIME_AMOUNT_MINOR", 0)
    weekly = get_plan_config("weekly")
    assert weekly["purchase_type"] == "one_time"
    assert weekly["access_days"] == 7
    assert weekly["interval"] == "week"
    assert weekly["billing_period"] == "weekly"
    assert weekly["plan_family"] == "pro"
    assert weekly["price"] == 0
    assert weekly["configuration_required"] is True
    assert get_plan_config("lifetime")["purchase_type"] == "one_time"

    assert is_one_time_plan("weekly") is True
    assert is_one_time_plan("lifetime") is True
    assert is_one_time_plan("pro") is False
    assert is_fixed_term_plan("weekly") is True
    assert is_fixed_term_plan("lifetime") is False
    assert get_plan_access_days("weekly") == 7
    assert get_plan_access_days("lifetime") is None
    assert get_plan_access_days("pro") is None

    # An operator override must never turn Weekly into a recurring subscription
    # or replace the approved 7-day term.
    overridden = deepcopy(settings.SUBSCRIPTION_PLANS)
    overridden["weekly"].update({
        "purchase_type": "subscription",
        "access_days": 30,
        "interval": "month",
        "billing_period": "monthly",
        "plan_family": "basic",
    })
    monkeypatch.setattr(settings, "SUBSCRIPTION_PLANS", overridden)
    normalized = get_plan_config("weekly")
    assert normalized["purchase_type"] == "one_time"
    assert normalized["access_days"] == 7
    assert normalized["interval"] == "week"
    assert normalized["billing_period"] == "weekly"
    assert normalized["plan_family"] == "pro"
    assert is_one_time_plan("weekly") is True
    assert is_fixed_term_plan("weekly") is True
    assert get_plan_access_days("weekly") == 7


def test_weekly_and_lifetime_skus_require_a_dodo_product_and_price(monkeypatch):
    monkeypatch.setattr(settings, "DODO_MODE", "test")
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_WEEKLY", "")
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_LIFETIME", "")
    monkeypatch.setattr(settings, "WEEKLY_AMOUNT_MINOR", 0)
    monkeypatch.setattr(settings, "LIFETIME_AMOUNT_MINOR", 0)

    assert not is_b57_sku_configured("weekly")
    assert not is_b57_sku_configured("lifetime")

    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_WEEKLY", "p_test_weekly")
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_LIFETIME", "p_test_lifetime")
    monkeypatch.setattr(settings, "WEEKLY_AMOUNT_MINOR", 1300)
    monkeypatch.setattr(settings, "LIFETIME_AMOUNT_MINOR", 14900)

    assert is_b57_sku_configured("weekly")
    assert is_b57_sku_configured("lifetime")
    assert get_dodo_product_id("weekly") == "p_test_weekly"
    assert get_plan_config("weekly")["price"] == 1300
    assert get_plan_config("weekly")["purchase_type"] == "one_time"
    assert get_plan_config("weekly")["access_days"] == 7
    assert get_plan_config("lifetime")["price"] == 14900


def test_live_mode_never_falls_back_to_test_product(monkeypatch):
    monkeypatch.setattr(settings, "DODO_MODE", "live")
    monkeypatch.setattr(settings, "DODO_TEST_PRODUCT_PRO_MONTHLY", "p_test_pro")
    monkeypatch.setattr(settings, "DODO_LIVE_PRODUCT_PRO_MONTHLY", "")

    assert get_dodo_product_id("pro") == ""
