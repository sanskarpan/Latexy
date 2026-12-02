"""Expose queue, Modal spawn, boot and worker-claim timestamps separately.

The durable lifecycle used to collapse every pre-run phase into ``started_at``.
That made it impossible to tell whether latency came from the product queue, a
Modal spawn backlog, container boot, or the worker's own admission claim. These
helpers only read timestamps that the existing writers already persist:

* ``meta.submitted_at`` from the API's atomic initial snapshot,
* ``lifecycle.accepted_at`` from the dispatch acknowledgement,
* ``modal-call.spawned_at`` from the accepted Modal ``Function.spawn``,
* ``lifecycle.booted_at`` when the Modal invocation starts, and
* ``lifecycle.claimed_at`` / ``started_at`` when the worker takes ownership.

No payload, credential, source text or owner identifier is returned.
"""

from __future__ import annotations

import math
from typing import Any, Mapping


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _decode_map(values: Any) -> dict[str, Any]:
    if not isinstance(values, Mapping):
        return {}
    decoded: dict[str, Any] = {}
    for key, value in values.items():
        if isinstance(key, bytes):
            key = key.decode("utf-8", "replace")
        if isinstance(value, bytes):
            value = value.decode("utf-8", "replace")
        if isinstance(key, str):
            decoded[key] = value
    return decoded


def _delta(start: float | None, end: float | None) -> float | None:
    if start is None or end is None:
        return None
    return round(max(0.0, end - start), 3)


def build_job_timing(
    meta: Mapping[str, Any] | None,
    lifecycle: Mapping[str, Any] | None,
    modal_call: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Return separate timestamps and derived durations, or ``None``.

    All values are Unix epoch seconds from Redis. A missing writer leaves that
    field ``None``; the payload never guesses a phase from an adjacent one.
    """
    meta = _decode_map(meta)
    lifecycle = _decode_map(lifecycle)
    modal_call = _decode_map(modal_call)

    submitted_at = _as_float(meta.get("submitted_at"))
    accepted_at = _as_float(lifecycle.get("accepted_at"))
    spawned_at = _as_float(modal_call.get("spawned_at"))
    booted_at = _as_float(lifecycle.get("booted_at"))
    claimed_at = _as_float(lifecycle.get("claimed_at"))
    started_at = _as_float(lifecycle.get("started_at"))

    if not any(
        value is not None
        for value in (
            submitted_at,
            accepted_at,
            spawned_at,
            booted_at,
            claimed_at,
            started_at,
        )
    ):
        return None

    return {
        "timestamps": {
            "submitted_at": submitted_at,
            "accepted_at": accepted_at,
            "spawned_at": spawned_at,
            "booted_at": booted_at,
            "claimed_at": claimed_at,
            "started_at": started_at,
        },
        "durations": {
            "queue_wait_seconds": _delta(submitted_at, accepted_at),
            "dispatch_to_spawn_seconds": _delta(accepted_at, spawned_at),
            "spawn_to_boot_seconds": _delta(spawned_at, booted_at),
            "boot_to_claim_seconds": _delta(booted_at, claimed_at),
            "claim_to_start_seconds": _delta(claimed_at, started_at),
            "submitted_to_claim_seconds": _delta(submitted_at, claimed_at),
        },
    }


async def read_job_timing(
    redis_client: Any,
    job_id: str,
    meta: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Read the timing envelope from Redis; diagnostics never fail a request."""
    try:
        if meta is None:
            raw_meta = await redis_client.get(f"latexy:job:{job_id}:meta")
            if isinstance(raw_meta, bytes):
                raw_meta = raw_meta.decode("utf-8", "replace")
            if isinstance(raw_meta, str) and raw_meta:
                import json

                try:
                    meta = json.loads(raw_meta)
                except (TypeError, ValueError):
                    meta = {}
            else:
                meta = {}
        lifecycle = await redis_client.hgetall(f"latexy:job:{job_id}:lifecycle")
        modal_call = await redis_client.hgetall(f"latexy:job:{job_id}:modal-call")
    except Exception:
        return None
    # ``meta`` can arrive as raw JSON bytes from a caller that already holds it.
    if isinstance(meta, (bytes, str)):
        try:
            import json

            meta = json.loads(meta)
        except (TypeError, ValueError):
            meta = {}
    return build_job_timing(meta, lifecycle, modal_call)
