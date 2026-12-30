"""Tenant branding completion checklist and aggregate adoption report (#2154).

Both the tenant-admin checklist and the platform-admin aggregate use the one
definition below:

* ``logo_url`` is complete when a non-empty logo URL is stored.
* ``primary_color`` is complete when a non-empty primary color is stored.
* ``custom_domain`` is complete only when a hostname is configured **and** DNS
  ownership verification has succeeded (``domain_verified_at`` is present).
  ``configured`` and ``verified`` are exposed separately so an unverified
  hostname is visible without being counted as complete.

The platform report is aggregate-only. The query selects only the plan id and
the three completion predicates; tenant ids, names, owner emails, slugs, logo
URLs and custom domains never enter the response. Groups below five active
tenants are suppressed, and if the combined suppressed population would be
below five, additional smallest visible plan groups are withheld so totals
cannot be subtracted to recover a suppressed group. Overall totals are withheld
whenever fewer than five active tenants exist.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import models
from .analytics_definitions import exclude_internal_user

MIN_GROUP_SIZE = 5
TOTAL_FIELDS = 3
BRANDING_FIELDS: tuple[str, ...] = ("logo_url", "primary_color", "custom_domain")

BRANDING_DEFINITIONS: dict[str, str] = {
    "logo_url": "Logo URL is set to a non-empty public HTTPS URL.",
    "primary_color": "Primary brand color is set.",
    "custom_domain": (
        "Custom domain is configured and DNS ownership is verified "
        "(domain_verified_at is recorded)."
    ),
}
BRANDING_NOTES: tuple[str, ...] = (
    "last_updated records tenant creation, the most recent actual change to "
    "logo_url, primary_color or custom_domain, or a custom-domain verification "
    "status change; name-only, identical-value and active-only updates do not "
    "change it.",
)


def _clean_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _as_utc(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _iso(value: Any) -> str | None:
    normalized = _as_utc(value)
    return normalized.isoformat() if normalized is not None else None


def _status_from_values(
    logo_url: Any,
    primary_color: Any,
    custom_domain: Any,
    domain_verified_at: Any,
) -> dict[str, dict[str, Any]]:
    logo_complete = bool(_clean_text(logo_url))
    color_complete = bool(_clean_text(primary_color))
    domain_configured = bool(_clean_text(custom_domain))
    domain_verified = _as_utc(domain_verified_at) is not None
    return {
        "logo_url": {"complete": logo_complete, "configured": logo_complete},
        "primary_color": {"complete": color_complete, "configured": color_complete},
        "custom_domain": {
            "complete": domain_configured and domain_verified,
            "configured": domain_configured,
            "verified": domain_verified,
        },
    }


def _field_status(tenant: Any) -> dict[str, dict[str, Any]]:
    return _status_from_values(
        getattr(tenant, "logo_url", None),
        getattr(tenant, "primary_color", None),
        getattr(tenant, "custom_domain", None),
        getattr(tenant, "domain_verified_at", None),
    )


def branding_summary(tenant: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Return the tenant-admin completion checklist for one tenant."""

    fields = _field_status(tenant)
    completed_fields = [
        field for field in BRANDING_FIELDS if fields[field]["complete"]
    ]
    missing_fields = [
        field for field in BRANDING_FIELDS if not fields[field]["complete"]
    ]
    generated_at = _as_utc(now) or datetime.now(timezone.utc)
    return {
        "definitions": dict(BRANDING_DEFINITIONS),
        "fields": fields,
        "completed_fields": completed_fields,
        "missing_fields": missing_fields,
        "completed_count": len(completed_fields),
        "total_fields": TOTAL_FIELDS,
        "completion_percent": round(
            len(completed_fields) / TOTAL_FIELDS * 100, 2
        ),
        "fully_complete": len(completed_fields) == TOTAL_FIELDS,
        "last_updated": _iso(getattr(tenant, "branding_updated_at", None)),
        "notes": list(BRANDING_NOTES),
        "generated_at": generated_at.isoformat(),
    }


# Explicit aliases keep call sites descriptive without duplicating the rules.
tenant_branding_summary = branding_summary
branding_checklist = branding_summary


def _pct(part: int, whole: int) -> float:
    return round(part / whole * 100, 2) if whole else 0.0


def _empty_stats() -> dict[str, Any]:
    return {
        "tenants": 0,
        "fully_complete": 0,
        "complete": {field: 0 for field in BRANDING_FIELDS},
        "configured": {field: 0 for field in BRANDING_FIELDS},
        "verified": {field: 0 for field in BRANDING_FIELDS},
    }


def _add_row(
    stats: dict[str, Any],
    status: dict[str, dict[str, Any]],
) -> None:
    stats["tenants"] += 1
    if all(status[field]["complete"] for field in BRANDING_FIELDS):
        stats["fully_complete"] += 1
    for field in BRANDING_FIELDS:
        if status[field]["complete"]:
            stats["complete"][field] += 1
        if status[field].get("configured"):
            stats["configured"][field] += 1
        if status[field].get("verified"):
            stats["verified"][field] += 1


def _field_payload(
    stats: dict[str, Any],
    field: str,
) -> dict[str, Any]:
    tenants = stats["tenants"]
    complete = stats["complete"][field]
    payload: dict[str, Any] = {
        "complete": complete,
        "incomplete": tenants - complete,
        "complete_percent": _pct(complete, tenants),
        "incomplete_percent": _pct(tenants - complete, tenants),
    }
    if field == "custom_domain":
        configured = stats["configured"][field]
        verified = stats["verified"][field]
        payload.update(
            {
                "configured": configured,
                "configured_percent": _pct(configured, tenants),
                "verified": verified,
                "verified_percent": _pct(verified, tenants),
            }
        )
    return payload


