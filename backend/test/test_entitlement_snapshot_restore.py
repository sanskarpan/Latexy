"""Export/restore proves exact global entitlement recovery (#2311)."""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.plan_capability_matrix import CapabilityBaselineDenied
from app.services.entitlement_service import entitlement_service

from ._entitlement_reset import reset_entitlements_baseline


@pytest.fixture(autouse=True)
async def _reset():
    yield
    await reset_entitlements_baseline()


@pytest.mark.asyncio
async def test_export_mutate_restore_is_byte_stable(db_session: AsyncSession):
    before = await entitlement_service.export_snapshot(db_session)
    assert before["sha256"] == before["sha256"]
    assert before["global_disabled"]["d25"] is False

    await entitlement_service.set_global_disabled("d25", True, db_session)
    await entitlement_service.set_global_disabled("compile", True, db_session)
    await entitlement_service.set_matrix_cell("free", "cover_letters", False, db_session)
    mutated = await entitlement_service.export_snapshot(db_session)
    assert mutated["sha256"] != before["sha256"]
    assert mutated["global_disabled"]["d25"] is True
    assert mutated["global_disabled"]["compile"] is True

    restored = await entitlement_service.restore_snapshot(
        before, db_session, expected_hash=before["sha256"]
    )
    assert restored["sha256"] == before["sha256"]
    after = await entitlement_service.export_snapshot(db_session)
    assert after["sha256"] == before["sha256"]
    assert after["global_disabled"] == before["global_disabled"]
    assert after["matrix"] == before["matrix"]
    assert after["role_matrix"] == before["role_matrix"]


@pytest.mark.asyncio
async def test_restore_rejects_partial_or_widening_snapshots(db_session: AsyncSession):
    before = await entitlement_service.export_snapshot(db_session)
    partial = {**before, "global_disabled": dict(list(before["global_disabled"].items())[:1])}
    with pytest.raises(ValueError, match="incomplete"):
        await entitlement_service.restore_snapshot(partial, db_session)

    widening = {**before, "matrix": {plan: dict(cells) for plan, cells in before["matrix"].items()}}
    widening["matrix"]["free"]["d25"] = True
    with pytest.raises(CapabilityBaselineDenied):
        await entitlement_service.restore_snapshot(widening, db_session)

    with pytest.raises(ValueError, match="hash"):
        await entitlement_service.restore_snapshot(
            before, db_session, expected_hash="0" * 64
        )


@pytest.mark.asyncio
async def test_matrix_write_cannot_widen_reviewed_baseline(db_session: AsyncSession):
    with pytest.raises(CapabilityBaselineDenied):
        await entitlement_service.set_matrix_cell("free", "d25", True, db_session)
    with pytest.raises(CapabilityBaselineDenied):
        await entitlement_service.set_matrix_cell("pro", "f08", True, db_session)
    await entitlement_service.set_matrix_cell("free", "cover_letters", False, db_session)
    state = await entitlement_service.get_state(db_session)
    assert state["matrix"]["free"]["cover_letters"] is False
