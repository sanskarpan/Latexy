"""Admin-only prompt-version performance report and CSV export.

Aggregate-only rollups, A/B deltas and missing-version counts from
``llm_call_attempts``. Prompt text is never stored or returned.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services.admin_ai_prompt_versions_service import (
    prompt_versions_snapshot,
    prompt_versions_to_csv,
)
from ..services.admin_audit_service import AdminActor, record_admin_audit

router = APIRouter()


def _csv_response(snapshot: dict[str, Any]) -> Response:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    filename = f"prompt-versions-{snapshot.get('days', 30)}d-{stamp}.csv"
    return Response(
        content=prompt_versions_to_csv(snapshot),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "private, no-store",
        },
    )


async def _load(
    *,
    days: int,
    prompt_id: Optional[str],
    version: Optional[str],
    feature: Optional[str],
    provider: Optional[str],
    model: Optional[str],
    plan: Optional[str],
    version_a: Optional[str],
    version_b: Optional[str],
    export_format: Literal["json", "csv"],
    db: AsyncSession,
    actor: AdminActor,
) -> dict[str, Any] | Response:
    try:
        snapshot = await prompt_versions_snapshot(
            db,
            days=days,
            prompt_id=prompt_id,
            version=version,
            feature=feature,
            provider=provider,
            model=model,
            plan=plan,
            version_a=version_a,
            version_b=version_b,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if export_format != "csv":
        return snapshot
    await record_admin_audit(
        db,
        actor=actor,
        action="admin.analytics.prompt_versions.export",
        target_type="admin_analytics",
        target_id=None,
        metadata={
            "report": "prompt_versions",
            "days": days,
            "filters": snapshot.get("filters", {}),
            "versions": snapshot.get("totals", {}).get("versions", 0),
            "attempts": snapshot.get("totals", {}).get("attempts", 0),
            "aggregate_only": True,
        },
        commit=True,
    )
    return _csv_response(snapshot)


@router.get("/admin/analytics/prompt-versions")
async def get_admin_ai_prompt_versions(
    days: int = Query(30, ge=1, le=365),
    prompt_id: Optional[str] = Query(None, max_length=64),
    version: Optional[str] = Query(None, max_length=32),
    feature: Optional[str] = Query(None, max_length=120),
    provider: Optional[str] = Query(None, max_length=64),
    model: Optional[str] = Query(None, max_length=160),
    plan: Optional[str] = Query(None, max_length=50),
    version_a: Optional[str] = Query(None, max_length=32),
    version_b: Optional[str] = Query(None, max_length=32),
    format: Literal["json", "csv"] = Query("json"),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> Any:
    """Return aggregate prompt-version rollups, A/B deltas and missing buckets."""
    return await _load(
        days=days,
        prompt_id=prompt_id,
        version=version,
        feature=feature,
        provider=provider,
        model=model,
        plan=plan,
        version_a=version_a,
        version_b=version_b,
        export_format=format,
        db=db,
        actor=actor,
    )


@router.get(
    "/admin/analytics/prompt-versions/export.csv",
    include_in_schema=False,
)
async def export_admin_ai_prompt_versions_csv(
    days: int = Query(30, ge=1, le=365),
    prompt_id: Optional[str] = Query(None, max_length=64),
    version: Optional[str] = Query(None, max_length=32),
    feature: Optional[str] = Query(None, max_length=120),
    provider: Optional[str] = Query(None, max_length=64),
    model: Optional[str] = Query(None, max_length=160),
    plan: Optional[str] = Query(None, max_length=50),
    version_a: Optional[str] = Query(None, max_length=32),
    version_b: Optional[str] = Query(None, max_length=32),
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> Response:
    """CSV alias for the aggregate prompt-version rollup report."""
    response = await _load(
        days=days,
        prompt_id=prompt_id,
        version=version,
        feature=feature,
        provider=provider,
        model=model,
        plan=plan,
        version_a=version_a,
        version_b=version_b,
        export_format="csv",
        db=db,
        actor=actor,
    )
    assert isinstance(response, Response)
    return response
