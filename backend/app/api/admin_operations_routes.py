"""Admin-only operational visibility: attention queue, health and DLQ."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ..core.redis import get_sync_redis_client
from ..database.connection import get_db
from ..middleware.auth_middleware import require_admin_actor
from ..services import (
    admin_operations_service,
    dlq_service,
    provider_status_service,
    queue_snapshot_service,
)
from ..services.admin_audit_service import AdminActor, record_admin_audit
from ..services.dlq_service import DlqError

router = APIRouter()

TaskName = Path(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.-]+$")
TaskId = Path(min_length=1, max_length=200)


@router.get("/admin/operations/attention")
async def get_admin_attention(
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await admin_operations_service.get_attention(db)


@router.get("/admin/operations/health")
async def get_admin_operations_health(
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await admin_operations_service.get_health(db)


@router.get("/admin/operations/providers")
async def get_admin_provider_statuses(
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Read-only public provider status feeds; no credentials leave the server."""
    return await provider_status_service.get_provider_statuses()


@router.get("/admin/operations/queues")
async def get_admin_queue_metrics(
    db: AsyncSession = Depends(get_db),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    return await queue_snapshot_service.get_queue_metrics(db)


@router.get("/admin/operations/dlq")
async def get_admin_dlq(
    task_name: str | None = Query(default=None, max_length=200),
    limit: int = Query(default=50, ge=1, le=100),
    _: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """List sanitized dead-letter entries; never job payloads or credentials."""
    return await asyncio.to_thread(
        dlq_service.list_entries,
        get_sync_redis_client(),
        task_name=task_name,
        limit=limit,
    )


@router.post("/admin/operations/dlq/{task_name}/{task_id}/retry")
async def retry_admin_dlq_entry(
    request: Request,
    task_name: str = TaskName,
    task_id: str = TaskId,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Re-dispatch an allowlisted entry and remove it on success."""
    try:
        result = await asyncio.to_thread(
            dlq_service.retry_entry,
            get_sync_redis_client(),
            task_name=task_name,
            task_id=task_id,
        )
    except DlqError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None

    await record_admin_audit(
        db,
        actor=actor,
        action="dlq.retry",
        target_type="dead_letter",
        target_id=f"{task_name}:{task_id}"[:255],
        metadata={"task_name": task_name, "task_id": task_id},
        request=request,
        commit=True,
    )
    return result


@router.post("/admin/operations/dlq/{task_name}/{task_id}/resolve")
async def resolve_admin_dlq_entry(
    request: Request,
    task_name: str = TaskName,
    task_id: str = TaskId,
    db: AsyncSession = Depends(get_db),
    actor: AdminActor = Depends(require_admin_actor),
) -> dict[str, Any]:
    """Mark a dead-letter entry resolved by removing it from the list."""
    try:
        result = await asyncio.to_thread(
            dlq_service.resolve_entry,
            get_sync_redis_client(),
            task_name=task_name,
            task_id=task_id,
        )
    except DlqError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None

    await record_admin_audit(
        db,
        actor=actor,
        action="dlq.resolve",
        target_type="dead_letter",
        target_id=f"{task_name}:{task_id}"[:255],
        metadata={"task_name": task_name, "task_id": task_id},
        request=request,
        commit=True,
    )
    return result
