"""
WebSocket endpoint /ws/jobs

Protocol (all messages are JSON):

Client → Server:
  {"type": "subscribe",   "job_id": "...", "last_event_id": "..."}
  {"type": "unsubscribe", "job_id": "..."}
  {"type": "cancel",      "job_id": "..."}
  {"type": "ping"}

Server → Client:
  {"type": "subscribed",  "job_id": "...", "replayed_count": N}
  {"type": "event",       "event": { ...typed event... }}
  {"type": "pong",        "server_time": 1234567890.0}
  {"type": "error",       "code": "...", "message": "...", "job_id": "..."}
                          (job_id present only when the error concerns one job)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
import uuid
from typing import Awaitable, Callable, Literal, Optional

from fastapi import Depends, HTTPException
from fastapi.websockets import WebSocket, WebSocketDisconnect
from pydantic import BaseModel

from ..core.event_bus import InvalidReplayCursor, ReplayError, event_bus
from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.redis import get_redis_client
from ..middleware.auth_middleware import get_current_user_required
from ..middleware.capability_router import CapabilityRouter as APIRouter
from ..services import collab_manager as collab_service
from ..services.collab_manager import (
    _COLLAB_ACCESS_CACHE_TTL_SECONDS,
    MAX_CHAT_FRAME_BYTES,
    CollabAccess,
    _build_permission_denied,
    _safe_chat_label,
    collab_frame_budget_allowed,
    collab_manager,
    handle_collab_message,
    is_chat_frame,
    notify_if_read_only,
    reset_chat_rate_limit,
    reset_collab_frame_budget,
)
from ..services.entitlement_service import entitlement_service
from .job_metadata import parse_ownership_metadata

logger = get_logger(__name__)

ws_router = APIRouter()

_HEARTBEAT_INTERVAL = 30  # seconds
_WS_TICKET_TTL_SECONDS = 60
_WS_TICKET_KEY_PREFIX = "latexy:ws_ticket:"
_MAX_JOB_WS_MESSAGE_BYTES = 64 * 1024

# Message rate limiting is shared through Redis so every API process enforces
# one budget per authenticated user. Anonymous sockets have no stable identity
# across processes, so their fallback bucket is the single connection.
_WS_MESSAGES_PER_SECOND = 20
_WS_RATE_WINDOW_SECONDS = 1
_WS_RATE_BACKEND_TIMEOUT_SECONDS = 1.0
_WS_RATE_WARNING_INTERVAL_SECONDS = 60.0
_WS_RATE_KEY_PREFIX = "latexy:ws:jobs-rate:"
_WS_RATE_LUA = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then
  redis.call('EXPIRE', KEYS[1], ARGV[1])
end
return n
"""
_last_ws_rate_warning = float("-inf")

# Bounded local fallback; Redis is the shared limiter whenever it is reachable.
_ws_message_counts: dict = {}  # {connection_id: [timestamp, ...]}
_MAX_LOCAL_WS_RATE_BUCKETS = 4096


class WebSocketTicketRequest(BaseModel):
    purpose: Literal["jobs", "collab"]
    resume_id: Optional[str] = None


class WebSocketTicketResponse(BaseModel):
    ticket: str
    expires_in: int


class _WebSocketMessageTooLarge(ValueError):
    """Raised before JSON parsing when a jobs frame exceeds its bound."""


def _decode_job_ws_message(message: dict) -> dict:
    """Decode one bounded text/binary ASGI WebSocket message.

    ``WebSocket.receive_json`` parses the complete client frame before the
    handler can apply a rate limit.  Decode the ASGI frame ourselves so an
    unauthenticated client cannot force an arbitrarily large JSON allocation.
    """
    if message.get("type") != "websocket.receive":
        raise ValueError("not a WebSocket data message")
    raw_text = message.get("text")
    raw_bytes = message.get("bytes")
    if raw_text is not None:
        try:
            encoded = raw_text.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError("invalid UTF-8") from exc
    elif raw_bytes is not None:
        encoded = bytes(raw_bytes)
    else:
        raise ValueError("empty WebSocket data message")
    if len(encoded) > _MAX_JOB_WS_MESSAGE_BYTES:
        raise _WebSocketMessageTooLarge
    try:
        data = json.loads(encoded)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ValueError("invalid JSON") from exc
    if not isinstance(data, dict):
        raise ValueError("JSON message must be an object")
    return data


