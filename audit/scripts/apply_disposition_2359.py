"""Apply the #2359 local sweep evidence to the HTTP disposition inventories.

Inputs (written by the opt-in audit tests):
  audit/inventory/http-disposition-2359-run.json
  audit/inventory/http-disposition-2359-admin.json

The script never invents evidence: only rows with a recorded status are moved
from ``blocked`` to ``tested``.  Rows that returned a provider-unavailable 5xx
stay blocked with the observed status in the reason.
"""

from __future__ import annotations

import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INVENTORY = ROOT / "audit" / "inventory"
DISPOSITION = INVENTORY / "http-disposition.csv"
HTTP = INVENTORY / "http.csv"
GENERIC_REPORT = INVENTORY / "http-disposition-2359-run.json"
ADMIN_REPORT = INVENTORY / "http-disposition-2359-admin.json"

PROVIDER_UNAVAILABLE = {
    "/ai/bullet-variants": "AI rewriting requires a live LLM provider; local run returned 503",
    "/ai/document-assistant": "AI writing requires a live LLM provider; local run returned 503",
    "/ai/generate-latex": "AI LaTeX generation requires a live LLM provider; local run returned 503",
    "/ai/generate-math": "AI math generation requires a live LLM provider; local run returned 503",
    "/ai/phrase-library": "AI phrase library requires a live LLM provider; local run returned 503",
    "/optimize-and-compile": "LLM provider credential is not configured locally; route returned 503",
    "/career/analyze": "Career analysis returned 500 with no LLM provider credential; remains blocked as a finding",
}

EXTERNAL_REASONS = {
    "/ai/spell-check": "external grammar provider (LanguageTool); local run must not call it",
    "/analytics/signup/oauth-failure": "OAuth consent/callback provider",
    "/apply/greenhouse": "external ATS submission provider (Greenhouse)",
    "/apply/greenhouse/preview": "external ATS fetch provider (Greenhouse)",
    "/apply/lever": "external ATS submission provider (Lever)",
    "/apply/lever/preview": "external ATS fetch provider (Lever)",
    "/billing/dodo/subscription/cancel": "live payment/provider action; no charges or callbacks allowed",
    "/billing/dodo/subscription/create": "live payment/provider action; no charges or callbacks allowed",
    "/billing/dodo/subscription/reconcile": "live payment/provider action; no charges or callbacks allowed",
    "/billing/dodo/subscription/student/verify/{token}": "mailbox/student-verification token required; live email not sent",
    "/billing/dodo/webhook": "live payment/provider callback; not replayed",
    "/billing/validate-coupon": "live payment provider coupon validation",
    "/billing/webhook": "live payment/provider callback; not replayed",
    "/dropbox/complete": "OAuth consent/callback provider",
    "/dropbox/connect": "OAuth consent provider",
    "/dropbox/disconnect": "OAuth provider revocation",
    "/email/webhooks/resend": "mailbox/provider callback (Resend)",
    "/github/complete": "OAuth consent/callback provider",
    "/github/connect": "OAuth consent provider",
    "/github/disconnect": "OAuth provider revocation",
    "/github/import-projects": "external GitHub provider import",
    "/github/import-projects/{job_id}": "external GitHub provider import job",
    "/google-drive/complete": "OAuth consent/callback provider",
    "/google-drive/connect": "OAuth consent provider",
    "/google-drive/disconnect": "OAuth provider revocation",
    "/google-drive/resumes/{resume_id}/export": "external Google Drive upload provider",
    "/mendeley/complete": "OAuth consent/callback provider",
    "/mendeley/connect": "OAuth consent provider",
    "/mendeley/disconnect": "OAuth provider revocation",
    "/mendeley/import": "external Mendeley provider import",
    "/portfolio/verify-domain": "external DNS lookup/custom-domain verification",
    "/references/fetch": "external DOI/reference provider fetch",
    "/references/fetch-orcid": "external ORCID provider fetch",
    "/scrape-job-description": "external job-posting URL fetch",
    "/sources/import-url": "external URL fetch",
    "/subscription/reconcile": "live payment/provider reconciliation",
    "/subscription/student/verify/{token}": "mailbox/student-verification token required; live email not sent",
    "/webhooks/resend": "mailbox/provider callback (Resend)",
    "/zotero/complete": "OAuth consent/callback provider",
    "/zotero/connect": "OAuth consent provider",
    "/zotero/disconnect": "OAuth provider revocation",
    "/zotero/import": "external Zotero provider import",
    "/admin/billing/reconciliation/{event_id}/acknowledge": "live payment reconciliation event; provider evidence not fabricated",
    "/admin/billing/reconciliation/{event_id}/replay": "live payment/provider replay; no callbacks allowed",
    "/admin/billing/refunds/{request_id}/approve": "financial state machine; requires a dedicated provider-backed refund sandbox",
    "/admin/billing/refunds/{request_id}/execute": "live payment provider refund execution; no charges allowed",
    "/admin/billing/refunds/{request_id}/reconcile": "live payment provider reconciliation; no callbacks allowed",
    "/admin/billing/refunds/{request_id}/reject": "financial state machine; requires a dedicated provider-backed refund sandbox",
    "/admin/billing/webhooks/{event_id}/acknowledge": "live payment reconciliation event; provider evidence not fabricated",
    "/admin/billing/webhooks/{event_id}/reconcile": "live payment reconciliation event; provider evidence not fabricated",
    "/admin/billing/webhooks/{event_id}/replay": "live payment/provider replay; no callbacks allowed",
}


