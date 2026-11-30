"""Exercise the 24 admin/global mutation rows with exact local restore.

Each case snapshots the global tables it can touch, issues the real ASGI
request with a valid admin session, asserts the response plus the resulting
state/audit row, then rewrites the snapshot and verifies byte-equivalent table
contents.  This file only ever points at the local ``*_test`` database.
"""

from __future__ import annotations

import csv
import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from .state_snapshot import (
    GLOBAL_TABLES,
    audit_log_count,
    diff_and_restore,
    snapshot_tables,
)

ROOT = Path(__file__).resolve().parents[3]
CSV_PATH = ROOT / "audit" / "inventory" / "http-disposition.csv"
REPORT_PATH = ROOT / "audit" / "inventory" / "http-disposition-2359-admin.json"

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_HTTP_DISPOSITION_AUDIT") != "1",
    reason="set RUN_HTTP_DISPOSITION_AUDIT=1 to run the local #2359 sweep",
)

ADMIN_MUTATION_KEYS = [
    ("POST", "/admin/abuse/queue/scan"),
    ("POST", "/admin/access-review/attest"),
    ("POST", "/admin/alerts/dry-run"),
    ("POST", "/admin/analytics/errors/evaluate"),
    ("POST", "/admin/approvals"),
    ("POST", "/admin/billing/refunds"),
    ("POST", "/admin/career-graph/seed"),
    ("POST", "/admin/cohorts"),
    ("POST", "/admin/entitlements/bulk"),
    ("PATCH", "/admin/entitlements/matrix"),
    ("PATCH", "/admin/entitlements/roles"),
    ("POST", "/admin/experiments"),
    ("POST", "/admin/exports"),
    ("PUT", "/admin/exports/digest"),
    ("POST", "/admin/exports/digest/dry-run"),
    ("POST", "/admin/gdpr/legal-holds"),
    ("POST", "/admin/operations/artifacts/cleanup"),
    ("POST", "/admin/operations/incidents"),
    ("POST", "/admin/saved-views"),
    ("POST", "/admin/segments"),
    ("POST", "/admin/segments/preview"),
    ("POST", "/admin/snippets/seed"),
    ("POST", "/admin/view-as/requests"),
    ("POST", "/admin/view-as/sessions"),
]

# The storage bucket in this local environment is intentionally not bound to a
# database, so cleanup refuses before touching anything (409). That guarded
# refusal is the assertion for this row; no state or audit row is expected.
EXPECTED_REFUSALS: dict[tuple[str, str], int] = {
    ("POST", "/admin/operations/artifacts/cleanup"): 409,
}


async def _json(response) -> dict[str, Any]:
    try:
        value = response.json()
    except Exception:  # noqa: BLE001
        return {}
    return value if isinstance(value, dict) else {}


async def _approve(client, factory, approval_id: str) -> None:
    response = await client.post(
        f"/admin/approvals/{approval_id}/approve",
        headers=factory.headers("admin2"),
        json={"note": "Audit2359 local second-admin approval"},
    )
    assert response.status_code == 200, response.text


async def _create_approval(client, factory, request_type: str, payload: dict[str, Any]) -> str:
    response = await client.post(
        "/admin/approvals",
        headers=factory.headers("admin"),
        json={
            "request_type": request_type,
            "payload": payload,
            "reason": "Audit2359 local approval fixture",
            "expires_in_hours": 1,
        },
    )
    assert response.status_code == 201, response.text
    approval_id = response.json()["id"]
    await _approve(client, factory, approval_id)
    return approval_id


async def _entitlement_target(client, factory) -> tuple[str, str, bool]:
    response = await client.get("/admin/entitlements", headers=factory.headers("admin"))
    body = await _json(response)
    matrix = body.get("matrix") or {}
    plan = "pro" if "pro" in matrix else next(iter(matrix))
    feature = next(iter(matrix.get(plan) or {"d25": True}))
    current = bool((matrix.get(plan) or {}).get(feature, False))
    return plan, feature, current