def _ws_ticket_key(ticket: str) -> str:
    # Redis snapshots/logging should not contain the bearer ticket itself. The
    # random value only travels to the browser; Redis indexes its SHA-256 digest.
    digest = hashlib.sha256(ticket.encode("utf-8")).hexdigest()
    return f"{_WS_TICKET_KEY_PREFIX}{digest}"


@ws_router.post("/ws/ticket", response_model=WebSocketTicketResponse)
async def create_websocket_ticket(
    body: WebSocketTicketRequest,
    user_id: str = Depends(get_current_user_required),
) -> WebSocketTicketResponse:
    """Mint a short-lived, single-use ticket for one WebSocket purpose.

    Browsers cannot attach an Authorization header to a WebSocket handshake.
    Exchanging the normal session over authenticated HTTP prevents the reusable
    seven-day Better Auth token from appearing in WebSocket URLs and access logs.
    """
    if body.purpose == "collab" and not body.resume_id:
        raise HTTPException(status_code=400, detail="resume_id is required for collaboration tickets")
    if body.purpose == "jobs" and body.resume_id is not None:
        raise HTTPException(status_code=400, detail="resume_id is only valid for collaboration tickets")

    ticket = secrets.token_urlsafe(32)
    envelope = json.dumps({
        "user_id": user_id,
        "purpose": body.purpose,
        "resume_id": body.resume_id,
        "expires_at": time.time() + _WS_TICKET_TTL_SECONDS,
    })
    redis = await get_redis_client()
    stored = await redis.set(
        _ws_ticket_key(ticket),
        envelope,
        ex=_WS_TICKET_TTL_SECONDS,
        nx=True,
    )
    if not stored:  # cryptographically improbable collision; fail closed.
        raise HTTPException(status_code=503, detail="Could not create WebSocket ticket")
    return WebSocketTicketResponse(ticket=ticket, expires_in=_WS_TICKET_TTL_SECONDS)


def _check_rate_limit(connection_id: str, max_per_second: int = 20) -> bool:
    """Return True if within the local fallback rate limit, False if exceeded."""
    now = time.time()
    if connection_id not in _ws_message_counts:
        if len(_ws_message_counts) >= _MAX_LOCAL_WS_RATE_BUCKETS:
            cutoff = now - 1.0
            for stale_key, stale in list(_ws_message_counts.items()):
                if not stale or stale[-1] <= cutoff:
                    _ws_message_counts.pop(stale_key, None)
            if len(_ws_message_counts) >= _MAX_LOCAL_WS_RATE_BUCKETS:
                return False
    timestamps = _ws_message_counts.get(connection_id, [])
    # Keep only timestamps within the last second.
    timestamps = [t for t in timestamps if now - t < 1.0]
    if len(timestamps) >= max_per_second:
        # Do not append rejected frames: a flood must not turn this per-socket
        # guard into an unbounded allocation before the timestamps expire.
        _ws_message_counts[connection_id] = timestamps
        return False
    timestamps.append(now)
    _ws_message_counts[connection_id] = timestamps
    return True


def _ws_rate_limit_key(identity: str) -> str:
    """Return a non-reversible Redis key for one rate-limit identity."""
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return f"{_WS_RATE_KEY_PREFIX}{digest}"


def _warn_ws_rate_backend_unavailable(exc: Exception) -> None:
    """Emit at most one metadata-only outage warning per interval."""
    global _last_ws_rate_warning
    now = time.monotonic()
    if now - _last_ws_rate_warning >= _WS_RATE_WARNING_INTERVAL_SECONDS:
        _last_ws_rate_warning = now
        logger.warning("Jobs WebSocket rate backend unavailable (%s)", type(exc).__name__)


