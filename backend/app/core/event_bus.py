"""
EventBusManager — Redis Pub/Sub → WebSocket bridge with Stream replay.

Design:
- One singleton per FastAPI OS process.
- Each job_id gets exactly ONE asyncio listener task that subscribes to
  the Redis Pub/Sub channel latexy:events:{job_id}.
- Multiple WebSocket clients can subscribe to the same job_id; the
  listener task fans out to all of them.
- On reconnect, the client sends last_event_id and replay_events() calls
  XREAD on latexy:stream:{job_id} to deliver missed events.
- Replay runs before live delivery for that socket: Pub/Sub is subscribed
  first (so nothing is lost), live frames are buffered while replay is in
  flight, and the buffer is flushed only after replay has finished.
- The listener task auto-cancels when no more clients are subscribed
  to a job.

Concurrency: all state transitions are serialized with an asyncio lock.  Each
WebSocket also owns a send lock so replay and live fan-out cannot interleave on
the wire.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from fastapi import WebSocket
from starlette.websockets import WebSocketState

from .log_sanitize import sanitize_for_log
from .logging import get_logger

logger = get_logger(__name__)

_STREAM_PREFIX = "latexy:stream:"
_PUBSUB_PREFIX = "latexy:events:"
_REPLAY_PAGE_SIZE = 500
_STREAM_ID_RE = re.compile(r"^\d+-\d+$")
# A bounded scan for UUID cursors.  Streams are capped at roughly 1,000-10,000
# entries by their MAXLEN, so this only guards against pathological data.
_MAX_REPLAY_SCAN_PAGES = 40


class ReplayError(RuntimeError):
    """Replay could not be completed; the caller must report it to the client."""


class InvalidReplayCursor(ReplayError):
    """``last_event_id`` is neither a Stream ID nor a known event UUID."""


class EventBusManager:
    """
    Per-FastAPI-process singleton.

    Call await event_bus.init(async_redis_client) once during lifespan
    startup before accepting WebSocket connections.
    """

    def __init__(self):
        self._redis = None
        self._lock = asyncio.Lock()
        # job_id → set of WebSocket instances
        self._connections: Dict[str, Set[WebSocket]] = {}
        # job_id → running asyncio.Task
        self._listeners: Dict[str, asyncio.Task] = {}
        # job_id → sockets whose replay has not completed yet
        self._replaying: Dict[str, Set[WebSocket]] = {}
        # job_id → socket → live envelopes received during replay
        self._buffers: Dict[str, Dict[WebSocket, List[str]]] = {}
        # One serialized wire per socket so replay and live frames never mix.
        self._send_locks: Dict[WebSocket, asyncio.Lock] = {}

    # ---------------------------------------------------------------- #
    #  Initialisation                                                   #
    # ---------------------------------------------------------------- #

    async def init(self, redis_client: Any) -> None:
        """Store the async Redis client.  Called during lifespan startup."""
        async with self._lock:
            self._redis = redis_client
        logger.info("EventBusManager initialised")

    # ---------------------------------------------------------------- #
    #  Subscribe / disconnect                                           #
    # ---------------------------------------------------------------- #

    async def subscribe(
        self,
        job_id: str,
        websocket: WebSocket,
        last_event_id: Optional[str] = None,
        on_subscribed: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> int:
        """
        Register a WebSocket for job_id.  Replays missed events if
        last_event_id is provided.  Starts a listener task if one isn't
        already running for this job.

        ``on_subscribed`` runs after the Pub/Sub listener is active but before
        replay starts, so the protocol ack is the first frame and any live
        event published during replay is buffered rather than delivered early.

        Returns the number of replayed events.
        """
        # Validate and resolve the cursor before creating any subscription
        # state; a typed rejection must not leave a half-registered socket.
        resolved_cursor = (
            await self._resolve_last_event_id(job_id, last_event_id)
            if last_event_id
            else None
        )

        listener_started: Optional[asyncio.Event] = None
        async with self._lock:
            if self._redis is None:
                raise RuntimeError("EventBusManager is not initialized")

            # Buffer first: the listener may already be running for another
            # subscriber of this job and must never race the registration.
            self._send_locks.setdefault(websocket, asyncio.Lock())
            self._replaying.setdefault(job_id, set()).add(websocket)
            self._buffers.setdefault(job_id, {})[websocket] = []
            self._connections.setdefault(job_id, set()).add(websocket)

            listener = self._listeners.get(job_id)
            if listener is None or listener.done():
                # Subscribe to the Pub/Sub channel NOW, before replay, so we do
                # not miss events published during the replay window.
                channel = f"{_PUBSUB_PREFIX}{job_id}"
                pubsub = self._redis.pubsub()
                try:
                    await pubsub.subscribe(channel)
                except (asyncio.CancelledError, Exception):
                    self._connections[job_id].discard(websocket)
                    if not self._connections[job_id]:
                        self._connections.pop(job_id, None)
                    self._discard_replay_state(job_id, websocket)
                    try:
                        await pubsub.aclose()
                    except Exception as cleanup_exc:
                        logger.debug(
                            "[EventBus] failed subscription cleanup: %s",
                            cleanup_exc,
                        )
                    raise
                logger.debug(f"[EventBus] subscribed to {sanitize_for_log(channel)} (pre-replay)")

                listener_started = asyncio.Event()
                self._listeners[job_id] = asyncio.create_task(
                    self._pubsub_listener(job_id, pubsub, listener_started),
                    name=f"pubsub:{job_id}",
                )

        # Ensure the task owns its Pub/Sub cleanup before subscribe returns.
        # Immediate unsubscribe can otherwise cancel a never-started coroutine
        # and leak the already-subscribed Pub/Sub connection.
        if listener_started is not None:
            try:
                await listener_started.wait()
            except asyncio.CancelledError:
                # Cancellation may win the scheduling race before the new
                # listener has entered its try/finally.  Let it claim cleanup
                # ownership before stopping it.
                await listener_started.wait()
                await self.disconnect(job_id, websocket)
                raise

        send_lock = self._send_locks.get(websocket) or asyncio.Lock()
        try:
            async with send_lock:
                if on_subscribed is not None:
                    await on_subscribed()
                try:
                    replayed = (
                        await self._replay_events(job_id, websocket, resolved_cursor)
                        if resolved_cursor
                        else 0
                    )
                except BaseException:
                    self._finish_replay(job_id, websocket, keep_buffer=False)
                    raise
                pending = self._finish_replay(job_id, websocket, keep_buffer=True) or []
                # The send lock is still held: live fan-out cannot slip a new
                # frame between the last replayed event and this flush.
                for envelope in pending:
                    try:
                        await websocket.send_text(envelope)
                    except Exception as exc:
                        # The socket closed while replay/live delivery was in
                        # flight.  Drop this connection instead of failing the
                        # whole route with a transport error.
                        logger.debug(
                            "[EventBus] buffered send failed",
                            extra={"error_type": type(exc).__name__},
                        )
                        await self.disconnect(job_id, websocket)
                        return replayed
            return replayed
        except BaseException:
            await self.disconnect(job_id, websocket)
            raise

    async def disconnect(self, job_id: str, websocket: WebSocket) -> None:
        """Remove a WebSocket from job_id subscriptions."""
        task: Optional[asyncio.Task] = None
        async with self._lock:
            conns = self._connections.get(job_id)
            if conns:
                conns.discard(websocket)
                if not conns:
                    del self._connections[job_id]
                    task = self._listeners.pop(job_id, None)
            self._discard_replay_state(job_id, websocket)
            if not any(websocket in sockets for sockets in self._connections.values()):
                self._send_locks.pop(websocket, None)

        if task is not None:
            await self._stop_listener(task)

    async def disconnect_all(self, websocket: WebSocket) -> None:
        """Remove a WebSocket from ALL job subscriptions (called on WS close)."""
        job_ids = list(self._connections.keys())
        for job_id in job_ids:
            await self.disconnect(job_id, websocket)

    async def shutdown(self) -> None:
        """Cancel and await every Pub/Sub listener owned by this process."""
        async with self._lock:
            tasks = list(self._listeners.values())
            self._listeners.clear()
            self._connections.clear()
            self._replaying.clear()
            self._buffers.clear()
            self._send_locks.clear()
            self._redis = None

        if tasks:
            await asyncio.gather(*(self._stop_listener(task) for task in tasks))

    @staticmethod
    async def _stop_listener(task: asyncio.Task) -> None:
        """Cancel a listener and wait until its Pub/Sub cleanup finishes."""
        if task is asyncio.current_task():
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # ---------------------------------------------------------------- #
    #  Internal: replay state                                           #
    # ---------------------------------------------------------------- #

    def _discard_replay_state(self, job_id: str, websocket: WebSocket) -> None:
        replaying = self._replaying.get(job_id)
        if replaying is not None:
            replaying.discard(websocket)
            if not replaying:
                self._replaying.pop(job_id, None)
        buffered = self._buffers.get(job_id)
        if buffered is not None:
            buffered.pop(websocket, None)
            if not buffered:
                self._buffers.pop(job_id, None)

    def _finish_replay(
        self,
        job_id: str,
        websocket: WebSocket,
        *,
        keep_buffer: bool,
    ) -> Optional[List[str]]:
        """Leave replay mode and return any buffered live envelopes."""
        replaying = self._replaying.get(job_id)
        if replaying is not None:
            replaying.discard(websocket)
            if not replaying:
                self._replaying.pop(job_id, None)
        buffered = self._buffers.get(job_id)
        pending = buffered.pop(websocket, None) if buffered is not None else None
        if buffered is not None and not buffered:
            self._buffers.pop(job_id, None)
        return pending if keep_buffer else None

    # ---------------------------------------------------------------- #
    #  Internal: Pub/Sub listener task                                  #
    # ---------------------------------------------------------------- #

    async def _deliver(self, job_id: str, websocket: WebSocket, data: str) -> bool:
        """Send one live envelope, or buffer it while replay is in progress."""
        send_lock = self._send_locks.get(websocket)
        if send_lock is None:
            return False
        async with send_lock:
            if websocket in self._replaying.get(job_id, set()):
                buffered = self._buffers.get(job_id, {}).get(websocket)
                if buffered is not None:
                    buffered.append(data)
                    return True
            if websocket.client_state != WebSocketState.CONNECTED:
                return False
            try:
                await websocket.send_text(data)
                return True
            except Exception as exc:
                logger.debug(
                    "[EventBus] WS send failed",
                    extra={"error_type": type(exc).__name__},
                )
                return False

    async def _pubsub_listener(
        self,
        job_id: str,
        pubsub: Any,
        started: Optional[asyncio.Event] = None,
    ) -> None:
        """
        Fan out Pub/Sub messages for job_id to all registered WebSocket
        clients.  Accepts a pre-subscribed pubsub object so that the
        subscription is active before replay begins.  Auto-exits when no
        clients remain or on error.
        """
        channel = f"{_PUBSUB_PREFIX}{job_id}"
        listener_task = asyncio.current_task()
        if started is not None:
            started.set()
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                data: str = message["data"]

                # Fan out to all WebSocket clients subscribed to this job
                conns = list(self._connections.get(job_id, []))
                if not conns:
                    break  # No one listening — exit the task

                dead: List[WebSocket] = []
                for ws in conns:
                    if not await self._deliver(job_id, ws, data):
                        dead.append(ws)

                for ws in dead:
                    await self.disconnect(job_id, ws)
                if not self._connections.get(job_id):
                    break

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error(
                "[EventBus] listener error for %s",
                sanitize_for_log(job_id),
                extra={"error_type": type(exc).__name__},
            )
        finally:
            # A replacement can be installed while this task awaits Redis
            # cleanup.  Only remove the registration if it is still ours.
            if self._listeners.get(job_id) is listener_task:
                self._listeners.pop(job_id, None)
            try:
                await pubsub.unsubscribe(channel)
            except Exception as exc:
                logger.debug(
                    "EventBus pubsub unsubscribe failed",
                    extra={"error_type": type(exc).__name__},
                )
            finally:
                try:
                    await pubsub.aclose()
                except Exception as exc:
                    logger.debug(
                        "EventBus pubsub close failed",
                        extra={"error_type": type(exc).__name__},
                    )
            logger.debug(f"[EventBus] listener exited for {sanitize_for_log(job_id)}")

    # ---------------------------------------------------------------- #
    #  Internal: Stream replay                                          #
    # ---------------------------------------------------------------- #

    async def _resolve_last_event_id(self, job_id: str, cursor: str) -> str:
        """Accept both a Redis Stream ID and a stored event UUID.

        Returns a Stream ID suitable for ``XREAD``.  Unknown/garbage values
        raise :class:`InvalidReplayCursor` so the WebSocket route can send a
        typed error instead of silently replaying zero events.
        """
        if not isinstance(cursor, str) or not cursor:
            raise InvalidReplayCursor(
                "last_event_id must be a Redis Stream ID or an event UUID"
            )
        if cursor == "0" or _STREAM_ID_RE.fullmatch(cursor):
            return cursor

        try:
            event_uuid = str(uuid.UUID(cursor))
        except (TypeError, ValueError, AttributeError) as exc:
            raise InvalidReplayCursor(
                "last_event_id must be a Redis Stream ID or an event UUID"
            ) from exc

        stream_key = f"{_STREAM_PREFIX}{job_id}"
        start = "-"
        for _ in range(_MAX_REPLAY_SCAN_PAGES):
            try:
                entries = await self._redis.xrange(
                    stream_key, min=start, max="+", count=_REPLAY_PAGE_SIZE
                )
            except Exception as exc:
                raise ReplayError("event stream unavailable") from exc
            if not entries:
                break
            for msg_id, fields in entries:
                stored_id = fields.get("event_id")
                if stored_id == event_uuid:
                    return msg_id
                payload = fields.get("payload")
                if payload:
                    try:
                        if json.loads(payload).get("event_id") == event_uuid:
                            return msg_id
                    except (TypeError, ValueError):
                        continue
            if len(entries) < _REPLAY_PAGE_SIZE:
                break
            start = f"({entries[-1][0]}"

        raise InvalidReplayCursor(
            "last_event_id event UUID was not found in this job stream"
        )

    async def _replay_events(
        self,
        job_id: str,
        websocket: WebSocket,
        last_event_id: str,
    ) -> int:
        """Replay every stream entry after *last_event_id*.

        The cursor may be a Redis Stream ID or a stored event UUID.  Pages of
        500 are looped until the stream is exhausted, so a verbose job cannot
        truncate replay before its terminal event.  Each envelope is wrapped
        exactly like the live listener sends it.
        """
        stream_key = f"{_STREAM_PREFIX}{job_id}"
        cursor = await self._resolve_last_event_id(job_id, last_event_id)
        count = 0

        while True:
            try:
                entries = await self._redis.xread(
                    {stream_key: cursor},
                    count=_REPLAY_PAGE_SIZE,
                )
            except Exception as exc:
                raise ReplayError("event stream unavailable") from exc

            if not entries:
                break

            page_count = 0
            last_entry_id: Optional[str] = None
            for _stream, messages in entries:
                for msg_id, fields in messages:
                    last_entry_id = msg_id
                    page_count += 1
                    payload = fields.get("payload")
                    if not payload:
                        continue
                    try:
                        event = json.loads(payload)
                        envelope = json.dumps(
                            {"type": "event", "event": event, "stream_id": msg_id}
                        )
                        await websocket.send_text(envelope)
                        count += 1
                    except Exception as exc:
                        logger.warning(
                            "[EventBus] replay send failed",
                            extra={"error_type": type(exc).__name__},
                        )
                        raise ReplayError("replay delivery failed") from exc

            if page_count < _REPLAY_PAGE_SIZE or last_entry_id is None:
                break
            cursor = last_entry_id

        return count


# Singleton — imported by ws_routes.py and main.py
event_bus = EventBusManager()
