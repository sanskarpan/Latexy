"""
Collaboration manager for Feature 40 — Real-Time Collaboration (Multi-Cursor CRDT).

Implements a Y.js WebSocket relay server in Python.  The server does not
interpret CRDT semantics while relaying — it merely:

  1. Relays binary Y.js messages between all clients in the same room.
  2. Persists update bytes in Redis behind a compacted document snapshot so
     late-joining clients can catch up without replaying the whole history.

Persistence model
─────────────────
Every accepted update is appended to a bounded Redis list with a monotonically
increasing sequence number.  When the tail grows past a byte/count trigger the
list is merged with the latest snapshot into a compacted Yjs update (a real
Yrs/Yjs merge, not base64 concatenation) and the consumed tail is dropped.  A
SYNC_STEP1 carries the client's state vector, so catch-up sends only the
updates that client is missing instead of every stored operation.

Y.js / lib0 binary protocol summary
─────────────────────────────────────
  MSG_SYNC (0):
    SYNC_STEP1 (0) + varBuffer(stateVector)  → client requests server state
    SYNC_STEP2 (1) + varBuffer(updateBytes)  → server responds with full state
    MSG_UPDATE  (2) + varBuffer(updateBytes) → incremental document update
  MSG_AWARENESS (1) + varBuffer(awarenessUpdate) → cursor / presence info
  MSG_QUERY_AWARENESS (3) → ask peers to re-broadcast their awareness

All integers use lib0 variable-length unsigned encoding (see helpers below).

Multi-process fan-out
─────────────────────
The API runs several uvicorn workers in production, so two peers editing the
same resume usually land in different processes.  Every frame a room relays is
therefore also published to the Redis Pub/Sub channel ``latexy:collab:{id}``;
each process runs one listener task per live room and re-broadcasts frames that
originated elsewhere.  The same channel carries access-revocation control
messages so that removing a collaborator terminates their live sockets on
whichever worker they happen to be connected to.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
import unicodedata
import uuid
from collections import deque
from dataclasses import dataclass
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from fastapi.websockets import WebSocket
from pycrdt import get_update as yjs_get_update
from pycrdt import merge_updates as yjs_merge_updates

from ..core.log_sanitize import sanitize_for_log
from ..core.logging import get_logger
from ..core.redis import get_redis_client

logger = get_logger(__name__)

# ── lib0 message type constants ───────────────────────────────────────────────
MSG_SYNC = 0
MSG_AWARENESS = 1
MSG_QUERY_AWARENESS = 3
# Protocol extension outside the y-protocol range. Existing Yjs clients ignore
# this frame until they opt into chat support.
MSG_CHAT = 62

SYNC_STEP1 = 0
SYNC_STEP2 = 1
MSG_UPDATE = 2

# Latexy protocol extension, deliberately outside the y-protocol range: the
# server uses it to tell a client that one of its frames was refused.  Stock
# y-websocket clients ignore unknown message types, so it is safe to send.
MSG_PERMISSION_DENIED = 63

# Collaborator roles allowed to mutate the shared Y.Doc.  "commenter" and
# "viewer" are read-only on the document — comments are written through the
# REST comment API (comment_routes.py), never through the CRDT stream.
EDIT_ROLES = frozenset({"owner", "editor"})

# Redis TTL for collaboration document state (24 h)
_COLLAB_TTL = 86_400

# Persistence bounds.  A compacted snapshot plus the unconsumed update tail may
# never exceed this many encoded bytes; otherwise a single room could exhaust
# the shared Redis instance.  8 MiB is also comfortably below uvicorn's 16 MiB
# inbound websocket limit, so a full-document SYNC_STEP2 can always be sent.
COLLAB_MAX_ROOM_BYTES = 8 * 1024 * 1024

# The update tail is compacted once either trigger is crossed.  Compaction
# rewrites the tail into the snapshot, so the tail normally stays far below
# these limits.
COLLAB_COMPACT_LOG_ENTRIES = 100
COLLAB_COMPACT_LOG_BYTES = 512 * 1024

# Hard cap on the uncompacted tail.  This is a safety bound, not a truncation
# point: reaching it without a successful compaction means the room is at its
# storage budget, so further writes are refused.  The previous code instead ran
# LTRIM, silently dropping the oldest operations and corrupting the document.
COLLAB_MAX_UPDATE_LOG_ENTRIES = 1_000

# A compaction owns the room for at most this long.  The lock is release-by-
# token so a slow worker cannot delete a newer worker's lock.
_COLLAB_COMPACT_LOCK_MS = 15_000

# Pub/Sub channel prefix used to bridge rooms across API worker processes.
_COLLAB_CHANNEL_PREFIX = "latexy:collab:"

# Identifies this OS process so it can ignore the frames it published itself.
_PROCESS_ID = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"

# WebSocket close code sent to a collaborator whose access was revoked.
CLOSE_ACCESS_REVOKED = 4003

# A role change is NOT a revocation: the socket has to drop so the client
# re-handshakes and picks up the new role, but the client must reconnect rather
# than lock its buffer read-only. Sharing 4003 meant promoting someone
# viewer->editor left them with LESS access than before — the frontend saw
# "access revoked" and locked the editor.
CLOSE_ROLE_CHANGED = 4005


class CollabAccess(Enum):
    """A live check can require reauthorization without revoking access."""

    ALLOWED = "allowed"
    REVOKED = "revoked"
    ROLE_CHANGED = "role_changed"


AccessCheck = Callable[[], Awaitable[bool | CollabAccess]]

# Maximum accepted size of a single collaboration frame (256 KiB). Oversized
# frames are dropped to bound Redis writes and broadcast amplification.
MAX_COLLAB_MESSAGE_BYTES = 256 * 1024

# Chat is deliberately much smaller than binary Yjs updates and is never
# persisted. These limits bound JSON parsing, fan-out, and memory per sender.
MAX_CHAT_FRAME_BYTES = 4 * 1024
MAX_CHAT_TEXT_BYTES = 2 * 1024
_CHAT_MESSAGES_PER_WINDOW = 20
_CHAT_RATE_WINDOW_SECONDS = 10.0
# The Redis-side limiter is a token bucket: the burst capacity equals the
# configured window allowance, and tokens refill at the window rate.  A slow
# relay therefore cannot stretch a burst past the window, because admission is
# decided when the frame arrives rather than when it is processed.
_CHAT_TOKEN_REFILL_PER_SECOND = _CHAT_MESSAGES_PER_WINDOW / _CHAT_RATE_WINDOW_SECONDS
_CHAT_RATE_KEY_TTL_SECONDS = 60
_CHAT_SEND_TIMEOUT_SECONDS = 2.0
_CHAT_RATE_BACKEND_TIMEOUT_SECONDS = 1.0
_CHAT_RATE_WARNING_INTERVAL_SECONDS = 60.0
_MAX_LOCAL_CHAT_BUCKETS = 4096
_chat_timestamps: dict[str, deque[float]] = {}

# Short-lived per-socket authorization cache for best-effort chat fan-out and
# chat ingress. Chat is never persisted, and every revocation path closes the
# affected sockets (locally and through Redis Pub/Sub), so re-running the full
# entitlement + database check for every recipient on every frame only adds
# latency. Interactive Yjs frames keep their live per-frame check.
_COLLAB_ACCESS_CACHE_TTL_SECONDS = 30.0

# General per-connection frame budget for ALL collaboration frames, not just
# chat.  The size cap alone allows a peer to force repeated 256 KiB reads and
# Redis/fan-out work; this bounds both the frame count and the bytes admitted
# per rolling window before any ACL/database work runs.
_COLLAB_FRAMES_PER_WINDOW = 240
_COLLAB_BYTES_PER_WINDOW = 4 * 1024 * 1024
_COLLAB_FRAME_WINDOW_SECONDS = 10.0
_MAX_LOCAL_FRAME_BUCKETS = 4096
# client_id → deque[(monotonic_timestamp, bytes)]
_collab_frame_buckets: dict[str, deque[tuple[float, int]]] = {}
_last_chat_rate_warning = float("-inf")
# Token bucket shared by every API worker.  Redis TIME keeps the refill clock
# consistent across processes.  ARGV: capacity, refill tokens/second, TTL.
_CHAT_RATE_LUA = """
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local ttl = tonumber(ARGV[3])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local state = redis.call('HMGET', KEYS[1], 'tokens', 'updated')
local tokens = tonumber(state[1])
local updated = tonumber(state[2])
if tokens == nil or updated == nil then
  tokens = capacity
  updated = now