async def _check_jobs_rate_limit(
    connection_id: str,
    user_id: Optional[str],
    max_per_second: int = _WS_MESSAGES_PER_SECOND,
) -> bool:
    """Admit one jobs frame against the cross-process user budget.

    Authenticated sockets share one fixed-window counter per user, so opening
    more sockets or reaching another API replica cannot multiply the allowance.
    Anonymous sockets remain per-connection because they have no identity that
    is safe to share across processes. A Redis outage degrades to the existing
    capped local limiter rather than closing every live socket.
    """
    identity = f"user:{user_id}" if user_id else f"connection:{connection_id}"
    try:
        redis = await asyncio.wait_for(
            get_redis_client(), timeout=_WS_RATE_BACKEND_TIMEOUT_SECONDS
        )
        count = await asyncio.wait_for(
            redis.eval(
                _WS_RATE_LUA,
                1,
                _ws_rate_limit_key(identity),
                _WS_RATE_WINDOW_SECONDS,
            ),
            timeout=_WS_RATE_BACKEND_TIMEOUT_SECONDS,
        )
        return int(count) <= max_per_second
    except Exception as exc:  # noqa: BLE001 - Redis is a hardening layer only
        _warn_ws_rate_backend_unavailable(exc)
        return _check_rate_limit(connection_id, max_per_second=max_per_second)


@ws_router.websocket("/ws/jobs")
async def jobs_websocket(websocket: WebSocket) -> None:
    """
    Single persistent WebSocket connection for all real-time job events.
    One client can subscribe to multiple jobs simultaneously.
    """
    # Authenticated clients exchange their reusable session credential over HTTP
    # for a one-time ?ticket=. Anonymous trial sockets omit it entirely.
    ticket_present = bool(websocket.query_params.get("ticket"))
    ws_user_id = await _consume_ws_ticket(websocket, purpose="jobs")
    if ticket_present and ws_user_id is None:
        # Reject a presented-but-invalid credential before completing the
        # WebSocket upgrade. Anonymous sockets are still supported when no
        # ticket is supplied for owner-less trial jobs.
        await websocket.close(code=4001, reason="Invalid or expired WebSocket ticket")
        return

    await websocket.accept()
    connection_id = str(uuid.uuid4())
    logger.info("WebSocket connection accepted")

    # Track which jobs this connection is subscribed to (for cleanup)
    subscribed_jobs: set[str] = set()

    # Background heartbeat task
    heartbeat_task = asyncio.create_task(_heartbeat(websocket))

    try:
        while True:
            try:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    break
                # Count every received frame, including malformed and
                # oversized frames, so the size guard cannot be used to
                # bypass the per-connection rate limit.
                if not await _check_jobs_rate_limit(connection_id, ws_user_id):
                    await _send_error(websocket, "rate_limited", "Too many messages")
                    continue
                data = _decode_job_ws_message(message)
            except WebSocketDisconnect:
                break
            except _WebSocketMessageTooLarge:
                await _send_error(websocket, "message_too_large", "Message exceeds the 64 KiB limit")
                continue
            except ValueError as exc:
                # Malformed JSON — send error and keep connection open
                logger.warning("WS malformed JSON: %s", type(exc).__name__)
                await _send_error(websocket, "invalid_json", "Message must be valid JSON")
                continue
            except Exception as exc:
                logger.warning("WS receive error", extra={"error_type": type(exc).__name__})
                break

            msg_type = data.get("type")

            if msg_type == "subscribe":
                job_id: Optional[str] = data.get("job_id")
                last_event_id: Optional[str] = data.get("last_event_id")

                if not job_id:
                    await _send_error(websocket, "invalid_request", "job_id is required")
                    continue

                if not await _job_ws_access_ok(job_id, ws_user_id):
                    await _send_error(
                        websocket, "forbidden", "Access denied for this job", job_id=job_id
                    )
                    continue

                # The ack is emitted by the bus only after the Pub/Sub listener
                # is active and before replay starts, so it is always the first
                # frame and live events cannot overtake replayed history.
                async def _send_subscribed_ack(
                    _job_id: str = job_id,
                ) -> None:
                    await websocket.send_json({
                        "type": "subscribed",
                        "job_id": _job_id,
                        "replayed_count": 0,
                    })

                try:
                    replayed = await event_bus.subscribe(
                        job_id,
                        websocket,
                        last_event_id,
                        on_subscribed=_send_subscribed_ack,
                    )
                except InvalidReplayCursor as exc:
                    await _send_error(
                        websocket,
                        "invalid_last_event_id",
                        str(exc),
                        job_id=job_id,
                    )
                    continue
                except ReplayError as exc:
                    await _send_error(
                        websocket,
                        "replay_unavailable",
                        str(exc),
                        job_id=job_id,
                    )
                    continue
                subscribed_jobs.add(job_id)
                logger.debug(f"WS subscribed to job {job_id} (replayed {replayed})")

            elif msg_type == "unsubscribe":
                job_id = data.get("job_id")
                if job_id:
                    await event_bus.disconnect(job_id, websocket)
                    subscribed_jobs.discard(job_id)

            elif msg_type == "cancel":
                job_id = data.get("job_id")
                if not job_id:
                    await _send_error(websocket, "invalid_request", "job_id is required")
                    continue
                if not await _job_ws_access_ok(job_id, ws_user_id):
                    await _send_error(
                        websocket, "forbidden", "Access denied for this job", job_id=job_id
                    )
                    continue
                cancellation = await _request_cancellation(job_id)
                if cancellation is not None:
                    await websocket.send_json({
                        "type": "cancelled",
                        "job_id": job_id,
                        "state": cancellation.state,
                        "message": cancellation.message,
                    })

            elif msg_type == "ping":
                await websocket.send_json({
                    "type": "pong",
                    "server_time": time.time(),
                })

            else:
                await _send_error(
                    websocket,
                    "unknown_message_type",
                    f"Unknown type: {msg_type!r}",
                )

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.error("WS handler error", extra={"error_type": type(exc).__name__})
    finally:
        await _stop_background_task(heartbeat_task, "jobs heartbeat")
        _ws_message_counts.pop(connection_id, None)
        await event_bus.disconnect_all(websocket)
        logger.info("WebSocket connection closed")