def _bucket(stats: dict[str, Any]) -> dict[str, Any]:
    tenants = stats["tenants"]
    fully_complete = stats["fully_complete"]
    return {
        "tenants": tenants,
        "fields": {
            field: _field_payload(stats, field) for field in BRANDING_FIELDS
        },
        "fully_complete": fully_complete,
        "fully_complete_percent": _pct(fully_complete, tenants),
    }


async def branding_adoption_report(
    db: AsyncSession,
    *,
    include_internal: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Return the platform-admin aggregate branding completion report."""

    generated_at = _as_utc(now) or datetime.now(timezone.utc)
    query = (
        select(
            models.Tenant.plan_id,
            models.Tenant.logo_url,
            models.Tenant.primary_color,
            models.Tenant.custom_domain,
            models.Tenant.domain_verified_at,
        )
        .join(models.User, models.User.id == models.Tenant.owner_id)
        .where(models.Tenant.active.is_(True))
    )
    internal_filter = exclude_internal_user(
        models.Tenant.owner_id, include_internal=include_internal
    )
    if internal_filter is not None:
        query = query.where(internal_filter)

    rows = (await db.execute(query)).all()
    overall = _empty_stats()
    by_plan: dict[str, dict[str, Any]] = {}
    for plan_id, logo_url, primary_color, custom_domain, domain_verified_at in rows:
        plan_key = _clean_text(plan_id) or "unknown"
        status = _status_from_values(
            logo_url, primary_color, custom_domain, domain_verified_at
        )
        plan_stats = by_plan.setdefault(plan_key, _empty_stats())
        _add_row(plan_stats, status)
        _add_row(overall, status)

    total_tenants = overall["tenants"]
    suppressed_overall = total_tenants < MIN_GROUP_SIZE
    plans: list[dict[str, Any]] = []
    visible_keys: list[str] = []
    hidden_tenant_count = 0
    if suppressed_overall:
        hidden_tenant_count = total_tenants
    else:
        for plan_key in sorted(by_plan):
            stats = by_plan[plan_key]
            if stats["tenants"] < MIN_GROUP_SIZE:
                hidden_tenant_count += stats["tenants"]
            else:
                visible_keys.append(plan_key)

        # Complementary suppression: totals include every plan group, so a
        # combined hidden population of 1..4 could be derived by subtracting the
        # visible rows. Withhold the smallest visible groups until the hidden
        # remainder reaches the minimum group size (or no visible row remains).
        while 0 < hidden_tenant_count < MIN_GROUP_SIZE and visible_keys:
            smallest = min(
                visible_keys,
                key=lambda key: (by_plan[key]["tenants"], key),
            )
            visible_keys.remove(smallest)
            hidden_tenant_count += by_plan[smallest]["tenants"]

    for plan_key in visible_keys:
        plans.append(
            {
                "plan_id": plan_key,
                "suppressed": False,
                **_bucket(by_plan[plan_key]),
            }
        )

    suppressed_plan_groups = len(by_plan) - len(plans)
    if suppressed_overall:
        totals = None
    else:
        totals = _bucket(overall)

    return {
        "minimum_group_size": MIN_GROUP_SIZE,
        "generated_at": generated_at.isoformat(),
        "definitions": dict(BRANDING_DEFINITIONS),
        "suppressed": suppressed_overall,
        "suppression": {
            "minimum_group_size": MIN_GROUP_SIZE,
            "totals_suppressed": suppressed_overall,
            "suppressed_plan_groups": suppressed_plan_groups,
            "rule": (
                f"Plan groups with fewer than {MIN_GROUP_SIZE} active tenants are "
                "withheld. If the combined withheld population is below "
                f"{MIN_GROUP_SIZE}, additional smallest visible plan groups are "
                f"withheld until the hidden remainder reaches {MIN_GROUP_SIZE}. "
                "Overall totals are withheld when fewer than "
                f"{MIN_GROUP_SIZE} active tenants exist."
            ),
        },
        "totals": totals,
        "plans": plans,
        "suppressed_plan_groups": suppressed_plan_groups,
        "include_internal": bool(include_internal),
        "privacy": {
            "aggregate_only": True,
            "tenant_identifiers_included": False,
            "tenant_branding_values_included": False,
            "fields_excluded": [
                "tenant id",
                "tenant name",
                "tenant slug",
                "owner email",
                "logo URL value",
                "custom domain value",
            ],
        },
        "notes": [
            "Logo and primary color are complete when a non-empty value is stored.",
            "Custom domain completion requires both a configured hostname and a "
            "recorded DNS verification timestamp.",
            "Only active tenants owned by non-internal accounts are counted by default.",
            "Plan groups may be withheld for minimum group size or complementary "
            "suppression so totals cannot reveal a withheld group.",
            "Last updated records tenant creation or the most recent actual change "
            "to logo URL, primary color, or custom domain; name-only and no-op "
            "saves do not change it.",
            "The report reads the tenants table on each request, so saves are "
            "reflected immediately.",
        ],
    }


class TenantBrandingService:
    """Facade over the shared checklist and aggregate report."""

    def checklist(
        self, tenant: Any, *, now: datetime | None = None
    ) -> dict[str, Any]:
        return branding_summary(tenant, now=now)

    async def adoption_report(
        self,
        db: AsyncSession,
        *,
        include_internal: bool = False,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        return await branding_adoption_report(
            db, include_internal=include_internal, now=now
        )


tenant_branding_service = TenantBrandingService()