end
local elapsed = now - updated
if elapsed < 0 then elapsed = 0 end
tokens = math.min(capacity, tokens + elapsed * refill)
local allowed = 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
end
redis.call('HSET', KEYS[1], 'tokens', tostring(tokens), 'updated', tostring(now))
redis.call('EXPIRE', KEYS[1], ttl)
return allowed
"""
_EMAIL_LIKE_LABEL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_BIDI_LABEL_CONTROLS = frozenset({"\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2066", "\u2067", "\u2068", "\u2069"})


# ── lib0 variable-length uint helpers ────────────────────────────────────────

def _encode_varuint(n: int) -> bytes:
    """Encode *n* as a lib0 variable-length unsigned integer."""
    buf: list[int] = []
    while n > 127:
        buf.append((n & 0x7F) | 0x80)
        n >>= 7
    buf.append(n)
    return bytes(buf)


def _decode_varuint(data: bytes, pos: int) -> Tuple[int, int]:
    """
    Decode a lib0 varuint starting at *pos*.
    Returns ``(value, new_pos)``.
    Raises ``ValueError`` on truncated data.
    """
    result = 0
    shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("Truncated data while reading varuint")
        b = data[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            break
        shift += 7
    return result, pos


def _encode_varbuffer(payload: bytes) -> bytes:
    """Prefix *payload* with its lib0 varuint length."""
    return _encode_varuint(len(payload)) + payload


def _decode_varbuffer(data: bytes, pos: int) -> Tuple[bytes, int]:
    """
    Read a lib0 varbuffer starting at *pos*.
    Returns ``(payload_bytes, new_pos)``.
    """
    length, pos = _decode_varuint(data, pos)
    if pos + length > len(data):
        raise ValueError("Truncated data while reading varbuffer")
    return data[pos : pos + length], pos + length


# ── Message builders ──────────────────────────────────────────────────────────

def _build_sync_step2(update: bytes) -> bytes:
    """Build a MSG_SYNC + SYNC_STEP2 message wrapping *update*."""
    return _encode_varuint(MSG_SYNC) + _encode_varuint(SYNC_STEP2) + _encode_varbuffer(update)


def _build_permission_denied(code: str, message: str) -> bytes:
    """Build a MSG_PERMISSION_DENIED message carrying a JSON reason payload."""
    payload = json.dumps({"code": code, "message": message}).encode("utf-8")
    return _encode_varuint(MSG_PERMISSION_DENIED) + _encode_varbuffer(payload)


@dataclass(frozen=True)
class ChatMessage:
    """Validated, plain-text chat content received from one room participant."""

    text: str


def _safe_chat_label(value: Optional[str]) -> str:
    """Return a bounded, plain-text display name; never fall back to an id."""
    label = (value or "").strip()
    if (
        not label
        or "@" in label
        or _EMAIL_LIKE_LABEL.fullmatch(label)
        or len(label.encode("utf-8", errors="ignore")) > 320
    ):
        return "Collaborator"
    if any(
        unicodedata.category(char) in {"Cc", "Cf", "Cs"}
        or char in _BIDI_LABEL_CONTROLS
        for char in label
    ):
        return "Collaborator"
    return label[:80] or "Collaborator"


def _build_chat_frame(text: str, sender_id: str, sender_label: Optional[str] = None) -> bytes:
    """Build a canonical ephemeral chat frame with minimal sender metadata."""
    encoded_text = text.encode("utf-8")
    if not text or len(encoded_text) > MAX_CHAT_TEXT_BYTES:
        raise ValueError("chat text exceeds the bound")
    if not sender_id or len(sender_id) > 128 or any(ord(char) < 32 for char in sender_id):
        raise ValueError("invalid chat sender")
    payload = json.dumps(
        {
            "type": "chat",
            "text": text,
            "sender_id": sender_id,
            "sender_label": _safe_chat_label(sender_label),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    frame = _encode_varuint(MSG_CHAT) + _encode_varbuffer(payload)
    if len(frame) > MAX_CHAT_FRAME_BYTES:
        raise ValueError("chat frame exceeds the bound")
    return frame


def _parse_chat_frame(data: bytes) -> Optional[ChatMessage]:
    """Strictly decode one client chat frame; never interpret HTML."""
    if len(data) > MAX_CHAT_FRAME_BYTES:
        return None
    try:
        msg_type, pos = _decode_varuint(data, 0)
        if msg_type != MSG_CHAT:
            return None
        raw, end = _decode_varbuffer(data, pos)
        if end != len(data):
            return None
        decoded = raw.decode("utf-8", errors="strict")
        payload = json.loads(decoded)
    except (UnicodeDecodeError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict) or set(payload) != {"type", "text"}:
        return None
    if payload.get("type") != "chat" or not isinstance(payload.get("text"), str):
        return None
    text = payload["text"]
    try:
        text_bytes = text.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        # json.loads accepts escaped lone UTF-16 surrogates, but they are not
        # valid UTF-8 text and must not escape the parser into the websocket
        # handler's disconnect path.
        return None
    if not text or len(text_bytes) > MAX_CHAT_TEXT_BYTES:
        return None
    if any(ord(char) < 32 and char not in "\n\t" for char in text):
        return None
    return ChatMessage(text=text)


def is_chat_frame(data: bytes) -> bool:
    """Return whether the bounded frame header identifies the chat extension."""
    try:
        msg_type, _ = _decode_varuint(data, 0)
    except ValueError:
        return False
    return msg_type == MSG_CHAT


def _chat_rate_allowed(client_id: str, *, bucket_key: Optional[str] = None) -> bool:
    now = time.monotonic()
    key = bucket_key or client_id
    timestamps = _chat_timestamps.get(key)
    if timestamps is None:
        if len(_chat_timestamps) >= _MAX_LOCAL_CHAT_BUCKETS:
            cutoff = now - _CHAT_RATE_WINDOW_SECONDS
            for stale_key, stale_timestamps in list(_chat_timestamps.items()):
                if not stale_timestamps or stale_timestamps[-1] <= cutoff:
                    _chat_timestamps.pop(stale_key, None)
            if len(_chat_timestamps) >= _MAX_LOCAL_CHAT_BUCKETS:
                return False
        timestamps = deque()
        _chat_timestamps[key] = timestamps
    while timestamps and now - timestamps[0] >= _CHAT_RATE_WINDOW_SECONDS:
        timestamps.popleft()
    if len(timestamps) >= _CHAT_MESSAGES_PER_WINDOW:
        return False
    timestamps.append(now)
    return True


async def _chat_user_rate_allowed(
    resume_id: str,
    client_id: str,
    user_id: Optional[str],
) -> bool:
    """Apply one bounded user/resume budget, shared through Redis when possible."""
    if not user_id:
        return _chat_rate_allowed(client_id)
    digest = hashlib.sha256(f"{user_id}:{resume_id}".encode("utf-8")).hexdigest()[:32]
    key = f"latexy:collab:chat-rate:{digest}"
    try:
        redis = await asyncio.wait_for(
            get_redis_client(), timeout=_CHAT_RATE_BACKEND_TIMEOUT_SECONDS
        )
        allowed = await asyncio.wait_for(
            redis.eval(
                _CHAT_RATE_LUA,
                1,
                key,
                _CHAT_MESSAGES_PER_WINDOW,
                _CHAT_TOKEN_REFILL_PER_SECOND,
                _CHAT_RATE_KEY_TTL_SECONDS,
            ),
            timeout=_CHAT_RATE_BACKEND_TIMEOUT_SECONDS,
        )
        return int(allowed) == 1
    except Exception as exc:
        # Redis is not required for ordinary Yjs traffic. If unavailable, use
        # a capped user/resume guard and never retain unbounded local state.
        _warn_chat_rate_backend_unavailable(exc)
        return _chat_rate_allowed(client_id, bucket_key=f"user:{digest}")


def _warn_chat_rate_backend_unavailable(exc: Exception) -> None:
    """Emit at most one metadata-only outage warning per interval."""
    global _last_chat_rate_warning
    now = time.monotonic()
    if now - _last_chat_rate_warning >= _CHAT_RATE_WARNING_INTERVAL_SECONDS:
        _last_chat_rate_warning = now
        logger.warning("Collab chat rate backend unavailable (%s)", type(exc).__name__)


def reset_chat_rate_limit(client_id: str) -> None:
    """Drop per-connection chat-rate state when a socket disconnects."""
    _chat_timestamps.pop(client_id, None)


def collab_frame_budget_allowed(client_id: str, size: int) -> bool:
    """Admit one collaboration frame within a per-connection rolling budget.

    Counts every frame type (sync, awareness, update, chat) before the route
    performs entitlement/ACL work.  A rejected frame is not recorded, so a
    flood cannot grow the bucket and the connection recovers after the window.
    """
    now = time.monotonic()
    bucket = _collab_frame_buckets.get(client_id)
    if bucket is None:
        if len(_collab_frame_buckets) >= _MAX_LOCAL_FRAME_BUCKETS:
            cutoff = now - _COLLAB_FRAME_WINDOW_SECONDS
            for stale_key, stale in list(_collab_frame_buckets.items()):
                if not stale or stale[-1][0] <= cutoff:
                    _collab_frame_buckets.pop(stale_key, None)
            if len(_collab_frame_buckets) >= _MAX_LOCAL_FRAME_BUCKETS:
                return False
        bucket = deque()
        _collab_frame_buckets[client_id] = bucket

    while bucket and now - bucket[0][0] >= _COLLAB_FRAME_WINDOW_SECONDS:
        bucket.popleft()

    frame_count = len(bucket)
    byte_count = sum(item[1] for item in bucket)
    if (
        frame_count >= _COLLAB_FRAMES_PER_WINDOW
        or byte_count + max(0, size) > _COLLAB_BYTES_PER_WINDOW
    ):
        return False
    bucket.append((now, max(0, size)))
    return True


def reset_collab_frame_budget(client_id: str) -> None:
    """Drop per-connection frame-budget state when a socket disconnects."""
    _collab_frame_buckets.pop(client_id, None)


# Minimal valid Y.js empty-document update (0 structs, 0 deletes)
_EMPTY_YJS_UPDATE: bytes = bytes([0, 0])


# ── Room ─────────────────────────────────────────────────────────────────────

class CollabRoom:
    """
    Holds all WebSocket connections for one ``resume_id``.
    All mutations are protected by an ``asyncio.Lock``.
    """

    def __init__(self, resume_id: str) -> None:
        self.resume_id = resume_id
        # Maps client_id → (websocket, user_info)
        self._clients: Dict[str, Tuple[WebSocket, dict]] = {}
        self._access_checks: Dict[str, AccessCheck] = {}
        # client_id → (monotonic_checked_at, allowed). Populated only by
        # bounded chat delivery; every membership change clears the entry.
        self._access_cache: Dict[str, Tuple[float, bool]] = {}
        self._lock = asyncio.Lock()

    # ── Connection management ─────────────────────────────────────────────

    async def add(
        self, client_id: str, ws: WebSocket, user_info: dict,
        *, access_check: Optional[AccessCheck] = None,
    ) -> None:
        async with self._lock:
            self._clients[client_id] = (ws, user_info)
            self._access_cache.pop(client_id, None)
            if access_check is not None:
                self._access_checks[client_id] = access_check

    async def remove(self, client_id: str) -> None:
        async with self._lock:
            self._clients.pop(client_id, None)
            self._access_checks.pop(client_id, None)
            self._access_cache.pop(client_id, None)

    async def invalidate_access(self, client_id: str) -> None:
        """Drop one cached allow decision after an authorization change."""
        self._access_cache.pop(client_id, None)

    async def prime_access(self, client_id: str) -> None:
        """Cache the admission decision for the bounded chat path.

        The socket has just passed the full ticket/ACL/entitlement admission.
        Re-running that work on the first chat frame can exceed the relay's
        short timeout; revocation paths clear this entry immediately.
        """
        async with self._lock:
            if client_id in self._clients:
                self._access_cache[client_id] = (time.monotonic(), True)

    async def has_access(self, client_id: str, *, max_age: float = 0.0) -> bool:
        """Revalidate an HTTP-admitted socket before incoming or outgoing data.

        The transport supplies the current ACL/capability check at admission.
        Standalone internal rooms may omit it; all websocket connections install
        one. The default (``max_age=0``) is a live check for every Yjs frame.
        Best-effort chat paths may pass a short ``max_age`` so a burst does not
        repeat entitlement + database work for every recipient; membership
        changes and the revocation paths drop the cached entry immediately.
        """
        now = time.monotonic()
        if max_age > 0:
            cached = self._access_cache.get(client_id)
            if cached is not None and now - cached[0] < max_age:
                return cached[1]

        async with self._lock:
            entry = self._clients.get(client_id)
            check = self._access_checks.get(client_id)
        if entry is None:
            self._access_cache.pop(client_id, None)
            return False
        if check is None:
            if max_age > 0:
                self._access_cache[client_id] = (now, True)
            return True
        try:
            access = await check()
        except Exception:
            access = CollabAccess.REVOKED
        # Keep boolean callbacks supported, but never mistake a non-allow
        # result (including a role change) for truthy authorization.
        if access is True or access is CollabAccess.ALLOWED:
            if max_age > 0:
                async with self._lock:
                    # Do not resurrect a decision for a socket that left while
                    # the authorization check was in flight.
                    if client_id in self._clients:
                        self._access_cache[client_id] = (now, True)
            return True
        self._access_cache.pop(client_id, None)
        await self.remove(client_id)
        role_changed = access is CollabAccess.ROLE_CHANGED
        reason = "Role changed" if role_changed else "Collaboration is unavailable"
        if role_changed:
            try:
                # Send directly: this client is already removed and must not
                # re-enter the same ACL check through send_to().
                await entry[0].send_bytes(_build_permission_denied("role_changed", reason))
            except Exception:
                pass
        try:
            await entry[0].close(
                code=CLOSE_ROLE_CHANGED if role_changed else CLOSE_ACCESS_REVOKED,
                reason=reason,
            )
        except Exception:
            pass
        return False

    @property
    def size(self) -> int:
        return len(self._clients)

    async def all_clients(self) -> List[Tuple[str, dict]]:
        """Snapshot of ``[(client_id, user_info), ...]``."""
        async with self._lock:
            return [(cid, info) for cid, (_, info) in self._clients.items()]

    # ── Authorisation ─────────────────────────────────────────────────────

    def role_of(self, client_id: str) -> Optional[str]:
        """Role this client was authorised with at connection time."""
        entry = self._clients.get(client_id)
        return entry[1].get("role") if entry else None

    def can_edit(self, client_id: str) -> bool:
        """True if this client may mutate the shared document."""
        return self.role_of(client_id) in EDIT_ROLES

    async def close_user(
        self,
        user_id: str,
        *,
        code: int = CLOSE_ACCESS_REVOKED,
        reason: str = "Access revoked",
        notice_code: str = "access_revoked",
    ) -> int:
        """
        Terminate every socket belonging to *user_id* in this room.
        Returns the number of sockets closed.
        """
        async with self._lock:
            targets = [
                (cid, ws)
                for cid, (ws, info) in self._clients.items()
                if info.get("user_id") == user_id
            ]

        notice = _build_permission_denied(notice_code, reason)
        for cid, ws in targets:
            try:
                await ws.send_bytes(notice)
            except Exception:
                pass
            try:
                await ws.close(code=code, reason=reason[:120])
            except Exception:
                pass
            await self.remove(cid)

        return len(targets)

    # ── Messaging ─────────────────────────────────────────────────────────

    async def broadcast(
        self,
        data: bytes,
        *,
        exclude: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        """Send *data* to every client except *exclude*."""
        async with self._lock:
            snapshot = list(self._clients.items())

        if timeout is None:
            # Preserve ordered, sequential delivery for Yjs frames, including
            # a live authorization check for every recipient.
            dead: list[str] = []
            for cid, (ws, _) in snapshot:
                if cid == exclude:
                    continue
                if not await self.has_access(cid):
                    continue
                try:
                    await ws.send_bytes(data)
                except Exception:
                    dead.append(cid)
        else:
            async def send_bounded(cid: str, ws: WebSocket) -> Optional[str]:
                try:
                    # This is the best-effort chat path. Revalidating every
                    # recipient on every frame dominated chat latency; a short
                    # cache keeps interactive relay fast while revocation
                    # notifications still close sockets immediately.
                    allowed = await asyncio.wait_for(
                        self.has_access(cid, max_age=_COLLAB_ACCESS_CACHE_TTL_SECONDS),
                        timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    # A slow ACL check must not evict an already-admitted
                    # socket. Skip this best-effort frame; the next frame
                    # retries the check.
                    return None
                except Exception:
                    return None
                if not allowed:
                    return cid
                try:
                    await asyncio.wait_for(ws.send_bytes(data), timeout=timeout)
                except asyncio.TimeoutError:
                    return cid
                except Exception:
                    return cid
                return None

            tasks = [
                send_bounded(cid, ws)
                for cid, (ws, _) in snapshot
                if cid != exclude
            ]
            results = await asyncio.gather(*tasks)
            dead = [cid for cid in results if cid is not None]

        for cid in dead:
            await self.remove(cid)

    async def send_to(self, client_id: str, data: bytes) -> None:
        """Send *data* to a specific client."""
        async with self._lock:
            entry = self._clients.get(client_id)
        if entry is None:
            return
        if not await self.has_access(client_id):
            return
        ws, _ = entry
        try:
            await ws.send_bytes(data)
        except Exception:
            await self.remove(client_id)

    async def relay(
        self,
        data: bytes,
        *,
        exclude: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> None:
        """
        Deliver *data* to peers in this room — both the ones connected to this
        process and the ones connected to other API workers (via Redis).
        """
        await self.broadcast(data, exclude=exclude, timeout=timeout)
        envelope = {"kind": "frame", "data": base64.b64encode(data).decode("ascii")}
        if timeout is None:
            await _publish(self.resume_id, envelope)
        else:
            try:
                await asyncio.wait_for(_publish(self.resume_id, envelope), timeout=timeout)
            except asyncio.TimeoutError:
                # Chat delivery is best-effort and bounded; a slow Redis
                # backend must not hold a websocket receive loop indefinitely.
                logger.warning("Collab: chat publish timed out for %s", self.resume_id[:8])


# ── Manager ───────────────────────────────────────────────────────────────────

class CollabManager:
    """Singleton that maps ``resume_id → CollabRoom`` plus its Redis bridge."""

    def __init__(self) -> None:
        self._rooms: Dict[str, CollabRoom] = {}
        # resume_id → running Redis Pub/Sub listener task
        self._listeners: Dict[str, asyncio.Task] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(self, resume_id: str) -> CollabRoom:
        listener_started: Optional[asyncio.Event] = None
        async with self._lock:
            if resume_id not in self._rooms:
                self._rooms[resume_id] = CollabRoom(resume_id)

            listener = self._listeners.get(resume_id)
            if listener is None or listener.done():
                # Subscribe before starting the task so frames published while
                # the task spins up are not lost (same ordering as EventBus).
                pubsub = await _subscribe(resume_id)
                if pubsub is not None:
                    listener_started = asyncio.Event()
                    self._listeners[resume_id] = asyncio.create_task(
                        self._bridge(resume_id, pubsub, listener_started),
                        name=f"collab:{resume_id}",
                    )

            room = self._rooms[resume_id]

        # Do not hand ownership of the room back until the bridge has entered
        # its try/finally.  Otherwise immediate cleanup can cancel a task
        # before its coroutine starts, leaving the already-open Pub/Sub object
        # with no finally block capable of closing it.
        if listener_started is not None:
            await listener_started.wait()
        return room

    async def maybe_cleanup(self, resume_id: str) -> None:
        """Remove the room and its Redis listener if no clients remain."""
        task: Optional[asyncio.Task] = None
        removed = False
        async with self._lock:
            room = self._rooms.get(resume_id)
            if room is not None and room.size == 0:
                del self._rooms[resume_id]
                task = self._listeners.pop(resume_id, None)
                removed = True

        # Await cancellation outside the manager lock.  The bridge performs
        # asynchronous Redis cleanup in ``finally``; fire-and-forget
        # cancellation otherwise lets that work survive the request (and, in
        # tests, the event loop) that owned the room.
        if task is not None:
            await self._stop_listener(task)

        if removed:
            # Fold the last edits into the snapshot while the room is idle so
            # the next process (or restart) can replay from a compact state.
            await _compact_room(resume_id)

    async def shutdown(self) -> None:
        """Cancel and await every Redis bridge owned by this process."""
        async with self._lock:
            tasks = list(self._listeners.values())
            self._listeners.clear()
            self._rooms.clear()

        if tasks:
            await asyncio.gather(
                *(self._stop_listener(task) for task in tasks),
            )

    @staticmethod
    async def _stop_listener(task: asyncio.Task) -> None:
        """Cancel one listener and wait until its Pub/Sub cleanup finishes."""
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            # A task cancelled before its coroutine first runs cannot execute
            # the bridge's own CancelledError handler.
            pass

    async def revoke_access(
        self,
        resume_id: str,
        user_id: str,
        *,
        reason: str = "Access revoked",
        code: int = CLOSE_ACCESS_REVOKED,
        notice_code: str = "access_revoked",
    ) -> int:
        """
        Terminate *user_id*'s live collaboration sockets for *resume_id*, on this
        process and on every other API worker.

        Called by the collaborator management routes whenever a collaborator is
        removed or their role changes, so that revocation takes effect
        immediately instead of at the next reconnect.  Returns the number of
        sockets closed locally.
        """
        closed = 0
        room = self._rooms.get(resume_id)
        if room is not None:
            closed = await room.close_user(
                user_id, code=code, reason=reason, notice_code=notice_code
            )
            await self.maybe_cleanup(resume_id)

        await _publish(
            resume_id,
            {
                "kind": "revoke",
                "user_id": user_id,
                "reason": reason,
                "code": code,
                "notice_code": notice_code,
            },
        )
        return closed

    # ── Internal: cross-process bridge ────────────────────────────────────

    async def _bridge(
        self,
        resume_id: str,
        pubsub: Any,
        started: Optional[asyncio.Event] = None,
    ) -> None:
        """Apply envelopes published by other API workers to the local room."""
        channel = f"{_COLLAB_CHANNEL_PREFIX}{resume_id}"
        # Capture this while the loop is known to be alive.  Calling
        # asyncio.current_task() from ``finally`` is unsafe when Python closes
        # a coroutine during event-loop teardown.
        listener_task = asyncio.current_task()
        if started is not None:
            started.set()
        try:
            async for message in pubsub.listen():
                if message["type"] != "message":
                    continue
                try:
                    envelope = json.loads(message["data"])
                except (TypeError, ValueError):
                    continue
                if envelope.get("origin") == _PROCESS_ID:
                    continue  # already applied locally by the publisher

                room = self._rooms.get(resume_id)
                if room is None:
                    break  # room went away — stop listening

                kind = envelope.get("kind")
                if kind == "frame":
                    try:
                        data = base64.b64decode(envelope.get("data", ""))
                    except Exception:
                        continue
                    if data:
                        await room.broadcast(
                            data,
                            timeout=_CHAT_SEND_TIMEOUT_SECONDS if is_chat_frame(data) else None,
                        )
                elif kind == "revoke":
                    await room.close_user(
                        envelope.get("user_id", ""),
                        code=int(envelope.get("code") or CLOSE_ACCESS_REVOKED),
                        reason=envelope.get("reason", "Access revoked"),
                        notice_code=envelope.get("notice_code") or "access_revoked",
                    )

        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.error(
                "Collab: bridge error for %s",
                sanitize_for_log(resume_id[:8]),
                extra={"error_type": type(exc).__name__},
            )
        finally:
            # Only de-register if we are still the registered listener: a
            # rejoin during our (awaiting) teardown may already have installed
            # a newer task, and clobbering it would leak an untracked bridge.
            if self._listeners.get(resume_id) is listener_task:
                self._listeners.pop(resume_id, None)
            try:
                await pubsub.unsubscribe(channel)
            except Exception as exc:
                logger.debug(
                    "Collab: bridge unsubscribe failed",
                    extra={"error_type": type(exc).__name__},
                )
            finally:
                try:
                    await pubsub.aclose()
                except Exception as exc:
                    logger.debug(
                        "Collab: bridge close failed",
                        extra={"error_type": type(exc).__name__},
                    )


# Module-level singleton used by the WebSocket handler.
collab_manager = CollabManager()


# ── Cross-process Pub/Sub helpers ────────────────────────────────────────────

async def _subscribe(resume_id: str) -> Optional[Any]:
    """Subscribe to this room's Pub/Sub channel; None if Redis is unavailable."""
    channel = f"{_COLLAB_CHANNEL_PREFIX}{resume_id}"
    pubsub = None
    try:
        r = await get_redis_client()
        pubsub = r.pubsub()
        await pubsub.subscribe(channel)
        return pubsub
    except asyncio.CancelledError:
        if pubsub is not None:
            try:
                await pubsub.aclose()
            except Exception as cleanup_exc:
                logger.debug(
                    "Collab: cancelled subscribe cleanup failed",
                    extra={"error_type": type(cleanup_exc).__name__},
                )
        raise
    except Exception as exc:
        if pubsub is not None:
            try:
                await pubsub.aclose()
            except Exception as cleanup_exc:
                logger.debug(
                    "Collab: failed subscribe cleanup failed",
                    extra={"error_type": type(cleanup_exc).__name__},
                )
        logger.warning(
            "Collab: Pub/Sub subscribe failed for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )
        return None


async def _publish(resume_id: str, envelope: dict) -> None:
    """Publish an envelope to the other API workers hosting this room."""
    envelope["origin"] = _PROCESS_ID
    try:
        r = await get_redis_client()
        await r.publish(f"{_COLLAB_CHANNEL_PREFIX}{resume_id}", json.dumps(envelope))
    except Exception as exc:
        logger.warning(
            "Collab: Pub/Sub publish failed for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )


# ── Connection-time notices ───────────────────────────────────────────────────

async def notify_if_read_only(room: CollabRoom, client_id: str) -> bool:
    """
    Tell a freshly-joined client straight away when its role cannot edit.

    Without this the client only learns it is read-only after its first write
    is refused — by which point the user has already typed edits that the
    server drops, so they silently vanish on reload.  Returns True if a notice
    was sent.
    """
    if room.can_edit(client_id):
        return False
    await room.send_to(
        client_id,
        _build_permission_denied(
            "read_only",
            "Your role does not allow editing this document",
        ),
    )
    return True


# ── Per-message handler ───────────────────────────────────────────────────────

async def handle_collab_message(
    resume_id: str,
    client_id: str,
    data: bytes,
    room: CollabRoom,
    *,
    chat_authorized: Optional[bool] = None,
    chat_user_id: Optional[str] = None,
    chat_sender_label: Optional[str] = None,
    chat_access_check: Optional[Callable[[], Awaitable[bool]]] = None,
    chat_rate_checked: bool = False,
    chat_access_cache_ttl: float = 0.0,
    document_write_check: Optional[Callable[[], Awaitable[bool]]] = None,
) -> None:
    """
    Dispatch one binary Y.js message received from *client_id*.

    * SYNC_STEP1  → send all stored updates back to the requesting client
    * SYNC_STEP2 / MSG_UPDATE → persist update bytes; relay to peers
                                (rejected unless the client's role can edit)
    * MSG_AWARENESS / MSG_QUERY_AWARENESS → relay to peers (no persistence)
    * MSG_CHAT → relay validated plain-text chat only (never persisted)

    ``document_write_check`` is supplied by the websocket route and runs only
    for source updates, leaving catch-up, awareness, and chat under their own
    policies. ``chat_access_check`` is supplied by the websocket route and is deliberately
    invoked only after strict parsing and rate limiting. ``chat_authorized`` is
    an explicit internal/test override; ``None`` preserves the room-member
    assumption for internal callers, while ``False`` fails closed.
    ``chat_rate_checked`` is set by the socket route when the token bucket
    already admitted the frame at ingress, so the relay worker does not charge
    the same message twice. ``chat_access_cache_ttl`` applies only to chat
    frames and lets a burst reuse one authorization decision per socket.
    """
    if not data:
        return

    chat_frame = is_chat_frame(data)
    access_max_age = chat_access_cache_ttl if chat_frame and chat_access_cache_ttl > 0 else 0.0
    if not await room.has_access(client_id, max_age=access_max_age):
        return

    # Bound per-frame size to prevent a single peer from flooding Redis / peers
    # with arbitrarily large binary frames.
    if len(data) > MAX_COLLAB_MESSAGE_BYTES:
        logger.warning(
            "Collab: dropping oversized frame (%d bytes) from %s",
            len(data),
            client_id[:8],
        )
        return

    try:
        msg_type, pos = _decode_varuint(data, 0)
    except ValueError:
        logger.debug("Collab: malformed varuint header from %s", client_id[:8])
        return

    if msg_type == MSG_SYNC:
        try:
            sync_type, pos = _decode_varuint(data, pos)
        except ValueError:
            return

        if sync_type == SYNC_STEP1:
            # Client requests the current document state.  Its state vector lets
            # the server send only the operations this client is missing.
            try:
                state_vector, _ = _decode_varbuffer(data, pos)
            except ValueError:
                state_vector = b""
            await _send_catchup(resume_id, client_id, room, state_vector)

        elif sync_type in (SYNC_STEP2, MSG_UPDATE):
            # Actual document update — only editors and the owner may mutate
            # the document; viewers / commenters get a denial notice instead.
            if not room.can_edit(client_id):
                logger.info(
                    "Collab: rejected write from %s role=%s on %s",
                    client_id[:8],
                    room.role_of(client_id),
                    resume_id[:8],
                )
                await room.send_to(
                    client_id,
                    _build_permission_denied(
                        "read_only",
                        "Your role does not allow editing this document",
                    ),
                )
                return

            try:
                update_bytes, _ = _decode_varbuffer(data, pos)
            except ValueError:
                return

            if document_write_check is not None and not await document_write_check():
                await room.send_to(
                    client_id,
                    _build_permission_denied(
                        "feature_disabled",
                        "Document editing is unavailable",
                    ),
                )
                return

            if update_bytes:
                persisted = await _persist_update(resume_id, update_bytes)
                if persisted is CollabPersistResult.ROOM_FULL:
                    # Refuse the frame instead of broadcasting an edit that no
                    # late joiner could ever reconstruct.
                    await room.send_to(
                        client_id,
                        _build_permission_denied(
                            "document_too_large",
                            "This document has reached the collaboration size limit",
                        ),
                    )
                    return

            await room.relay(data, exclude=client_id)

    elif msg_type in (MSG_AWARENESS, MSG_QUERY_AWARENESS):
        # Cursor / presence data — relay without storage.  Allowed for every
        # role: read-only collaborators still appear in the presence list.
        await room.relay(data, exclude=client_id)

    elif msg_type == MSG_CHAT:
        message = _parse_chat_frame(data)
        if message is None:
            # Do not echo malformed input or include it in logs.  Dropping it
            # keeps the extension safe for clients that send arbitrary frames.
            return
        if not chat_rate_checked and not await _chat_user_rate_allowed(
            resume_id, client_id, chat_user_id
        ):
            await room.send_to(
                client_id,
                _build_permission_denied(
                    "chat_rate_limited",
                    "Too many chat messages",
                ),
            )
            return

        if chat_access_check is not None:
            chat_authorized = await chat_access_check()
        if chat_authorized is False:
            await room.send_to(
                client_id,
                _build_permission_denied(
                    "chat_forbidden",
                    "You no longer have access to this resume",
                ),
            )
            return
        # Never trust sender metadata supplied by the client. The canonical
        # frame carries the authenticated room client identifier plus the
        # server-derived safe display label.
        canonical = _build_chat_frame(message.text, client_id, chat_sender_label)
        await room.relay(
            canonical,
            exclude=client_id,
            timeout=_CHAT_SEND_TIMEOUT_SECONDS,
        )


# ── Redis persistence, snapshots and compaction ─────────────────────────────
#
# A room owns four Redis keys:
#
#   collab:{id}:updates       list of "seq:base64" Yjs updates (the tail)
#   collab:{id}:doc           hash: snapshot, snapshot_seq, snapshot_bytes,
#                             log_bytes (encoded byte accounting)
#   collab:{id}:seq           monotonic tail sequence counter
#   collab:{id}:compact-lock  short-lived compaction lease
#
# Every mutation that must stay consistent with an update append or a snapshot
# swap is a single Lua script.  In particular catch-up reads the snapshot and
# the tail atomically, so it can never observe a snapshot written by worker A
# while the tail entries it supersedes are still being trimmed by worker B.


class CollabPersistResult(Enum):
    """Outcome of one accepted Yjs update."""

    STORED = "stored"
    ROOM_FULL = "room_full"
    UNAVAILABLE = "unavailable"


def _updates_key(resume_id: str) -> str:
    return f"collab:{resume_id}:updates"


def _doc_key(resume_id: str) -> str:
    return f"collab:{resume_id}:doc"


def _seq_key(resume_id: str) -> str:
    return f"collab:{resume_id}:seq"


def _lock_key(resume_id: str) -> str:
    return f"collab:{resume_id}:compact-lock"


# Appends one update.  Returns {status, seq, tail_count, tail_bytes}:
#   status  1 = stored, 0 = tail entry cap reached, -1 = room byte budget hit.
# The byte budget counts the base64 tail entries plus the current snapshot, so
# Redis memory is bounded even while compaction is failing or contended.
_APPEND_UPDATE_LUA = """
local updates = KEYS[1]
local meta = KEYS[2]
local seq_key = KEYS[3]
local encoded = ARGV[1]
local max_room_bytes = tonumber(ARGV[2])
local max_entries = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])

local seq = redis.call('INCR', seq_key)
local entry = tostring(seq) .. ':' .. encoded

local log_bytes = redis.call('HGET', meta, 'log_bytes')
if not log_bytes then
  local existing = redis.call('LRANGE', updates, 0, -1)
  local total = 0
  for i = 1, #existing do
    total = total + string.len(existing[i])
  end
  log_bytes = total
  redis.call('HSET', meta, 'log_bytes', total)
end
log_bytes = tonumber(log_bytes)
local snapshot_bytes = tonumber(redis.call('HGET', meta, 'snapshot_bytes') or '0')
local count = redis.call('LLEN', updates)

if count >= max_entries then
  return {0, seq, count, log_bytes}
end
if snapshot_bytes + log_bytes + string.len(entry) > max_room_bytes then
  return {-1, seq, count, log_bytes}
end

redis.call('RPUSH', updates, entry)
redis.call('HINCRBY', meta, 'log_bytes', string.len(entry))
redis.call('EXPIRE', updates, ttl)
redis.call('EXPIRE', meta, ttl)
redis.call('EXPIRE', seq_key, ttl)
return {1, seq, count + 1, log_bytes + string.len(entry)}
"""


# Atomically reads the current snapshot and the bounded tail.  This is the
# read side of the append/compact invariant described above.
_READ_ROOM_STATE_LUA = """
local snapshot = redis.call('HGET', KEYS[2], 'snapshot') or ''
local seq = redis.call('HGET', KEYS[2], 'snapshot_seq') or '0'
local entries = redis.call('LRANGE', KEYS[1], 0, tonumber(ARGV[1]) - 1)
return {snapshot, seq, entries}
"""


# Installs a newer snapshot and drops exactly the tail entries it supersedes.
# Older snapshot writers are ignored (a concurrent compactor may already have
# advanced further), but their trim is still safe because entry sequence
# numbers are monotonic and the trim only removes the consumed prefix.
_COMPACT_ROOM_LUA = """
if redis.call('GET', KEYS[3]) ~= ARGV[1] then
  return {0, 0, -1}
end

local snapshot = ARGV[2]
local target_seq = tonumber(ARGV[3])
local ttl = tonumber(ARGV[4])
local current_seq = tonumber(redis.call('HGET', KEYS[2], 'snapshot_seq') or '0')
local wrote = 0
if target_seq >= current_seq then
  redis.call('HSET', KEYS[2], 'snapshot', snapshot,
             'snapshot_seq', target_seq,
             'snapshot_bytes', string.len(snapshot))
  wrote = 1
end

local entries = redis.call('LRANGE', KEYS[1], 0, -1)
local drop = 0
for i = 1, #entries do
  local entry = entries[i]
  local sep = string.find(entry, ':', 1, true)
  local seq = 0
  if sep then
    seq = tonumber(string.sub(entry, 1, sep - 1)) or 0
  end
  if seq <= target_seq then
    drop = drop + 1
  else
    break
  end
end

local removed_bytes = 0
for i = 1, drop do
  removed_bytes = removed_bytes + string.len(entries[i])
end
if drop > 0 then
  redis.call('LTRIM', KEYS[1], drop, -1)
end
local log_bytes = tonumber(redis.call('HGET', KEYS[2], 'log_bytes') or '0') - removed_bytes
if log_bytes < 0 then
  log_bytes = 0
end
redis.call('HSET', KEYS[2], 'log_bytes', log_bytes)
redis.call('EXPIRE', KEYS[1], ttl)
redis.call('EXPIRE', KEYS[2], ttl)
redis.call('EXPIRE', KEYS[4], ttl)
return {wrote, drop, log_bytes}
"""


_RELEASE_LOCK_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _split_update_entry(entry: Any) -> Optional[Tuple[int, str]]:
    """Split ``"<seq>:<base64>"``; unversioned legacy entries get seq 0."""
    if isinstance(entry, bytes):
        entry = entry.decode("ascii", errors="ignore")
    if not isinstance(entry, str) or not entry:
        return None
    seq_text, sep, encoded = entry.partition(":")
    if sep and seq_text.isdigit() and encoded:
        return int(seq_text), encoded
    return 0, entry


def _decode_snapshot(value: Any) -> Optional[bytes]:
    if isinstance(value, bytes):
        value = value.decode("ascii", errors="ignore")
    if not isinstance(value, str) or not value:
        return None
    return base64.b64decode(value, validate=True)


def _decode_stored_updates(
    entries: Iterable[Any],
    *,
    strict: bool = False,
) -> List[Tuple[int, bytes]]:
    """Decode stored tail entries, skipping corrupt rows unless *strict*."""
    decoded: List[Tuple[int, bytes]] = []
    for entry in entries:
        split = _split_update_entry(entry)
        if split is None:
            if strict:
                raise ValueError("malformed collaboration update entry")
            continue
        seq, encoded = split
        try:
            update = base64.b64decode(encoded, validate=True)
        except Exception:
            if strict:
                raise ValueError("invalid base64 collaboration update") from None
            continue
        if update:
            decoded.append((seq, update))
    return decoded


async def _read_room_state(
    redis: Any,
    resume_id: str,
) -> Tuple[Optional[bytes], int, List[Any]]:
    """Read the snapshot and the bounded tail in one atomic Redis operation."""
    raw = await redis.eval(
        _READ_ROOM_STATE_LUA,
        2,
        _updates_key(resume_id),
        _doc_key(resume_id),
        COLLAB_MAX_UPDATE_LOG_ENTRIES,
    )
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise ValueError("unexpected collaboration room state")
    snapshot_raw, snapshot_seq, raw_entries = raw
    if not isinstance(raw_entries, (list, tuple)):
        raise ValueError("unexpected collaboration update list")
    return _decode_snapshot(snapshot_raw), _as_int(snapshot_seq), list(raw_entries)


def _merge_room_updates(snapshot: Optional[bytes], updates: List[bytes]) -> bytes:
    """Merge every stored update into one Yjs update.

    ``merge_updates`` is deliberately used instead of applying the tail to a
    Y.Doc: two concurrent appends can land in Redis in an order where a
    dependent struct precedes the struct it references.  A Y.Doc holds such
    structs as pending and ``encodeStateAsUpdate`` omits them, so a snapshot
    taken mid-flight could silently lose them.  The raw merge keeps every
    struct (Yjs resolves dependencies when a client applies the update) and is
    idempotent, which is what the append-only log compaction requires.
    """
    parts = ([snapshot] if snapshot else []) + updates
    if not parts:
        return _EMPTY_YJS_UPDATE
    if len(parts) == 1:
        return parts[0]
    return yjs_merge_updates(*parts)


def _build_replay_update(
    snapshot: Optional[bytes],
    updates: List[bytes],
    state_vector: bytes,
) -> bytes:
    """Return only the operations *state_vector* has not seen yet."""
    full = _merge_room_updates(snapshot, updates)
    if not state_vector:
        return full
    return yjs_get_update(full, state_vector)


async def _persist_update(resume_id: str, update_bytes: bytes) -> CollabPersistResult:
    """Append *update_bytes* to the bounded tail and compact when needed."""
    try:
        redis = await get_redis_client()
        encoded = base64.b64encode(update_bytes).decode("ascii")
        raw = await redis.eval(
            _APPEND_UPDATE_LUA,
            3,
            _updates_key(resume_id),
            _doc_key(resume_id),
            _seq_key(resume_id),
            encoded,
            COLLAB_MAX_ROOM_BYTES,
            COLLAB_MAX_UPDATE_LOG_ENTRIES,
            _COLLAB_TTL,
        )
        if not isinstance(raw, (list, tuple)) or len(raw) != 4:
            raise ValueError("unexpected collaboration append result")
        status = _as_int(raw[0], -1)
        tail_count = _as_int(raw[2], 0)
        tail_bytes = _as_int(raw[3], 0)
    except Exception as exc:
        logger.warning(
            "Collab: Redis write failed for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )
        return CollabPersistResult.UNAVAILABLE

    if status == -1:
        logger.warning(
            "Collab: room %s reached the document size limit",
            sanitize_for_log(resume_id[:8]),
        )
        return CollabPersistResult.ROOM_FULL

    if status == 0:
        # The tail hit its hard cap without a successful compaction.  Try once
        # in-band; if the lease is held elsewhere the caller gets a refusal
        # instead of silently losing the oldest operations.
        await _compact_room(resume_id)
        try:
            redis = await get_redis_client()
            raw = await redis.eval(
                _APPEND_UPDATE_LUA,
                3,
                _updates_key(resume_id),
                _doc_key(resume_id),
                _seq_key(resume_id),
                encoded,
                COLLAB_MAX_ROOM_BYTES,
                COLLAB_MAX_UPDATE_LOG_ENTRIES,
                _COLLAB_TTL,
            )
            status = _as_int(raw[0], -1) if isinstance(raw, (list, tuple)) else -1
            tail_count = _as_int(raw[2], 0) if isinstance(raw, (list, tuple)) else 0
            tail_bytes = _as_int(raw[3], 0) if isinstance(raw, (list, tuple)) else 0
        except Exception as exc:
            logger.warning(
                "Collab: Redis write retry failed for %s",
                sanitize_for_log(resume_id[:8]),
                extra={"error_type": type(exc).__name__},
            )
            return CollabPersistResult.UNAVAILABLE
        if status != 1:
            return CollabPersistResult.ROOM_FULL

    if status != 1:
        return CollabPersistResult.UNAVAILABLE

    if (
        tail_count >= COLLAB_COMPACT_LOG_ENTRIES
        or tail_bytes >= COLLAB_COMPACT_LOG_BYTES
    ):
        await _compact_room(resume_id)
    return CollabPersistResult.STORED


async def _compact_room(resume_id: str) -> bool:
    """Merge the tail into the room snapshot and trim the consumed entries."""
    try:
        redis = await get_redis_client()
    except Exception as exc:
        logger.warning(
            "Collab: compaction unavailable for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )
        return False

    token = uuid.uuid4().hex
    lock_key = _lock_key(resume_id)
    try:
        acquired = await redis.set(
            lock_key,
            token,
            nx=True,
            px=_COLLAB_COMPACT_LOCK_MS,
        )
    except Exception as exc:
        logger.warning(
            "Collab: compaction lock failed for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )
        return False
    if not acquired:
        return False

    try:
        snapshot, snapshot_seq, raw_entries = await _read_room_state(redis, resume_id)
        if not raw_entries:
            return True
        entries = _decode_stored_updates(raw_entries, strict=True)
        if not entries:
            return True
        updates = [update for _, update in entries]
        target_seq = max([snapshot_seq] + [seq for seq, _ in entries])
        merged = await asyncio.to_thread(_merge_room_updates, snapshot, updates)
        merged_b64 = base64.b64encode(merged).decode("ascii")
        if len(merged_b64) > COLLAB_MAX_ROOM_BYTES:
            logger.warning(
                "Collab: room %s exceeds the snapshot budget (%d encoded bytes); "
                "refusing to compact",
                sanitize_for_log(resume_id[:8]),
                len(merged_b64),
            )
            return False
        await redis.eval(
            _COMPACT_ROOM_LUA,
            4,
            _updates_key(resume_id),
            _doc_key(resume_id),
            lock_key,
            _seq_key(resume_id),
            token,
            merged_b64,
            target_seq,
            _COLLAB_TTL,
        )
        return True
    except Exception as exc:
        logger.warning(
            "Collab: compaction failed for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )
        return False
    finally:
        try:
            await redis.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
        except Exception:
            pass


async def _send_catchup(
    resume_id: str,
    client_id: str,
    room: CollabRoom,
    state_vector: bytes = b"",
) -> None:
    """Answer SYNC_STEP1 with the updates missing from *state_vector*.

    The snapshot plus bounded tail reconstructs the full document; a client
    that already applied part of it receives only the delta.  If a corrupt
    stored update prevents a single merged replay, fall back to the previous
    snapshot-then-tail delivery so healthy operations still arrive.
    """
    snapshot: Optional[bytes] = None
    updates: List[bytes] = []
    try:
        redis = await get_redis_client()
        snapshot, _, raw_entries = await _read_room_state(redis, resume_id)
        updates = [update for _, update in _decode_stored_updates(raw_entries)]
    except Exception as exc:
        logger.warning(
            "Collab: Redis read failed for %s",
            sanitize_for_log(resume_id[:8]),
            extra={"error_type": type(exc).__name__},
        )

    frames: List[bytes] = []
    if snapshot or updates:
        try:
            diff = await asyncio.to_thread(
                _build_replay_update,
                snapshot,
                updates,
                state_vector,
            )
            frames.append(_build_sync_step2(diff or _EMPTY_YJS_UPDATE))
        except Exception as exc:
            logger.warning(
                "Collab: state-vector replay failed for %s; "
                "falling back to snapshot/tail replay",
                sanitize_for_log(resume_id[:8]),
                extra={"error_type": type(exc).__name__},
            )
            if snapshot:
                frames.append(_build_sync_step2(snapshot))
            frames.extend(_build_sync_step2(update) for update in updates)

    if not frames:
        # Empty document (or Redis unavailable) — send a no-op update so the
        # client completes its sync handshake.
        frames.append(_build_sync_step2(_EMPTY_YJS_UPDATE))

    for frame in frames:
        await room.send_to(client_id, frame)
