"""Operator-facing reader/retry/resolve path for the Redis dead-letter lists.

The Celery failure signal has always written ``latexy:dlq:{task_name}``, but no
reader existed.  This module never returns caller payloads; entries expose only
structural diagnostics and, for identifier-only tasks, a tiny replay payload
that was explicitly allowlisted at write time.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any

from ..core.logging import get_logger

logger = get_logger(__name__)

DLQ_PREFIX = "latexy:dlq:"
MAX_TASK_NAME_LENGTH = 200
MAX_ENTRIES_PER_TASK = 100

# Production runs Modal functions, not Celery consumers. Map the safe replay
# task families to the existing Modal wrappers so "retry" performs work.
_MODAL_TASK_FUNCTIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "app.workers.cleanup_worker.cleanup_temp_files_task": (
        "run_cleanup_task",
        {"task_type": "temp_files"},
    ),
    "app.workers.cleanup_worker.cleanup_expired_jobs_task": (
        "run_cleanup_task",
        {"task_type": "expired_jobs"},
    ),
    "app.workers.email_worker.send_weekly_digest": ("run_weekly_digest_task", {}),
}


class DlqError(Exception):
    """A DLQ operation that cannot be completed."""

    def __init__(self, message: str, *, status_code: int = 409) -> None:
        super().__init__(message)
        self.status_code = status_code


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value if isinstance(value, str) else ""


def _task_name_from_key(key: str) -> str | None:
    if not key.startswith(DLQ_PREFIX):
        return None
    task_name = key[len(DLQ_PREFIX):]
    if not task_name or len(task_name) > MAX_TASK_NAME_LENGTH:
        return None
    if not all(char.isalnum() or char in "._-" for char in task_name):
        return None
    return task_name


def _bounded_text(value: Any, limit: int = 512) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned[:limit] if cleaned else None


def _bounded_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(float(value)):
        return None
    return int(value)


def _sanitize_entry(task_name: str, raw: str) -> dict[str, Any] | None:
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None

    error_text = _bounded_text(payload.get("error"), 512)
    if error_text != "Task failed after exhausting retries. Please try again.":
        # Never echo an arbitrary historical error string back to the admin UI.
        error_text = "task_failed"
    entry: dict[str, Any] = {
        "task_name": task_name,
        "task_id": _bounded_text(payload.get("task_id"), 200),
        "job_id": _bounded_text(payload.get("job_id"), 255),
        "retries": _bounded_int(payload.get("retries")),
        "max_retries": _bounded_int(payload.get("max_retries")),
        "exception_type": _bounded_text(payload.get("exception_type"), 120),
        "error": error_text,
        "timestamp": _bounded_int(payload.get("timestamp")),
        "args": _bounded_text(payload.get("args"), 256),
        "kwargs": _bounded_text(payload.get("kwargs"), 256),
    }
    retry = payload.get("retry")
    entry["retryable"] = bool(
        isinstance(retry, dict)
        and isinstance(retry.get("kwargs"), dict)
        and not retry.get("args")
    )
    if entry["retryable"]:
        entry["retry_kwargs"] = {
            str(key): value
            for key, value in retry["kwargs"].items()
            if isinstance(key, str) and isinstance(value, (str, int))
        }
    return entry


def _iter_dlq_keys(client, task_name: str | None = None):
    pattern = f"{DLQ_PREFIX}{task_name}" if task_name else f"{DLQ_PREFIX}*"
    try:
        yield from client.scan_iter(match=pattern, count=100)
    except Exception:
        # Small test doubles may expose keys() only.
        for key in client.keys(pattern):
            yield key


def list_entries(
    client,
    *,
    task_name: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """List bounded, sanitized DLQ entries grouped by task."""
    limit = max(1, min(int(limit), MAX_ENTRIES_PER_TASK))
    requested_task = task_name.strip() if isinstance(task_name, str) else None
    entries: list[dict[str, Any]] = []
    tasks: list[dict[str, Any]] = []

    for raw_key in _iter_dlq_keys(client, requested_task):
        key = _decode(raw_key)
        name = _task_name_from_key(key)
        if name is None:
            continue
        if requested_task and name != requested_task:
            continue
        try:
            length = int(client.llen(key) or 0)
            raw_entries = client.lrange(key, 0, limit - 1) or []
        except Exception as exc:  # noqa: BLE001 - one bad list must not hide the rest
            logger.warning(
                "DLQ list read failed",
                extra={"error_type": type(exc).__name__},
            )
            continue
        sanitized = []
        for raw in raw_entries:
            entry = _sanitize_entry(name, _decode(raw))
            if entry is not None:
                sanitized.append(entry)
        entries.extend(sanitized)
        tasks.append(
            {
                "task_name": name,
                "depth": length,
                "retryable_entries": sum(1 for entry in sanitized if entry["retryable"]),
            }
        )

    tasks.sort(key=lambda item: item["task_name"])
    entries.sort(key=lambda item: item.get("timestamp") or 0, reverse=True)
    return {
        "sampled_at": datetime.now(timezone.utc).isoformat(),
        "entries": entries[:limit],
        "tasks": tasks,
        "total_tasks": len(tasks),
        "total_entries": sum(task["depth"] for task in tasks),
    }


def _find_entry(client, task_name: str, task_id: str) -> tuple[str, str, dict[str, Any]]:
    key = f"{DLQ_PREFIX}{task_name}"
    try:
        raw_entries = client.lrange(key, 0, MAX_ENTRIES_PER_TASK - 1) or []
    except Exception as exc:  # noqa: BLE001
        raise DlqError("Dead-letter queue is unavailable", status_code=503) from exc
    for raw in raw_entries:
        raw_text = _decode(raw)
        entry = _sanitize_entry(task_name, raw_text)
        if entry is None:
            continue
        if entry.get("task_id") == task_id:
            return raw_text, key, entry
    raise DlqError("Dead-letter entry not found", status_code=404)


def resolve_entry(client, *, task_name: str, task_id: str) -> dict[str, Any]:
    """Remove one entry after an operator resolves it."""
    _raw, key, entry = _find_entry(client, task_name, task_id)
    removed = int(client.lrem(key, 1, _raw) or 0)
    if removed <= 0:
        raise DlqError("Dead-letter entry changed; refresh and retry", status_code=409)
    return {"success": True, "resolved": True, "task_name": task_name, "task_id": task_id}


def retry_entry(client, *, task_name: str, task_id: str) -> dict[str, Any]:
    """Re-dispatch one allowlisted entry, then remove it from the DLQ."""
    raw, key, entry = _find_entry(client, task_name, task_id)
    if not entry.get("retryable"):
        raise DlqError(
            "This entry carries user content and is resolve-only; it cannot be replayed safely",
            status_code=422,
        )
    retry_kwargs = entry.get("retry_kwargs") or {}
    mapping = _MODAL_TASK_FUNCTIONS.get(task_name)
    if mapping is None:
        raise DlqError("No replay dispatcher is registered for this task", status_code=422)

    from ..core.config import settings

    try:
        if settings.DEPLOY_TARGET == "modal":
            from ..core.modal_dispatch import spawn

            function_name, extra_payload = mapping
            spawn(function_name, {**extra_payload, **retry_kwargs})
        else:
            from ..core.celery_app import celery_app

            celery_app.send_task(task_name, kwargs=retry_kwargs)
    except Exception as exc:  # noqa: BLE001 - provider detail stays out of the API
        logger.warning(
            "DLQ retry dispatch failed",
            extra={"error_type": type(exc).__name__},
        )
        raise DlqError("Dead-letter retry could not be dispatched", status_code=503) from exc

    removed = int(client.lrem(key, 1, raw) or 0)
    return {
        "success": True,
        "retried": True,
        "resolved": removed > 0,
        "task_name": task_name,
        "task_id": task_id,
    }