# ------------------------------------------------------------------ #
#  Helpers                                                             #
# ------------------------------------------------------------------ #

async def _consume_ws_ticket(
    websocket: WebSocket,
    *,
    purpose: Literal["jobs", "collab"],
    resume_id: Optional[str] = None,
) -> Optional[str]:
    """Atomically consume a purpose-bound WebSocket ticket.

    ``GETDEL`` makes tickets single-use even when two handshakes race. Any Redis
    failure, malformed envelope, expiry, or scope mismatch fails closed.
    """
    ticket = websocket.query_params.get("ticket")
    if not ticket:
        return None
    try:
        redis = await get_redis_client()
        raw = await redis.getdel(_ws_ticket_key(ticket))
        if not raw:
            return None
        envelope = json.loads(raw)
        if envelope.get("purpose") != purpose:
            return None
        if float(envelope.get("expires_at") or 0) <= time.time():
            return None
        if purpose == "collab" and envelope.get("resume_id") != resume_id:
            return None
        user_id = envelope.get("user_id")
        return str(user_id) if user_id else None
    except Exception as exc:  # pragma: no cover - transient/malformed
        logger.debug("WS ticket validation failed", extra={"error_type": type(exc).__name__})
        return None


async def _job_ws_access_ok(job_id: str, user_id: Optional[str]) -> bool:
    """Return True if this connection may read/cancel the job.

    Owned jobs (meta.user_id set) require the matching authenticated user; owner-less
    (anonymous/trial) jobs are accessible to anyone. Every submitted job receives
    metadata, so missing, unreadable, or malformed metadata cannot prove access.
    """
    try:
        r = await get_redis_client()
        meta_raw = await r.get(f"latexy:job:{job_id}:meta")
        if not meta_raw:
            return False
        job_owner = parse_ownership_metadata(meta_raw, job_id)["user_id"]
        return job_owner is None or job_owner == user_id
    except Exception as exc:  # pragma: no cover - transient/malformed
        logger.debug(
            "WS ownership lookup failed for job %s",
            sanitize_for_log(job_id),
            extra={"error_type": type(exc).__name__},
        )
        return False


async def _send_error(
    websocket: WebSocket,
    code: str,
    message: str,
    job_id: Optional[str] = None,
) -> None:
    """Send an error frame.

    ``job_id`` is included whenever the rejection is about a specific job so a
    client with several concurrent job subscriptions on the one socket can route
    the error to the right stream instead of failing all of them.
    """
    payload: dict = {"type": "error", "code": code, "message": message}
    if job_id:
        payload["job_id"] = job_id
    try:
        await websocket.send_json(payload)
    except Exception:
        pass