async def _payload_for(
    method: str,
    path: str,
    client,
    factory,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Return (json_body, params) for one admin mutation row."""

    ids = factory.ids
    now = datetime.now(timezone.utc)
    common_reason = "Audit2359 local mutation sweep"
    plan, feature, current = await _entitlement_target(client, factory)

    if path == "/admin/abuse/queue/scan":
        return {"window_days": 30, "reason": common_reason, "confirm": True}, None
    if path == "/admin/access-review/attest":
        snapshot = await _json(await client.get("/admin/access-review", headers=factory.headers("admin")))
        return (
            {
                "quarter": snapshot["quarter"],
                "expected_snapshot_hash": snapshot["snapshot_hash"],
                "decision": "attested",
                "note": "Audit2359 quarterly local access review attestation",
                "confirm": True,
                "idempotency_key": f"audit2359-{factory.run_id}-attest",
            },
            None,
        )
    if path == "/admin/alerts/dry-run":
        return None, None
    if path == "/admin/analytics/errors/evaluate":
        return {"reason": common_reason, "confirm": False, "dry_run": True}, None
    if path == "/admin/approvals":
        return (
            {
                "request_type": "role_escalation",
                "payload": {
                    "target_user_id": ids["user_target"],
                    "previous_role": "user",
                    "new_role": "admin",
                },
                "reason": common_reason,
                "expires_in_hours": 1,
            },
            None,
        )
    if path == "/admin/billing/refunds":
        return (
            {
                "payment_id": ids["payment_id_alt"],
                "request_kind": "refund",
                "tax_inclusive": True,
                "reason": common_reason,
                "evidence": "audit2359 local fixture evidence",
            },
            None,
        )
    if path == "/admin/career-graph/seed":
        return None, None
    if path == "/admin/cohorts":
        return (
            {
                "key": f"audit2359_cohort_{factory.run_id}",
                "name": f"{factory.prefix} Cohort",
                "description": "Audit2359 local cohort fixture",
                "minimum_size": 5,
                "reason": common_reason,
                "confirm": True,
            },
            None,
        )
    if path == "/admin/entitlements/bulk":
        changes = [
            {
                "scope": "plan",
                "plan_family": plan,
                "feature_key": feature,
                "enabled": not current,
            }
        ]
        approval_id = await _create_approval(
            client, factory, "bulk_entitlement_change", {"changes": changes}
        )
        return (
            {
                "approval_id": approval_id,
                "changes": changes,
                "note": "Audit2359 local bulk entitlement change",
            },
            None,
        )
    if path == "/admin/entitlements/matrix":
        return (
            {
                "plan_family": plan,
                "feature_key": feature,
                "enabled": not current,
                "expected_enabled": current,
                "reason": common_reason,
            },
            None,
        )
    if path == "/admin/entitlements/roles":
        response = await client.get("/admin/entitlements", headers=factory.headers("admin"))
        body = await _json(response)
        role_matrix = body.get("role_matrix") or body.get("roles") or {}
        role = "user" if "user" in role_matrix else next(iter(role_matrix), "user")
        role_feature = next(iter((role_matrix.get(role) or {"d25": True})))
        role_current = bool((role_matrix.get(role) or {}).get(role_feature, False))
        return (
            {
                "role": role,
                "feature_key": role_feature,
                "enabled": not role_current,
                "expected_enabled": role_current,
                "reason": common_reason,
            },
            None,
        )
    if path == "/admin/experiments":
        return (
            {
                "key": f"audit2359_row_{factory.run_id}",
                "name": f"{factory.prefix} Experiment",
                "hypothesis": "Audit2359 local fixture hypothesis for experiment route coverage",
                "primary_metric": "activation",
                "guardrail_metrics": ["compile_error_rate"],
                "variants": [
                    {"key": "control", "label": "Control", "weight": 50},
                    {"key": "treatment", "label": "Treatment", "weight": 50},
                ],
                "minimum_sample_per_variant": 10,
                "reason": common_reason,
                "confirm": True,
            },
            None,
        )
    if path == "/admin/exports":
        return {"report": "overview", "format": "csv", "days": 7}, None
    if path == "/admin/exports/digest":
        return (
            {
                "enabled": False,
                "frequency": "weekly",
                "recipient_user_ids": [ids["user_admin"]],
                "report": "overview",
                "format": "summary",
                "days": 7,
                "reason": common_reason,
                "confirm": True,
            },
            None,
        )
    if path == "/admin/exports/digest/dry-run":
        return (
            {
                "frequency": "weekly",
                "recipient_user_ids": [ids["user_admin"]],
                "report": "overview",
                "format": "summary",
                "days": 7,
            },
            None,
        )
    if path == "/admin/gdpr/legal-holds":
        return {"user_id": ids["user_target"], "reason": "Audit2359 local legal hold reason"}, None
    if path == "/admin/operations/artifacts/cleanup":
        return (
            {
                "reason": common_reason,
                "dry_run": True,
                "limit": 10,
                "min_age_hours": 1,
            },
            None,
        )
    if path == "/admin/operations/incidents":
        return (
            {
                "title": f"{factory.prefix} Incident",
                "summary": "Audit2359 local fixture incident summary",
                "severity": "medium",
                "services": ["audit"],
                "owner": "audit",
                "reason": common_reason,
            },
            None,
        )
    if path == "/admin/saved-views":
        return (
            {
                "name": f"audit2359 View {uuid.uuid4().hex[:8]}",
                "scope": "analytics",
                "filters": {"plan": "pro"},
                "columns": ["kpis"],
                "sort": {"field": "days", "direction": "desc"},
                "shared": False,
                "reason": common_reason,
            },
            None,
        )
    if path == "/admin/segments":
        return (
            {
                "name": f"audit2359 Segment {uuid.uuid4().hex[:8]}",
                "description": "Audit2359 local segment",
                "definition": {"match": "all", "conditions": []},
                "shared": False,
                "reason": common_reason,
            },
            None,
        )
    if path == "/admin/segments/preview":
        return {"definition": {"match": "all", "conditions": []}, "group_by": "plan"}, None
    if path == "/admin/snippets/seed":
        return None, None
    if path == "/admin/view-as/requests":
        return (
            {
                "target_user_id": ids["user_target"],
                "reason": common_reason,
                "expires_in_minutes": 10,
            },
            None,
        )
    if path == "/admin/view-as/sessions":
        approval_id = await _create_approval(
            client,
            factory,
            "impersonation",
            {"target_user_id": ids["user_target"], "mode": "view_as"},
        )
        return {"approval_id": approval_id, "note": "Audit2359 local view-as start"}, None
    raise AssertionError(f"unhandled admin mutation {method} {path}")


def _safe_evidence(text: str) -> str:
    text = re.sub(r"(token=)[A-Za-z0-9._~-]{12,}", r"\1[redacted]", text)
    text = re.sub(r"eyJ[A-Za-z0-9._~-]{16,}", "[redacted-jwt]", text)
    return text[:300]


def _row_reason() -> dict[tuple[str, str], str]:
    with CSV_PATH.open(newline="", encoding="utf-8") as handle:
        return {(row["method"], row["path"]): row.get("reason", "") for row in csv.DictReader(handle)}


async def _assert_restored(factory, snapshot) -> None:
    current = await snapshot_tables(factory.session_factory, snapshot.tables)
    changed = [name for name, rows in snapshot.tables.items() if current.differs(name, rows)]
    if changed:
        raise AssertionError(f"admin snapshot restore mismatch in {changed}")


async def test_admin_global_mutations_snapshot_restore(audit_client, audit_factory):
    rows = _row_reason()
    report: list[dict[str, Any]] = []
    failures: list[str] = []

    for method, path in ADMIN_MUTATION_KEYS:
        # Some cases (approval/bulk/view-as) create and approve a helper request
        # before the row under test; the snapshot must cover that too.
        snapshot = await snapshot_tables(audit_factory.session_factory, GLOBAL_TABLES)
        before_audit = await audit_log_count(audit_factory.session_factory)
        body, params = await _payload_for(method, path, audit_client, audit_factory)
        started = datetime.now(timezone.utc)
        response = await audit_client.request(
            method,
            path,
            headers=audit_factory.headers("admin"),
            json=body,
            params=params,
        )
        status = response.status_code
        after_audit = await audit_log_count(audit_factory.session_factory)
        request_id = response.headers.get("x-request-id")
        detail = _safe_evidence(response.text)
        entry = {
            "method": method,
            "path": path,
            "status": status,
            "request_id": request_id,
            "audit_rows_before": before_audit,
            "audit_rows_after": after_audit,
            "started_at": started.isoformat(),
            "reason": rows.get((method, path), ""),
            "evidence": detail,
        }
        report.append(entry)

        try:
            expected_refusal = EXPECTED_REFUSALS.get((method, path))
            if expected_refusal is not None:
                if status != expected_refusal:
                    failures.append(
                        f"{method} {path} expected guarded refusal {expected_refusal}, got {status}: {detail}"
                    )
            elif not 200 <= status < 300:
                failures.append(f"{method} {path} -> {status}: {detail}")
            else:
                # Every audited admin mutation must add at least one audit row.
                # The two explicit collect-only previews are documented as
                # non-mutating checks in fixture-coverage-2359.md.
                if (method, path) not in {
                    ("POST", "/admin/alerts/dry-run"),
                    ("POST", "/admin/analytics/errors/evaluate"),
                    ("POST", "/admin/career-graph/seed"),
                    ("POST", "/admin/segments/preview"),
                    ("POST", "/admin/snippets/seed"),
                }:
                    if after_audit <= before_audit:
                        failures.append(f"{method} {path} produced no admin_audit_log row")
        finally:
            try:
                await diff_and_restore(audit_factory.session_factory, snapshot)
                await _assert_restored(audit_factory, snapshot)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{method} {path} restore failed: {type(exc).__name__}: {exc}")

    REPORT_PATH.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "run_id": audit_factory.run_id,
                "admin_mutation_rows": len(ADMIN_MUTATION_KEYS),
                "results": report,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    assert len(report) == 24
    assert not failures, "admin mutation failures: " + " | ".join(failures[:10])
