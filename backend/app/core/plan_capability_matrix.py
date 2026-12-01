"""Documented launch capability baseline by plan family.

The reviewed matrix lives in ``plan_capability_matrix.json`` next to this module.
Migration ``0110_entitlement_matrix`` seeds it into ``plan_features``;
the entitlement resolver also applies it as a lower bound so a missing row, a
stale database cell or an admin typo cannot silently widen a plan.

An administrator may narrow a plan below this baseline (for example, disable
collaboration during an incident) and may grant a specific account an audited
per-user override. Widening a plan above the baseline is rejected by
``set_matrix_cell`` and must instead be reviewed by changing this file.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

_MATRIX_PATH = Path(__file__).with_name("plan_capability_matrix.json")


class CapabilityBaselineDenied(ValueError):
    """A matrix write tried to enable a capability the reviewed baseline denies."""


@lru_cache(maxsize=1)
def _matrix() -> dict:
    return json.loads(_MATRIX_PATH.read_text(encoding="utf-8"))


@lru_cache(maxsize=1)
def denied_by_family() -> dict[str, frozenset[str]]:
    """Return {family: denied capability keys} from the reviewed matrix."""
    families = _matrix()["families"]
    return {family: frozenset(values.get("denied", ())) for family, values in families.items()}


@lru_cache(maxsize=1)
def sku_families() -> dict[str, str]:
    """Return the concrete SKU -> family mapping used by the matrix seed."""
    return dict(_matrix()["sku_families"])


def family_for_plan_key(plan_key: str | None) -> str:
    """Resolve a concrete SKU (or family key) to its documented family."""
    normalized = (plan_key or "free").strip().lower()
    mapping = sku_families()
    if normalized in mapping:
        return mapping[normalized]
    return normalized if normalized in denied_by_family() else "free"


def baseline_allows(plan_key: str | None, feature_key: str) -> bool:
    """Whether the reviewed launch baseline grants ``feature_key`` to ``plan_key``.

    Ancestor controls are included: denying ``ats_deep`` also denies its D20/D21
    children even though only the parent is named in the JSON document.
    """
    family = family_for_plan_key(plan_key)
    denied = denied_by_family().get(family, frozenset())
    try:
        from .feature_registry import feature_ancestry

        if any(item.key in denied for item in feature_ancestry(feature_key)):
            return False
    except (ImportError, ValueError):
        return feature_key not in denied
    return True


def require_baseline_allows(plan_key: str, feature_key: str) -> None:
    """Raise when an admin tries to widen a plan above the reviewed baseline."""
    if not baseline_allows(plan_key, feature_key):
        raise CapabilityBaselineDenied(
            f"The reviewed entitlement baseline does not grant {feature_key!r} to "
            f"{plan_key!r}. Update backend/app/core/plan_capability_matrix.json in a "
            "reviewed change, or grant the specific account an audited override."
        )


def documented_matrix_document() -> dict:
    """Return a defensive copy for docs/tests/audit tooling."""
    return json.loads(_MATRIX_PATH.read_text(encoding="utf-8"))