async def _heartbeat(websocket: WebSocket) -> None:
    """Send sys.heartbeat every HEARTBEAT_INTERVAL seconds."""
    try:
        while True:
            await asyncio.sleep(_HEARTBEAT_INTERVAL)
            heartbeat_event = {
                "event_id": str(uuid.uuid4()),
                "job_id": "",
                "timestamp": time.time(),
                "sequence": 0,
                "type": "sys.heartbeat",
                "server_time": time.time(),
            }
            await websocket.send_json({"type": "event", "event": heartbeat_event})
    except asyncio.CancelledError:
        pass
    except Exception:
        pass


async def _stop_background_task(task: asyncio.Task, owner: str) -> None:
    """Cancel one request-owned task and await its terminal cleanup."""
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.debug("%s stopped with an error", owner, extra={"error_type": type(exc).__name__})


async def _close_expected_collab_rejection(
    websocket: WebSocket,
    code: int,
    reason: str,
) -> None:
    """Accept then close expected auth/permission failures to avoid noisy 4xx handshakes."""
    try:
        await websocket.accept()
    except Exception:
        pass
    await websocket.close(code=code, reason=reason)


# y-websocket clients send nothing while their user is idle, so a solo editor
# generates no traffic at all and the proxy force-closes the socket at its idle
# timeout (~30s), producing a reconnect-per-30s churn for the commonest case: one
# person editing alone. The jobs socket already has _heartbeat for this; the
# collab socket had none.
#
# MSG_QUERY_AWARENESS is the right frame to send: it is part of the stock
# y-protocol, so every client already handles it, and the reply is bounded (each
# peer re-broadcasts its own awareness) rather than a document resync.
_COLLAB_HEARTBEAT_INTERVAL = 15


async def _collab_capabilities_available(user_id: str, owner_id: str) -> bool:
    if not await entitlement_service.users_have_feature("f05", (user_id, owner_id)):
        return False
    return user_id == owner_id or await entitlement_service.users_have_feature("f04", (user_id, owner_id))


async def _collab_source_write_available(user_id: str, owner_id: str) -> bool:
    """Require both editor and document owner to permit source mutations."""
    return await entitlement_service.users_have_feature("c01", (user_id, owner_id))


async def _collab_heartbeat(websocket: WebSocket, user_id: str | None = None, owner_id: str | None = None) -> None:
    """Keep the collab socket alive through idle-timeout proxies."""
    from ..services.collab_manager import MSG_QUERY_AWARENESS, _encode_varuint

    frame = _encode_varuint(MSG_QUERY_AWARENESS)
    try:
        while True:
            await asyncio.sleep(_COLLAB_HEARTBEAT_INTERVAL)
            if user_id and owner_id and not await _collab_capabilities_available(user_id, owner_id):
                await websocket.close(code=4003, reason="Collaboration is unavailable")
                return
            await websocket.send_bytes(frame)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Collab: heartbeat stopped", extra={"error_type": type(exc).__name__})


async def _collab_chat_access_ok(resume_id: str, user_id: str) -> bool:
    """Re-check live resume access immediately before chat fan-out.

    Collaboration sockets intentionally remain open across collaborator
    changes. Chat therefore must not rely only on the role captured at join;
    this check fails closed on a database error and logs only exception type.
    Owner and collaborator membership are read in one statement so the
    interactive path pays a single database round trip.
    """
    from sqlalchemy import and_
    from sqlalchemy import select as sa_select

    from ..database.connection import get_async_db_session
    from ..database.models import Resume, ResumeCollaborator

    try:
        async with get_async_db_session() as db:
            result = await db.execute(
                sa_select(Resume.user_id, ResumeCollaborator.user_id)
                .select_from(Resume)
                .outerjoin(
                    ResumeCollaborator,
                    and_(
                        ResumeCollaborator.resume_id == Resume.id,
                        ResumeCollaborator.user_id == user_id,
                    ),
                )
                .where(Resume.id == resume_id)
            )
            row = result.one_or_none()
            if row is None:
                return False
            owner_id, collaborator_id = row[0], row[1]
            return owner_id == user_id or collaborator_id is not None
    except Exception as exc:
        logger.debug("Collab chat authorization check failed: %s", type(exc).__name__)
        return False