def _load_results() -> dict[tuple[str, str], dict]:
    merged: dict[tuple[str, str], dict] = {}
    for path in (GENERIC_REPORT, ADMIN_REPORT):
        if not path.exists():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        for row in payload.get("results", []):
            merged[(row["method"].upper(), row["path"])] = row
    return merged


def _evidence(result: dict) -> str:
    request_id = result.get("request_id") or "-"
    status = result.get("status")
    return f"#2359 local sweep HTTP {status} request={request_id}"


def _update_rows(rows: list[dict], results: dict[tuple[str, str], dict]) -> Counter:
    counts: Counter = Counter()
    for row in rows:
        key = (row["method"].upper(), row["path"])
        result = results.get(key)
        if not result:
            if row["disposition"] == "blocked" and row["path"] in EXTERNAL_REASONS:
                row["reason"] = EXTERNAL_REASONS[row["path"]]
                counts["reason_normalized"] += 1
            continue
        status = result.get("status")
        if status is None:
            continue
        if status < 500:
            row["disposition"] = "tested"
            row["http_status"] = str(status)
            row["request_id"] = result.get("request_id") or ""
            row["evidence"] = _evidence(result)
            row["reason"] = ""
            counts["newly_tested"] += 1
            if key == ("POST", "/admin/operations/artifacts/cleanup"):
                row["evidence"] += " (guarded 409: storage bucket not bound locally)"
        else:
            row["disposition"] = "blocked"
            row["http_status"] = str(status)
            row["request_id"] = result.get("request_id") or ""
            row["evidence"] = _evidence(result)
            row["reason"] = PROVIDER_UNAVAILABLE.get(
                row["path"], f"Local run returned {status}; see fixture-coverage-2359.md"
            )
            counts["still_blocked_5xx"] += 1
    return counts


def main() -> None:
    results = _load_results()
    if not results:
        raise SystemExit("no #2359 result reports found")

    with DISPOSITION.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    fieldnames = list(rows[0].keys())
    old = Counter(row["disposition"] for row in rows)
    changed = _update_rows(rows, results)
    new = Counter(row["disposition"] for row in rows)
    with DISPOSITION.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    if HTTP.exists():
        with HTTP.open(newline="", encoding="utf-8") as handle:
            http_rows = list(csv.DictReader(handle))
        http_fields = list(http_rows[0].keys())
        for row in http_rows:
            result = results.get((row["method"].upper(), row["path"]))
            if not result:
                continue
            status = result.get("status")
            if status is None:
                continue
            if status < 500:
                row["status"] = "tested"
                row["notes"] = _evidence(result)
            else:
                row["status"] = "blocked"
                row["notes"] = (
                    f"#2359 local sweep HTTP {status}; "
                    + PROVIDER_UNAVAILABLE.get(row["path"], "see fixture-coverage-2359.md")
                )
        with HTTP.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=http_fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(http_rows)

    print(
        json.dumps(
            {
                "results": len(results),
                "rows_changed": changed,
                "old": dict(old),
                "new": dict(new),
                "remaining_blocked": new["blocked"],
            },
            indent=2,
        )
    )
    remaining = [row for row in rows if row["disposition"] == "blocked"]
    print("\nremaining blocked reasons:")
    for reason, count in Counter(row["reason"] for row in remaining).most_common():
        print(f"{count:3d}  {reason}")


if __name__ == "__main__":
    main()
