"""Admin-only revenue breakdown by billing country, currency and method (#2107).

Aggregate-only, read-only JSON and CSV views. CSV exports are audited with
filters and aggregate counts only; no customer identifiers, payment
identifiers, emails, card data or raw payloads are returned or audited.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_audit_service import AdminActor, record_admin_audit
from ..services.admin_revenue_breakdown_service import admin_revenue_breakdown_service

router = APIRouter(tags=["admin-revenue"])


async def _load_report(
    *,
    days: int,
    start: Optional[datetime],
    end: Optional[datetime],
    currency: Optional[str],
    country: Optional[str],
    payment_method: Optional[str],
    include_internal: bool,
    db: AsyncSession,
):
    try:
        return await admin_revenue_breakdown_service.breakdown(
            db,
            days=days,
            start=start,
            end=end,
            currency=currency,
            country=country,
            payment_method=payment_method,
            include_internal=include_internal,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


async def _csv_response(
    result: dict[str, Any],
    *,
    request: Request,
    db: AsyncSession,
    actor: AdminActor,
) -> Response:
    filters = result.get("filters") or {}
    rows = result.get("rows") or []
    by_currency = result.get("by_currency") or []
    audit_metadata = {
        "format": "csv",
        "filters": {
            "start": filters.get("start"),
            "end": filters.get("end"),
            "days": filters.get("days"),
            "currency": filters.get("currency"),
            "country": filters.get("country"),
            "payment_method": filters.get("payment_method"),
            "include_internal": bool(filters.get("include_internal")),
        },
        "rows": len(rows),
        "visible_rows": sum(1 for row in rows if not row.get("suppressed")),
        "suppressed_rows": sum(1 for row in rows if row.get("suppressed")),
        "currencies": [str(item.get("currency")) for item in by_currency],
    }
    await record_admin_audit(
        db,
        actor=actor,
        action="billing.revenue_breakdown.export",
        target_type="billing_revenue_breakdown",
        target_id=None,
        metadata=audit_metadata,
        request=request,
        commit=True,
    )
    start_label = str(result.get("period_start") or "")[:10].replace("-", "") or "start"
    end_label = str(result.get("period_end") or "")[:10].replace("-", "") or "end"
    filename = f"revenue-breakdown-{start_label}-{end_label}.csv"
    return Response(
        content=admin_revenue_breakdown_service.to_csv(result),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


@router.get("/admin/billing/revenue-breakdown")
async def get_admin_billing_revenue_breakdown(
    request: Request,
    days: int = Query(30, ge=1, le=365),
    start: Optional[datetime] = Query(None),
    end: Optional[datetime] = Query(None),
    currency: Optional[str] = Query(None, min_length=3, max_length=3, pattern="^[A-Za-z]{3}$"),
    country: Optional[str] = Query(None, max_length=16),
    payment_method: Optional[str] = Query(None, max_length=32),
    include_internal: bool = Query(False),
    format: Literal["json", "csv"] = Query("json"),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> Any:
    result = await _load_report(
        days=days,
        start=start,
        end=end,
        currency=currency,
        country=country,
        payment_method=payment_method,
        include_internal=include_internal,
        db=db,
    )
    if format == "csv":
        return await _csv_response(result, request=request, db=db, actor=actor)
    return result


@router.get(
    "/admin/billing/revenue-breakdown/export.csv",
    include_in_schema=False,
)
async def export_admin_billing_revenue_breakdown_csv(
    request: Request,
    days: int = Query(30, ge=1, le=365),
    start: Optional[datetime] = Query(None),
    end: Optional[datetime] = Query(None),
    currency: Optional[str] = Query(None, min_length=3, max_length=3, pattern="^[A-Za-z]{3}$"),
    country: Optional[str] = Query(None, max_length=16),
    payment_method: Optional[str] = Query(None, max_length=32),
    include_internal: bool = Query(False),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> Response:
    result = await _load_report(
        days=days,
        start=start,
        end=end,
        currency=currency,
        country=country,
        payment_method=payment_method,
        include_internal=include_internal,
        db=db,
    )
    return await _csv_response(result, request=request, db=db, actor=actor)