def _collab_chat_access_callback(
    resume_id: str, user_id: str
) -> Callable[[], Awaitable[bool]]:
    """Create a deferred ACL check for the post-parse, post-limit chat path."""
    async def check() -> bool:
        return await _collab_chat_access_ok(resume_id, user_id)

    return check


def _collab_live_access_callback(resume_id: str, user_id: str, owner_id: str, role: str) -> Callable[[], Awaitable[CollabAccess]]:
    """Invalidate idle receivers and stale role snapshots as well as senders."""
    async def check() -> CollabAccess:
        from sqlalchemy import select as sa_select

        from ..database.connection import get_async_db_session
        from ..database.models import Resume, ResumeCollaborator

        if not await _collab_capabilities_available(user_id, owner_id):
            return CollabAccess.REVOKED
        async with get_async_db_session() as db:
            current_owner = await db.scalar(sa_select(Resume.user_id).where(Resume.id == resume_id))
            if current_owner != owner_id:
                return CollabAccess.REVOKED
            if user_id == owner_id:
                return CollabAccess.ALLOWED if role == "owner" else CollabAccess.REVOKED
            current_role = await db.scalar(sa_select(ResumeCollaborator.role).where(
                ResumeCollaborator.resume_id == resume_id, ResumeCollaborator.user_id == user_id,
            ))
            valid_roles = {"editor", "commenter", "viewer"}
            if role not in valid_roles or current_role not in valid_roles:
                return CollabAccess.REVOKED
            # The committed role can become visible before the role route's
            # revoke_access notification reaches this worker. Refuse this
            # frame, but preserve the same retryable close as that notification.
            if current_role != role:
                return CollabAccess.ROLE_CHANGED
            return CollabAccess.ALLOWED
    return check


# Bounded handoff between the socket read loop and frame-relay work.  Ingress
# decisions (frame budget, chat token bucket) happen in the read loop as frames
# arrive, so a slow relay can neither stretch a burst past its rate window nor
# grow the backlog without bound.
_COLLAB_INGRESS_QUEUE_MAX_FRAMES = 64
_COLLAB_INGRESS_QUEUE_MAX_BYTES = 4 * 1024 * 1024


class CollabFrameIngress:
    """Bounded, single-consumer queue owned by one collaboration socket."""

    def __init__(
        self,
        *,
        max_frames: int = _COLLAB_INGRESS_QUEUE_MAX_FRAMES,
        max_bytes: int = _COLLAB_INGRESS_QUEUE_MAX_BYTES,
    ) -> None:
        self._queue: asyncio.Queue[Optional[tuple[bytes, bool]]] = asyncio.Queue()
        self._max_frames = max_frames
        self._max_bytes = max_bytes
        self._pending_bytes = 0
        self._closed = False

    @property
    def pending_frames(self) -> int:
        return self._queue.qsize()

    @property
    def pending_bytes(self) -> int:
        return self._pending_bytes

    def try_put(self, data: bytes, *, chat_rate_checked: bool = False) -> bool:
        """Queue one admitted frame, or report that the bounded backlog is full."""
        if self._closed:
            return False
        if (
            self._queue.qsize() >= self._max_frames
            or self._pending_bytes + len(data) > self._max_bytes
        ):
            return False
        self._pending_bytes += len(data)
        self._queue.put_nowait((data, chat_rate_checked))
        return True

    async def get(self) -> Optional[tuple[bytes, bool]]:
        item = await self._queue.get()
        if item is not None:
            self._pending_bytes -= len(item[0])
        return item

    def close(self) -> None:
        """Wake the consumer so it can exit as soon as its current frame ends."""
        if not self._closed:
            self._closed = True
            self._queue.put_nowait(None)


async def _send_collab_denial(
    websocket: WebSocket,
    code: str,
    message: str,
) -> None:
    """Reject an ingress frame without running entitlement/database work."""
    try:
        await websocket.send_bytes(_build_permission_denied(code, message))
    except Exception:
        pass


