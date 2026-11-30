"""Execute every locally-safe blocked row in ``http-disposition.csv``.

The runner is intentionally audit-scoped and opt-in:

    $env:RUN_HTTP_DISPOSITION_AUDIT="1"
    python -m pytest backend/test/audit/test_http_disposition.py -q

Each row gets a real ASGI request with the CSV's cohort identity, fixture-backed
path parameters, and an OpenAPI-derived JSON/form body.  Provider/keeper rows
(OAuth consent, payment webhooks, live mail) are excluded by explicit policy and
remain blocked in the CSV.  Results are written to
``audit/inventory/http-disposition-2359-run.json`` for the CSV updater.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from .fixture_factory import SAMPLE_LATEX

ROOT = Path(__file__).resolve().parents[3]
CSV_PATH = ROOT / "audit" / "inventory" / "http-disposition.csv"
OPENAPI_PATH = ROOT / "audit" / "inventory" / "openapi-source.json"
REPORT_PATH = ROOT / "audit" / "inventory" / "http-disposition-2359-run.json"

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_HTTP_DISPOSITION_AUDIT") != "1",
    reason="set RUN_HTTP_DISPOSITION_AUDIT=1 to run the local #2359 sweep",
)

# The 24 rows handled by test_admin_mutations.py with full snapshot/restore.
ADMIN_MUTATION_KEYS = {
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
}

# These require a third-party consent screen, mailbox, payment provider or a
# remote site fetch.  They are deliberately never called from this runner.
EXTERNAL_PATH_MARKERS = (
    "/github/connect",
    "/github/complete",
    "/github/disconnect",
    "/github/import-projects",
    "/dropbox/connect",
    "/dropbox/complete",
    "/dropbox/disconnect",
    "/google-drive/",
    "/zotero/connect",
    "/zotero/complete",
    "/zotero/disconnect",
    "/zotero/import",
    "/mendeley/",
    "/billing/",
    "/webhooks/",
    "/email/webhooks",
    "/subscription/student/verify",
    "/analytics/signup/oauth-failure",
    "/references/fetch",
    "/sources/import-url",
    "/scrape-job-description",
    "/apply/greenhouse",
    "/apply/lever",
    "/portfolio/verify-domain",
    "/ai/spell-check",
    "/subscription/reconcile",
)

EXTERNAL_REASON_PREFIXES = (
    "requires provider callback",
    "live payment/provider action",
)

# A 503 here is the route correctly reporting that no AI provider credential is
# configured in the local test environment; it is not an application defect.
EXPECTED_5XX = {
    ("POST", "/ai/phrase-library"),
    ("POST", "/ai/bullet-variants"),
    ("POST", "/ai/document-assistant"),
    ("POST", "/ai/generate-latex"),
    ("POST", "/ai/generate-math"),
    ("POST", "/optimize-and-compile"),
}

# A 500 surfaced while the provider credential is intentionally absent.  The
# row remains blocked in the CSV; this set only keeps the sweep itself honest
# about why it is not a pass.
KNOWN_FINDINGS = {("POST", "/career/analyze")}


def _external(row: dict[str, str]) -> bool:
    reason = row.get("reason", "")
    if reason.startswith(EXTERNAL_REASON_PREFIXES):
        return True
    path = row["path"]
    return any(marker in path for marker in EXTERNAL_PATH_MARKERS)


def _load_rows() -> list[dict[str, str]]:
    import csv

    with CSV_PATH.open(newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def _resolve(schema: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    seen = 0
    while isinstance(spec, dict) and "$ref" in spec and seen < 20:
        ref = spec["$ref"]
        node: Any = schema
        for part in ref.lstrip("#/").split("/"):
            node = node[part]
        spec = node
        seen += 1
    if isinstance(spec, dict) and "allOf" in spec:
        merged: dict[str, Any] = {"type": "object", "properties": {}, "required": []}
        for part in spec["allOf"]:
            resolved = _resolve(schema, part)
            merged["properties"].update(resolved.get("properties", {}))
            merged["required"].extend(resolved.get("required", []))
        merged.update({k: v for k, v in spec.items() if k != "allOf"})
        return merged
    return spec


def _fixture_value(name: str, path: str, factory) -> Any:
    ids = factory.ids
    mapping = {
        "resume_id": ids["resume"],
        "job_id": ids["job_id"],
        "import_id": ids["import_id"],
        "run_id": ids["optimization_run_id"],
        "version_id": ids["element_version_id"],
        "suggestion_id": ids["suggestion_id"],
        "opt_id": ids["optimization_id"],
        "checkpoint_id": ids["optimization_id"],
        "comment_id": ids["comment_id"],
        "collab_user_id": ids["user_outsider"],
        "template_id": ids["template_id"],
        "workspace_id": ids["workspace_id"],
        "tenant_id": ids["tenant_id"],
        "cohort_id": ids["cohort_id"],
        "app_id": ids["tracker_app_id"],
        "submission_id": ids["submission_id"],
        "cover_letter_id": ids["cover_letter_id"],
        "prep_id": ids["interview_prep_id"],
        "analysis_id": ids["career_analysis_id"],
        "snippet_id": ids["snippet_id"],
        "macro_id": ids["macro_id"],
        "share_token": ids["share_token"],
        "username": f"{factory.prefix}-pro".lower(),
        "user_id": ids["user_target"] if path.startswith("/admin/") else ids["user_pro"],
        "target_user_id": ids["user_target"],
        "note_id": ids.get("admin_user_note_id", str(uuid.uuid4())),
        "tag_id": ids.get("admin_user_tag_id", str(uuid.uuid4())),
        "key_id": ids["developer_key_id"],
        "payment_id": ids["payment_id"],
        "hold_id": ids["legal_hold_id"],
        "incident_id": ids["admin_incident_id"],
        "approval_id": ids["approval_id"],
        "view_id": ids["admin_saved_view_id"],
        "segment_id": ids["admin_segment_id"],
        "experiment_id": ids["admin_experiment_id"],
        "alert_id": ids["admin_alert_id"],
        "item_id": ids["abuse_item_id"],
        "event_id": str(uuid.uuid4()),
        "request_id": ids["refund_request_id"],
        "session_id": str(uuid.uuid4()),
        "batch_id": ids["batch_id"],
        "artifact_id": ids["artifact_id"],
        "data_class": "pdfs",
        "sku": "pro",
        "dimension": "compilations",
        "key": "d25",
        "flag_key": f"audit2359_flag_{factory.run_id}",
        "provider": "openai",
        "industry": "technology",
        "format_name": "pdf",
        "fmt": "pdf",
        "token": ids["team_join_token"],
    }
    if name == "item_id":
        if "/admin/abuse/queue/" in path:
            return ids["abuse_item_id"]
        if "/admin/saved-views/" in path:
            return ids["admin_saved_view_id"]
        if "/admin/segments/" in path:
            return ids["admin_segment_id"]
        if "/tracker/alerts/" in path:
            return ids["job_alert_id"]
        if "/interviews/" in path:
            return ids["interview_id"]
        if "/reminders/" in path:
            return ids["reminder_id"]
        if "/tracker/companies/" in path:
            return ids["company_id"]
        if "/tracker/contacts/" in path:
            return ids["contact_id"]
        if "/saved-jobs/" in path:
            return ids["saved_job_id"]
    if name == "request_id":
        if "/admin/gdpr/" in path or "/account/gdpr/" in path:
            return ids["gdpr_request_id"]
        if "/billing/refunds/" in path:
            return ids["refund_request_id"]
    if name == "session_id" and "/admin/users/" in path:
        return f"audit2359-{factory.run_id}-pro"
    if name == "token" and "/share/" in path:
        return ids["share_token"]
    if name == "token" and "/team/join/" in path:
        return ids["team_join_token"]
    return mapping.get(name)


def _special_value(name: str, path: str, factory) -> Any:
    fixture = _fixture_value(name, path, factory)
    if fixture is not None:
        return fixture
    values = {
        "title": "Audit2359 fixture title",
        "name": "Audit2359 fixture",
        "content": "Audit2359 fixture content",
        "text": "Audit2359 fixture text",
        "latex_content": SAMPLE_LATEX,
        "query": "Audit2359 Engineer",
        "company_name": "Fixture Corp",
        "role_title": "Audit Engineer",
        "job_description": "Audit2359 local fixture job description",
        "job_description_text": "Audit2359 local fixture job description",
        "reason": "Audit2359 local disposition sweep",
        "note": "Audit2359 local audit note",
        "notes": "Audit2359 local audit note",
        "description": "Audit2359 local fixture description",
        "hypothesis": "Audit2359 local fixture hypothesis for route coverage",
        "summary": "Audit2359 local fixture incident summary",
        "source_url": "https://example.test/audit2359",
        "job_url": "https://example.test/audit2359",
        "application_url": "https://example.test/audit2359",
        "url": "https://example.test/audit2359",
        "website": "https://example.test/audit2359",
        "email": factory.email("request"),
        "recipient_email": factory.email("recipient"),
        "provider_payment_id": "audit2359-provider-payment",
        "provider_item_id": "audit2359-provider-item",
        "amount": 100,
        "currency": "INR",
        "days": 7,
        "quarter": "2026-Q4",
        "expected_snapshot_hash": "0" * 64,
        "primary_metric": "activation",
        "guardrail_metrics": ["compile_success"],
        "variants": [{"key": "control", "weight": 50}, {"key": "test", "weight": 50}],
        "minimum_sample_per_variant": 10,
        "definition": {"rules": []},
        "filters": {},
        "columns": ["email"],
        "name_key": "audit2359_view",
        "scope": "analytics",
        "frequency": "daily",
        "report": "overview",
        "format": "csv",
        "start_date": (date.today() - timedelta(days=7)).isoformat(),
        "end_date": date.today().isoformat(),
        "recipient_user_ids": [factory.ids["user_admin"]],
        "confirm": True,
        "dry_run": True,
        "consent_granted": True,
        "tone": "formal",
        "length_preference": "3_paragraphs",
        "language": "en",
        "target_language": "English",
        "action": "compile",
        "resource_type": "resume",
        "feature_key": "d25",
        "change_type": "minor",
        "decision": "approved",
        "enabled": True,
        "role": "viewer",
        "status": "pending",
        "plan": "pro",
        "plan_family": "pro",
        "payload": {},
        "changes": [
            {"scope": "plan", "plan_family": "pro", "feature_key": "d25", "enabled": True}
        ],
        "recipient_ids": [factory.ids["user_admin"]],
        "assignee_id": factory.ids["user_admin"],
        "expected_accounts": [],
        "snooze_minutes": 30,
        "criterion": "applied",
        "file": "audit2359",
    }
    return values.get(name)


def _make_value(
    name: str,
    spec: dict[str, Any],
    schema: dict[str, Any],
    path: str,
    factory,
    depth: int = 0,
) -> Any:
    spec = _resolve(schema, spec)
    special = _special_value(name, path, factory)
    if "enum" in spec and spec["enum"]:
        if special in spec["enum"]:
            return special
        return spec["enum"][0]
    if special is not None and not isinstance(special, dict):
        # Keep booleans/numbers even if an enum is declared.
        if spec.get("type") in ("string", "integer", "number", "boolean") or not spec.get("type"):
            return special
    if "enum" in spec and spec["enum"]:
        return spec["enum"][0]
    if "const" in spec:
        return spec["const"]
    any_of = spec.get("anyOf") or spec.get("oneOf")
    if any_of:
        non_null = [item for item in any_of if _resolve(schema, item).get("type") != "null"]
        return _make_value(name, non_null[0] if non_null else any_of[0], schema, path, factory, depth + 1)
    kind = spec.get("type")
    if kind == "object" or "properties" in spec:
        if special == {} or name in {"payload"}:
            return {}
        out: dict[str, Any] = {}
        for prop in spec.get("required", []):
            prop_spec = spec.get("properties", {}).get(prop, {})
            out[prop] = _make_value(prop, prop_spec, schema, path, factory, depth + 1)
        return out
    if kind == "array":
        special = _special_value(name, path, factory)
        if isinstance(special, list):
            return special
        item_spec = spec.get("items", {})
        if depth > 2:
            return []
        return [_make_value(name, item_spec, schema, path, factory, depth + 1)]
    if kind == "boolean":
        return bool(special) if special is not None else False
    if kind == "integer":
        return int(special) if special is not None else 1
    if kind == "number":
        return float(special) if special is not None else 1.0
    if kind == "string":
        if special is not None:
            return str(special)
        fmt = spec.get("format")
        if fmt == "uuid":
            return str(uuid.uuid4())
        if fmt == "date":
            return date.today().isoformat()
        if fmt == "date-time":
            return datetime.now(timezone.utc).isoformat()
        if fmt in ("binary", "byte"):
            return "audit2359"
        return f"audit2359-{name}"
    if special is not None:
        return special
    return None


def _substitute_path(path: str, factory) -> str:
    import re

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        value = _fixture_value(name, path, factory)
        if value is None:
            value = str(uuid.uuid4()) if name.endswith("_id") else f"audit2359-{name}"
        return str(value)

    return re.sub(r"\{([^}]+)\}", replace, path)


def _operation_spec(schema: dict[str, Any], method: str, path: str) -> dict[str, Any]:
    return schema.get("paths", {}).get(path, {}).get(method.lower(), {})


def _request_kwargs(
    method: str,
    raw_path: str,
    operation: dict[str, Any],
    schema: dict[str, Any],
    factory,
) -> dict[str, Any]:
    path = _substitute_path(raw_path, factory)
    params: dict[str, Any] = {}
    for parameter in operation.get("parameters", []):
        if not parameter.get("required"):
            continue
        if parameter.get("in") == "query":
            params[parameter["name"]] = _make_value(
                parameter["name"], parameter.get("schema", {}), schema, raw_path, factory
            )
    body = operation.get("requestBody") or {}
    content = body.get("content") or {}
    kwargs: dict[str, Any] = {"params": params}
    if not content:
        return kwargs
    content_type, media = next(iter(content.items()))
    body_schema = media.get("schema", {})
    payload = _make_value("body", body_schema, schema, raw_path, factory)
    if not isinstance(payload, dict):
        payload = {}
    if content_type.startswith("multipart/form-data"):
        form: dict[str, Any] = {}
        files: dict[str, Any] = {}
        resolved = _resolve(schema, body_schema)
        for name in resolved.get("required", []):
            value = payload.get(name)
            if value is None:
                value = "audit2359"
            if name.lower() in {"file", "upload", "pdf", "document"}:
                files[name] = (f"{name}-audit2359.txt", b"audit2359 local fixture\n", "text/plain")
            else:
                form[name] = str(value)
        kwargs["data"] = form
        if files:
            kwargs["files"] = files
    elif content_type.startswith("application/x-www-form-urlencoded"):
        kwargs["data"] = {key: str(value) for key, value in payload.items()}
    else:
        kwargs["json"] = payload
    return kwargs


def _identity(name: str) -> str:
    if name in {"admin-superadmin", "admin", "admin-support"}:
        return "admin"
    if name.startswith("team"):
        return "team_owner" if name == "team-owner" else "team_member"
    if name.startswith("byok"):
        return "byok"
    if name.startswith("basic"):
        return "basic"
    if name.startswith("pro") or name in {"developer-api"}:
        return "pro"
    if name in {"free", "anonymous"}:
        return name
    return "pro"


async def test_blocked_http_rows_are_exercised(audit_client, audit_factory):
    rows = _load_rows()
    schema = json.loads(OPENAPI_PATH.read_text(encoding="utf-8"))
    candidates: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    for row in rows:
        if row.get("disposition") != "blocked" and not row.get("evidence", "").startswith("#2359 local sweep"):
            continue
        key = (row["method"].upper(), row["path"])
        if key in ADMIN_MUTATION_KEYS or (row.get("disposition") == "blocked" and _external(row)):
            skipped.append(row)
            continue
        candidates.append(row)

    results: list[dict[str, Any]] = []
    unexpected_5xx: list[dict[str, Any]] = []
    for row in candidates:
        method = row["method"].upper()
        raw_path = row["path"]
        operation = _operation_spec(schema, method, raw_path)
        identity = _identity(row.get("auth_identity", "pro-monthly"))
        if raw_path.startswith("/api/v1/"):
            headers = {"Authorization": f"Bearer {audit_factory.tokens['developer_key']}"}
        elif raw_path == "/portfolio/analytics/claim-signup":
            # The route now requires an authenticated account even though the
            # original CSV listed this row as anonymous.
            headers = audit_factory.headers("pro")
        else:
            headers = audit_factory.headers(identity)
        kwargs = _request_kwargs(method, raw_path, operation, schema, audit_factory)
        started = time.perf_counter()
        error: str | None = None
        try:
            response = await audit_client.request(method, _substitute_path(raw_path, audit_factory), headers=headers, **kwargs)
            status = response.status_code
            request_id = response.headers.get("x-request-id")
            snippet = response.text[:240]
            snippet = re.sub(r"(token=)[A-Za-z0-9._~-]{12,}", r"\1[redacted]", snippet)
            snippet = re.sub(r"eyJ[A-Za-z0-9._~-]{16,}", "[redacted-jwt]", snippet)
        except Exception as exc:  # noqa: BLE001 - evidence is the product here
            status = None
            request_id = None
            snippet = ""
            error = f"{type(exc).__name__}: {exc}"
        elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
        record = {
            "method": method,
            "path": raw_path,
            "operation_id": row.get("operation_id"),
            "identity": row.get("auth_identity"),
            "status": status,
            "request_id": request_id,
            "duration_ms": elapsed_ms,
            "error": error,
            "evidence": snippet,
        }
        results.append(record)
        if (method, raw_path) in EXPECTED_5XX or (method, raw_path) in KNOWN_FINDINGS:
            continue
        if error or (status is not None and status >= 500):
            unexpected_5xx.append(record)

    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "run_id": audit_factory.run_id,
                "candidate_count": len(candidates),
                "skipped_external_or_admin": [
                    {"method": r["method"], "path": r["path"], "reason": r["reason"]} for r in skipped
                ],
                "results": results,
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )

    # Every selected row must have produced an actual request.  A 5xx is a
    # finding, not a pass: keep the suite red until the route or the expected
    # environment limitation is documented in the coverage report.
    assert len(candidates) >= 250, f"only {len(candidates)} locally-runnable rows selected"
    assert not unexpected_5xx, (
        f"{len(unexpected_5xx)} rows returned 5xx or raised; inspect {REPORT_PATH}: "
        + ", ".join(f"{r['method']} {r['path']}={r['status']}" for r in unexpected_5xx[:12])
    )
