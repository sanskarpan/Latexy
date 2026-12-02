"""Regression tests for the collaboration chat rate limit and relay latency.

Issue #2314 (WSE-04/WSE-05): the old limiter charged a message when the serial
relay loop processed it, so a slow relay stretched a 21-frame burst past the
10 s window. Authorization was also re-run per recipient per frame, which made
chat send-to-peer latency ~0.8 s.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from app.main import app
from app.services import collab_manager as collab
from app.services.collab_manager import CollabAccess, CollabRoom, handle_collab_message


def _chat_frame(text: str) -> bytes:
    payload = json.dumps({"type": "chat", "text": text}, separators=(",", ":")).encode()
    return collab._encode_varuint(collab.MSG_CHAT) + collab._encode_varbuffer(payload)


def _permission_payload(frame: bytes) -> dict:
    _, pos = collab._decode_varuint(frame, 0)
    payload, end = collab._decode_varbuffer(frame, pos)
    assert end == len(frame)
    return json.loads(payload)


def _percentile(samples: list[float], percentile: float) -> float:
    ordered = sorted(samples)
    index = max(0, min(len(ordered) - 1, int(round(percentile / 100 * len(ordered))) - 1))
    return ordered[index]


# ── Redis token bucket ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_redis_token_bucket_lua_denies_the_twenty_first_burst_frame() -> None:
    """Run the production Lua bucket against Redis with refill disabled.

    Production refills at the configured window rate; a deterministic burst
    test pins refill to zero so a loaded CI machine cannot turn a fast burst
    into a legitimate trickle. Sharing and the 20-frame capacity are what the
    route relies on.
    """
    from app.core.redis import get_redis_client

    redis = await get_redis_client()
    key = f"latexy:test:collab-chat-bucket:{uuid.uuid4()}"
    try:
        results = [
            int(
                await redis.eval(
                    collab._CHAT_RATE_LUA,
                    1,
                    key,
                    collab._CHAT_MESSAGES_PER_WINDOW,
                    0,
                    collab._CHAT_RATE_KEY_TTL_SECONDS,
                )
            )
            for _ in range(collab._CHAT_MESSAGES_PER_WINDOW + 1)
        ]
    finally:
        await redis.delete(key)

    assert results == [1] * collab._CHAT_MESSAGES_PER_WINDOW + [0]


# ── Bounded ingress queue ────────────────────────────────────────────────────


def test_ingress_queue_is_bounded_by_frames_and_bytes() -> None:
    from app.api.ws_routes import CollabFrameIngress

    by_frames = CollabFrameIngress(max_frames=2, max_bytes=1024)
    assert by_frames.try_put(b"a") is True
    assert by_frames.try_put(b"b") is True
    assert by_frames.try_put(b"c") is False
    assert by_frames.pending_frames == 2

    by_bytes = CollabFrameIngress(max_frames=10, max_bytes=5)
    assert by_bytes.try_put(b"abc") is True
    assert by_bytes.try_put(b"def") is False
    assert by_bytes.pending_bytes == 3

    by_frames.close()
    assert by_frames.try_put(b"late") is False


@pytest.mark.asyncio
async def test_burst_denial_does_not_wait_for_a_slow_relay() -> None:
    """21 frames are admitted/denied at ingress while the worker is still busy.

    This reproduces WSE-04 deterministically without spending 17 s: the fake
    bucket counts arrivals on a controlled clock, while the consumer sleeps.
    """
    from app.api.ws_routes import CollabFrameIngress

    clock = [1000.0]
    bucket = {"tokens": float(collab._CHAT_MESSAGES_PER_WINDOW), "updated": clock[0]}

    def chat_allowed() -> bool:
        elapsed = clock[0] - bucket["updated"]
        bucket["tokens"] = min(
            float(collab._CHAT_MESSAGES_PER_WINDOW),
            bucket["tokens"] + elapsed * collab._CHAT_TOKEN_REFILL_PER_SECOND,
        )
        bucket["updated"] = clock[0]
        if bucket["tokens"] < 1:
            return False
        bucket["tokens"] -= 1
        return True

    ingress = CollabFrameIngress()
    processed: list[bytes] = []
    denials = 0

    async def slow_consumer() -> None:
        while (item := await ingress.get()) is not None:
            processed.append(item[0])
            await asyncio.sleep(0.01)

    consumer = asyncio.create_task(slow_consumer())
    try:
        for _ in range(collab._CHAT_MESSAGES_PER_WINDOW + 1):
            # Arrivals are instantaneous; relay work is 10 ms per accepted
            # frame, i.e. ~0.21 s for the burst.
            if not chat_allowed():
                denials += 1
                continue
            assert ingress.try_put(_chat_frame("burst"), chat_rate_checked=True) is True
        # Denial is decided before any relay completes.
        assert denials == 1
        assert ingress.pending_frames == collab._CHAT_MESSAGES_PER_WINDOW
        ingress.close()
        await asyncio.wait_for(consumer, timeout=3)
    finally:
        ingress.close()
        if not consumer.done():
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer

    assert len(processed) == collab._CHAT_MESSAGES_PER_WINDOW


# ── Route-level burst ───────────────────────────────────────────────────────


class _FakeChatBucket:
    """Arrival-time token bucket with no refill during the test window."""

    def __init__(self) -> None:
        self.tokens = float(collab._CHAT_MESSAGES_PER_WINDOW)
        self.denials = 0

    async def __call__(self, _resume_id: str, _client_id: str, _user_id: str) -> bool:
        if self.tokens < 1:
            self.denials += 1
            return False
        self.tokens -= 1
        return True


@pytest.mark.asyncio
async def test_websocket_burst_gets_rate_limited_while_relay_is_slow() -> None:
    """Drive the real receive loop with a slow handler and a 21-frame burst."""
    from app.api import ws_routes

    user_id = str(uuid.uuid4())
    resume_id = str(uuid.uuid4())

    resume = MagicMock(user_id=user_id)
    resume_result = MagicMock()
    resume_result.scalar_one_or_none.return_value = resume
    name_result = MagicMock()
    name_result.scalar_one_or_none.return_value = "Alice"
    route_db = AsyncMock()
    route_db.execute = AsyncMock(side_effect=[resume_result, name_result])

    @asynccontextmanager
    async def route_session():
        yield route_db

    bucket = _FakeChatBucket()

    async def slow_handler(*_args, **_kwargs) -> None:
        await asyncio.sleep(0.1)

    with (
        patch("app.api.ws_routes._consume_ws_ticket", AsyncMock(return_value=user_id)),
        patch(
            "app.api.ws_routes.entitlement_service.users_have_feature",
            AsyncMock(return_value=True),
        ),
        patch.object(collab, "_subscribe", new_callable=AsyncMock, return_value=None),
        patch.object(collab, "_publish", new_callable=AsyncMock),
        patch.object(ws_routes.collab_service, "_chat_user_rate_allowed", new=bucket),
        patch.object(ws_routes, "handle_collab_message", new=slow_handler),
        patch("app.database.connection.get_async_db_session", route_session),
    ):
        client = TestClient(app, base_url="http://localhost")
        try:
            with client.websocket_connect(f"/ws/collab/{resume_id}?ticket=one") as socket:
                started = time.perf_counter()
                for _ in range(collab._CHAT_MESSAGES_PER_WINDOW + 1):
                    socket.send_bytes(_chat_frame("burst"))
                notice = socket.receive_bytes()
                denial_latency = time.perf_counter() - started
        finally:
            client.close()

    assert _permission_payload(notice)["code"] == "chat_rate_limited"
    assert bucket.denials == 1
    # Relaying 20 accepted frames at 100 ms each takes >=2 s; the denial must
    # not wait behind that queue, otherwise the old serialized defect is back.
    assert denial_latency < 1.5


# ── Cache and latency ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_access_decision_is_cached_per_socket_and_expires(monkeypatch) -> None:
    clock = [500.0]
    monkeypatch.setattr(collab.time, "monotonic", lambda: clock[0])
    room = CollabRoom("resume-cache")
    socket = AsyncMock()
    check = AsyncMock(return_value=CollabAccess.ALLOWED)
    await room.add("client", socket, {"user_id": "user"}, access_check=check)

    assert await room.has_access("client", max_age=10.0) is True
    assert await room.has_access("client", max_age=10.0) is True
    assert check.await_count == 1

    # Live Yjs checks are never served from the chat cache.
    assert await room.has_access("client") is True
    assert check.await_count == 2

    # Expiry forces a fresh decision.
    clock[0] += 11.0
    assert await room.has_access("client", max_age=10.0) is True
    assert check.await_count == 3

    # A membership change drops the cached decision immediately.
    await room.invalidate_access("client")
    assert await room.has_access("client", max_age=10.0) is True
    assert check.await_count == 4


@pytest.mark.asyncio
async def test_slow_chat_acl_check_does_not_evict_an_admitted_peer() -> None:
    """A relay timeout may skip a frame, but must not remove a live peer."""
    room = CollabRoom("resume-slow-chat-acl")
    socket = AsyncMock()
    calls = {"count": 0}

    async def check() -> CollabAccess:
        calls["count"] += 1
        if calls["count"] == 1:
            await asyncio.sleep(0.2)
        return CollabAccess.ALLOWED

    await room.add("peer", socket, {"user_id": "user-b"}, access_check=check)
    await room.broadcast(_chat_frame("first"), exclude="sender", timeout=0.01)
    assert room.size == 1
    assert socket.send_bytes.await_count == 0

    await room.broadcast(_chat_frame("second"), exclude="sender", timeout=1.0)
    assert room.size == 1
    assert socket.send_bytes.await_count == 1


@pytest.mark.asyncio
async def test_admission_can_prime_the_chat_access_cache() -> None:
    room = CollabRoom("resume-prime-chat-acl")
    socket = AsyncMock()
    check = AsyncMock(return_value=CollabAccess.ALLOWED)
    await room.add("peer", socket, {"user_id": "user-b"}, access_check=check)

    await room.prime_access("peer")
    assert await room.has_access("peer", max_age=10.0) is True
    assert check.await_count == 0

    await room.invalidate_access("peer")
    assert await room.has_access("peer", max_age=10.0) is True
    assert check.await_count == 1


@pytest.mark.asyncio
async def test_two_user_chat_send_to_peer_p95_is_under_200ms() -> None:
    """Forty frames pay one authorization check per socket, not one per frame."""
    room = CollabRoom("resume-latency")

    async def slow_allow() -> CollabAccess:
        await asyncio.sleep(0.05)
        return CollabAccess.ALLOWED

    sender_check = AsyncMock(side_effect=slow_allow)
    peer_check = AsyncMock(side_effect=slow_allow)
    sender_socket = AsyncMock()
    peer_socket = AsyncMock()
    await room.add("sender", sender_socket, {"user_id": "user-a"}, access_check=sender_check)
    await room.add("peer", peer_socket, {"user_id": "user-b"}, access_check=peer_check)

    latencies: list[float] = []
    with (
        patch.object(collab, "_chat_user_rate_allowed", new=AsyncMock(return_value=True)),
        patch.object(collab, "_publish", new_callable=AsyncMock),
    ):
        for index in range(40):
            started = time.perf_counter()
            await handle_collab_message(
                "resume-latency",
                "sender",
                _chat_frame(f"message-{index}"),
                room,
                chat_user_id="user-a",
                chat_rate_checked=True,
                chat_access_cache_ttl=collab._COLLAB_ACCESS_CACHE_TTL_SECONDS,
            )
            latencies.append(time.perf_counter() - started)

    assert peer_socket.send_bytes.await_count == 40
    assert sender_check.await_count == 1
    assert peer_check.await_count == 1
    assert _percentile(latencies, 95) < 0.2


@pytest.mark.asyncio
async def test_100_frame_two_client_burst_stays_within_limits() -> None:
    """Each client gets its own 20-frame allowance; the peer sees only those."""
    from app.api.ws_routes import CollabFrameIngress

    room = CollabRoom("resume-burst")
    socket_a = AsyncMock()
    socket_b = AsyncMock()
    await room.add("client-a", socket_a, {"user_id": "user-a"})
    await room.add("client-b", socket_b, {"user_id": "user-b"})

    tokens = {"user-a": 20, "user-b": 20}
    denials = {"user-a": 0, "user-b": 0}
    accepted = {"user-a": 0, "user-b": 0}
    ingresses = {
        "user-a": CollabFrameIngress(max_frames=128, max_bytes=1024 * 1024),
        "user-b": CollabFrameIngress(max_frames=128, max_bytes=1024 * 1024),
    }

    with patch.object(collab, "_publish", new_callable=AsyncMock):
        # Both sockets enqueue their 50-frame halves before the relay drains.
        for user_id in ("user-a", "user-b"):
            for _ in range(50):
                if tokens[user_id] < 1:
                    denials[user_id] += 1
                    continue
                tokens[user_id] -= 1
                accepted[user_id] += 1
                assert ingresses[user_id].try_put(
                    _chat_frame(f"{user_id}-burst"), chat_rate_checked=True
                )

        for user_id, client_id in (("user-a", "client-a"), ("user-b", "client-b")):
            ingress = ingresses[user_id]
            for _ in range(accepted[user_id]):
                item = await ingress.get()
                assert item is not None
                await handle_collab_message(
                    "resume-burst",
                    client_id,
                    item[0],
                    room,
                    chat_user_id=user_id,
                    chat_rate_checked=item[1],
                    chat_access_cache_ttl=collab._COLLAB_ACCESS_CACHE_TTL_SECONDS,
                )
            assert ingress.pending_frames == 0
            ingress.close()

    assert accepted == {"user-a": 20, "user-b": 20}
    assert denials == {"user-a": 30, "user-b": 30}
    assert socket_a.send_bytes.await_count == 20  # messages sent by user-b
    assert socket_b.send_bytes.await_count == 20  # messages sent by user-a
    assert room.size == 2