async def _collab_frame_worker(
    ingress: CollabFrameIngress,
    *,
    resume_id: str,
    client_id: str,
    room,
    user_id: str,
    owner_id: str,
    chat_label: str,
) -> None:
    """Serially process admitted frames, preserving relay ordering."""
    while True:
        item = await ingress.get()
        if item is None:
            return
        data, chat_rate_checked = item
        try:
            chat_frame = is_chat_frame(data) and len(data) <= MAX_CHAT_FRAME_BYTES
            chat_access_check = (
                _collab_chat_access_callback(resume_id, user_id) if chat_frame else None
            )
            await handle_collab_message(
                resume_id,
                client_id,
                data,
                room,
                chat_access_check=chat_access_check,
                chat_user_id=user_id,
                chat_sender_label=chat_label,
                chat_rate_checked=chat_rate_checked,
                chat_access_cache_ttl=(
                    _COLLAB_ACCESS_CACHE_TTL_SECONDS if chat_frame else 0.0
                ),
                document_write_check=lambda: _collab_source_write_available(
                    user_id, owner_id
                ),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Collab: frame worker error",
                extra={"error_type": type(exc).__name__},
            )


@ws_router.websocket("/ws/collab/{resume_id}")
async def collab_websocket(websocket: WebSocket, resume_id: str) -> None:
    """
    Y.js CRDT collaboration WebSocket for a specific resume.

    Auth:       ?ticket=<short-lived single-use collaboration ticket>
    Permission: resume owner OR a row in resume_collaborators for this user.
                The collaborator's role travels with the connection and is
                enforced on every frame by collab_manager (viewers and
                commenters cannot mutate the document).

    Binary protocol: lib0-encoded Y.js messages (MSG_SYNC / MSG_AWARENESS),
    plus a bounded plain-text MSG_CHAT extension with no server-side history.
    See collab_manager.py for the full protocol description.
    """
    from sqlalchemy import select as sa_select

    from ..database.connection import get_async_db_session
    from ..database.models import Resume, ResumeCollaborator, User

    try:
        uuid.UUID(resume_id)
    except (TypeError, ValueError, AttributeError):
        # Resume ids are PostgreSQL UUIDs. Reject malformed path values before
        # consuming a one-time ticket or allowing asyncpg to turn the bad bind
        # parameter into an internal server error.
        await _close_expected_collab_rejection(
            websocket,
            code=4004,
            reason="Resume not found",
        )
        return

    # Sanitise display fields
    user_name = (websocket.query_params.get("name") or "Anonymous")[:60]
    user_color = (websocket.query_params.get("color") or "#7c3aed")[:20]

    # ── Auth ──────────────────────────────────────────────────────────────
    user_id = await _consume_ws_ticket(
        websocket,
        purpose="collab",
        resume_id=resume_id,
    )

    if not user_id:
        await _close_expected_collab_rejection(
            websocket,
            code=4001,
            reason="Unauthorized",
        )
        return

    # ── Permission ────────────────────────────────────────────────────────
    is_owner = False
    role = "owner"
    async with get_async_db_session() as db:
        result = await db.execute(sa_select(Resume).where(Resume.id == resume_id))
        resume = result.scalar_one_or_none()

        if resume is None:
            await _close_expected_collab_rejection(
                websocket,
                code=4004,
                reason="Resume not found",
            )
            return

        is_owner = resume.user_id == user_id
        owner_id = resume.user_id

        if not is_owner:
            collab_result = await db.execute(
                sa_select(ResumeCollaborator).where(
                    ResumeCollaborator.resume_id == resume_id,
                    ResumeCollaborator.user_id == user_id,
                )
            )
            collab = collab_result.scalar_one_or_none()
            if collab is None:
                await _close_expected_collab_rejection(
                    websocket,
                    code=4003,
                    reason="Forbidden",
                )
                return
            role = collab.role

        if not await _collab_capabilities_available(user_id, owner_id):
            await _close_expected_collab_rejection(websocket, code=4003, reason="Collaboration is unavailable")
            return

        # The query-string `name` is only legacy cursor metadata and is
        # client-controlled. Chat labels must come from the authenticated
        # account row, never from an email, raw id, or websocket parameter.
        name_result = await db.execute(sa_select(User.name).where(User.id == user_id))
        authenticated_name = name_result.scalar_one_or_none()

    # ── Accept and join room ──────────────────────────────────────────────
    await websocket.accept()
    client_id = str(uuid.uuid4())
    user_info = {
        "client_id": client_id,
        "user_id": user_id,
        "name": user_name,
        "chat_label": _safe_chat_label(authenticated_name),
        "color": user_color,
        "is_owner": is_owner,
        "role": role,
    }

    room = await collab_manager.get_or_create(resume_id)
    await room.add(
        client_id, websocket, user_info,
        access_check=_collab_live_access_callback(resume_id, user_id, owner_id, role),
    )
    await room.prime_access(client_id)
    # Read-only roles are told up-front so the client can disable its editor
    # instead of discovering the restriction only after edits are dropped.
    await notify_if_read_only(room, client_id)
    logger.info(
        "Collab: %s joined %s as %s (room=%d)",
        sanitize_for_log(user_name),
        sanitize_for_log(resume_id[:8]),
        sanitize_for_log(role),
        room.size,
    )

    heartbeat_task = asyncio.create_task(_collab_heartbeat(websocket, user_id, owner_id))
    ingress = CollabFrameIngress()
    frame_worker = asyncio.create_task(
        _collab_frame_worker(
            ingress,
            resume_id=resume_id,
            client_id=client_id,
            room=room,
            user_id=user_id,
            owner_id=owner_id,
            chat_label=user_info["chat_label"],
        ),
        name=f"collab-frames:{client_id}",
    )

    try:
        while True:
            try:
                data = await websocket.receive_bytes()
            except WebSocketDisconnect:
                break
            except Exception as exc:
                logger.debug(
                    "Collab: receive error %s",
                    client_id[:8],
                    extra={"error_type": type(exc).__name__},
                )
                break

            # Bound every collaboration frame before entitlement/DB/ACL work.
            # This is the general ingress budget, not the chat-specific limit.
            if not collab_frame_budget_allowed(client_id, len(data)):
                await _send_collab_denial(
                    websocket,
                    "frame_rate_limited",
                    "Too many collaboration frames",
                )
                continue

            chat_frame = is_chat_frame(data) and len(data) <= MAX_CHAT_FRAME_BYTES
            chat_rate_checked = False
            if chat_frame:
                # Charge the chat token bucket when the frame arrives, not when
                # the relay worker eventually processes it. A burst therefore
                # cannot outlive the configured window just because fan-out is
                # slow.
                if not await collab_service._chat_user_rate_allowed(
                    resume_id, client_id, user_id
                ):
                    await _send_collab_denial(
                        websocket,
                        "chat_rate_limited",
                        "Too many chat messages",
                    )
                    continue
                chat_rate_checked = True
            elif not await _collab_capabilities_available(user_id, owner_id):
                # An established room is not a permanent entitlement. Recheck
                # before processing a Yjs frame after a plan change. Chat
                # frames reuse the socket's short-lived authorization cache and
                # are additionally rechecked by the periodic heartbeat.
                await websocket.close(code=4003, reason="Collaboration is unavailable")
                break

            if not ingress.try_put(data, chat_rate_checked=chat_rate_checked):
                await _send_collab_denial(
                    websocket,
                    "frame_rate_limited",
                    "Too many queued collaboration frames",
                )
                continue

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.error("Collab: handler error", extra={"error_type": type(exc).__name__})
    finally:
        ingress.close()
        await _stop_background_task(frame_worker, "collaboration frame worker")
        await _stop_background_task(heartbeat_task, "collaboration heartbeat")
        reset_chat_rate_limit(client_id)
        reset_collab_frame_budget(client_id)
        await room.remove(client_id)
        await collab_manager.maybe_cleanup(resume_id)
        logger.info(
            "Collab: %s left %s (room=%d)",
            user_name,
            resume_id[:8],
            room.size,
        )


async def _request_cancellation(job_id: str):
    """
    Idempotently cancel a job through the shared REST/WS cancellation service.

    The durable arbiter is the linearization point; only the first request
    publishes the single ``job.cancelled`` terminal event.  Repeat requests
    return the existing terminal state without appending anything.
    """
    try:
        r = await get_redis_client()
        from ..database.connection import get_async_db_session
        from ..services.job_cancellation import request_job_cancellation

        async with get_async_db_session() as session:
            return await request_job_cancellation(
                session,
                r,
                job_id,
                reason_code="ws_cancelled",
            )
    except Exception as exc:
        logger.error(
            "Failed to cancel job %s",
            sanitize_for_log(job_id),
            extra={"error_type": type(exc).__name__},
        )
        return None
