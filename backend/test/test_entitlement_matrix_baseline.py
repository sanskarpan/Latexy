"""The seeded database matrix matches the documented reviewed baseline (#2311)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import resolve_plan_family
from app.core.feature_registry import gateable_keys
from app.core.plan_capability_matrix import baseline_allows, denied_by_family, sku_families
from app.services.entitlement_service import entitlement_service

from ._entitlement_reset import reset_entitlements_baseline

MATRIX_PATH = Path(__file__).resolve().parents[1] / "app/core/plan_capability_matrix.json"


@pytest.fixture(autouse=True)
async def _reset():
    await reset_entitlements_baseline()
    yield
    await reset_entitlements_baseline()


def test_documented_matrix_is_complete_and_known():
    document = json.loads(MATRIX_PATH.read_text(encoding="utf-8"))
    assert document["schema_version"] == 1
    assert set(document["families"]) == {"free", "basic", "pro", "byok", "team"}
    assert set(document["sku_families"]) == {
        "free", "basic", "basic_annual", "pro", "pro_annual", "byok",
        "byok_annual", "student", "team", "weekly", "lifetime",
    }
    known = set(gateable_keys())
    for family, values in document["families"].items():
        assert set(values["denied"]) <= known, family


def test_anonymous_and_user_roles_resolve_the_same_plan_baseline():
    for plan_key, family in sku_families().items():
        assert resolve_plan_family(plan_key) == family
        for key in gateable_keys():
            expected = baseline_allows(plan_key, key)
            assert baseline_allows(family, key) is expected
            # Anonymous resolves to Free.
            if family == "free":
                assert baseline_allows(None, key) is expected


@pytest.mark.asyncio
async def test_seeded_cells_match_the_reviewed_family_denials(db_session: AsyncSession):
    rows = {
        (plan, key): enabled
        for plan, key, enabled in (
            await db_session.execute(
                text("SELECT plan_family, feature_key, enabled FROM plan_features")
            )
        ).all()
    }
    for plan_key, family in sku_families().items():
        denied = denied_by_family()[family]
        for key in gateable_keys():
            assert rows[(plan_key, key)] is (key not in denied), (plan_key, key)


@pytest.mark.asyncio
async def test_effective_decision_matches_baseline_for_every_family(db_session: AsyncSession):
    for plan_key in sku_families():
        state = await entitlement_service.resolve_effective_plan_state(
            "00000000-0000-0000-0000-000000000000", plan_key,
        )
        # A missing user row preserves the supplied plan in the compatibility
        # path; the matrix itself is asserted through get_state below.
        assert state.effective_plan in {plan_key, "free"}
    matrix = (await entitlement_service.get_state(db_session))["matrix"]
    for plan_key in sku_families():
        for key in gateable_keys():
            assert matrix[plan_key][key] is baseline_allows(plan_key, key), (plan_key, key)
    assert denied_by_family()["free"]
