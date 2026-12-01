"""
WebSocket endpoint protocol tests.

Uses Starlette's synchronous TestClient (websocket_connect support).
event_bus and Redis are mocked so no running Redis is required for
the protocol tests; the auth/Redis integration is covered by test_auth.py
and test_jobs.py which use the async ASGI transport.
"""

import asyncio
import json
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from app.api.ws_routes import (
    WebSocketTicketRequest,
    _consume_ws_ticket,
    _job_ws_access_ok,
    _stop_background_task,
    _ws_ticket_key,
    create_websocket_ticket,
)
from app.main import app


@pytest.mark.asyncio
async def test_background_task_stop_awaits_finally_cleanup() -> None:
    cleanup_complete = asyncio.Event()

    async def _background() -> None:
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.sleep(0)
            cleanup_complete.set()

    task = asyncio.create_task(_background())
    await asyncio.sleep(0)
    await _stop_background_task(task, "test task")

    assert task.done()
    assert cleanup_complete.is_set()

# ---------------------------------------------------------------------------
# Shared mock: patch event_bus and redis for all WebSocket tests
# ---------------------------------------------------------------------------

def _make_mock_redis() -> MagicMock:
    r = MagicMock()
    r.get = AsyncMock(return_value=json.dumps({"user_id": None}))
    r.setex = AsyncMock(return_value=True)
    r.publish = AsyncMock(return_value=1)
    return r


@pytest.fixture(scope="class")
def ws_client():
    """
    Sync TestClient with event_bus and Redis mocked.

    We patch at the ws_routes module level so the WebSocket handler sees
    the mocks regardless of what the rest of the app has initialised.
    """
    mock_redis = _make_mock_redis()
    with (
        patch("app.api.ws_routes.event_bus") as mock_bus,
        patch("app.api.ws_routes.get_redis_client", new_callable=AsyncMock, return_value=mock_redis),
        # Cancellation's durable DB arbiter is covered by the job-cancellation
        # integration tests. Protocol tests only verify that a cancel message
        # does not tear down the socket, so keep the worker-side helper mocked
        # and avoid opening a process-global asyncpg pool on TestClient's
        # disposable portal loop.
        patch(
            "app.api.ws_routes._request_cancellation",
            new=AsyncMock(return_value=None),
        ),
    ):
        async def _subscribe(job_id, websocket, last_event_id=None, on_subscribed=None):
            # Mirror the real bus contract: the ack callback runs before replay.
            if on_subscribed is not None:
                await on_subscribed()
            return 0

        mock_bus.subscribe = AsyncMock(side_effect=_subscribe)
        mock_bus.disconnect = AsyncMock()
        mock_bus.disconnect_all = AsyncMock()

        # TestClient without context-manager avoids running the full lifespan
        # (which would reinitialise globals in a background thread loop).
        client = TestClient(app, base_url="http://localhost", raise_server_exceptions=True)
        try:
            yield client
        finally:
            client.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestWebSocketProtocol:
    """WebSocket message protocol — no actual Redis / event delivery needed."""

    def test_connect_and_ping(self, ws_client: TestClient):
        """Server responds to ping with pong + server_time."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "ping"})
            msg = ws.receive_json()

        assert msg["type"] == "pong"
        assert "server_time" in msg
        assert isinstance(msg["server_time"], float)

    def test_subscribe_returns_subscribed(self, ws_client: TestClient):
        """Subscribe to a job_id returns subscribed confirmation."""
        job_id = str(uuid.uuid4())
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "subscribe", "job_id": job_id})
            msg = ws.receive_json()

        assert msg["type"] == "subscribed"
        assert msg["job_id"] == job_id
        assert "replayed_count" in msg
        assert isinstance(msg["replayed_count"], int)

    def test_subscribe_missing_job_id_returns_error(self, ws_client: TestClient):
        """subscribe without job_id returns error code invalid_request."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "subscribe"})
            msg = ws.receive_json()

        assert msg["type"] == "error"
        assert msg["code"] == "invalid_request"
        assert "job_id" in msg["message"].lower()

    def test_unknown_message_type_returns_error(self, ws_client: TestClient):
        """Unrecognised message type returns error code unknown_message_type."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "totally_unknown"})
            msg = ws.receive_json()

        assert msg["type"] == "error"
        assert msg["code"] == "unknown_message_type"

    def test_cancel_missing_job_id_returns_error(self, ws_client: TestClient):
        """cancel without job_id returns error code invalid_request."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "cancel"})
            msg = ws.receive_json()

        assert msg["type"] == "error"
        assert msg["code"] == "invalid_request"

    def test_cancel_with_job_id_succeeds(self, ws_client: TestClient):
        """cancel with a valid job_id sets the Redis flag; ping still works after."""
        job_id = str(uuid.uuid4())
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "cancel", "job_id": job_id})
            # cancel has no response, ping to verify connection is still alive
            ws.send_json({"type": "ping"})
            msg = ws.receive_json()

        assert msg["type"] == "pong"

    def test_repeat_cancel_returns_existing_terminal_state_ack(self, ws_client: TestClient):
        """A repeat cancel acks the current state instead of appending an event."""
        from app.api import ws_routes
        from app.services.job_cancellation import JobCancellation

        job_id = str(uuid.uuid4())
        result = JobCancellation(
            accepted=False,
            state="cancelled",
            message="Job already cancelled",
        )
        with patch.object(
            ws_routes,
            "_request_cancellation",
            AsyncMock(return_value=result),
        ):
            with ws_client.websocket_connect("/ws/jobs") as ws:
                ws.send_json({"type": "cancel", "job_id": job_id})
                msg = ws.receive_json()

        assert msg["type"] == "cancelled"
        assert msg["job_id"] == job_id
        assert msg["state"] == "cancelled"
        assert msg["message"] == "Job already cancelled"

    def test_unsubscribe_then_ping(self, ws_client: TestClient):
        """Unsubscribe from a job; connection remains open for further messages."""
        job_id = str(uuid.uuid4())
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "subscribe", "job_id": job_id})
            ws.receive_json()  # subscribed ack

            ws.send_json({"type": "unsubscribe", "job_id": job_id})
            # unsubscribe has no response; verify connection still alive
            ws.send_json({"type": "ping"})
            msg = ws.receive_json()

        assert msg["type"] == "pong"

    def test_multiple_subscriptions(self, ws_client: TestClient):
        """A single connection can subscribe to multiple job_ids."""
        job_ids = [str(uuid.uuid4()) for _ in range(3)]
        with ws_client.websocket_connect("/ws/jobs") as ws:
            for jid in job_ids:
                ws.send_json({"type": "subscribe", "job_id": jid})
                msg = ws.receive_json()
                assert msg["type"] == "subscribed"
                assert msg["job_id"] == jid

    def test_ping_pong_multiple_times(self, ws_client: TestClient):
        """Multiple sequential ping/pong within a single connection."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            for _ in range(3):
                ws.send_json({"type": "ping"})
                msg = ws.receive_json()
                assert msg["type"] == "pong"

    def test_subscribe_with_last_event_id(self, ws_client: TestClient):
        """subscribe with last_event_id triggers replay (replayed_count >= 0)."""
        job_id = str(uuid.uuid4())
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({
                "type": "subscribe",
                "job_id": job_id,
                "last_event_id": "0-0",
            })
            msg = ws.receive_json()

        assert msg["type"] == "subscribed"
        assert msg["job_id"] == job_id
        assert msg["replayed_count"] >= 0

    def test_ack_is_sent_before_replayed_events(self, ws_client: TestClient):
        """The subscribed ack is the first frame, followed by replayed history."""
        from app.api import ws_routes

        job_id = str(uuid.uuid4())

        class _OrderedBus:
            async def subscribe(self, job_id, websocket, last_event_id=None, on_subscribed=None):
                if on_subscribed is not None:
                    await on_subscribed()
                await websocket.send_json({
                    "type": "event",
                    "event": {"type": "job.queued", "job_id": job_id},
                    "stream_id": "1-0",
                })
                await websocket.send_json({
                    "type": "event",
                    "event": {"type": "job.completed", "job_id": job_id},
                    "stream_id": "2-0",
                })
                return 2

            async def disconnect(self, job_id, websocket):
                return None

            async def disconnect_all(self, websocket):
                return None

        with patch.object(ws_routes, "event_bus", _OrderedBus()):
            with ws_client.websocket_connect("/ws/jobs") as ws:
                ws.send_json({
                    "type": "subscribe",
                    "job_id": job_id,
                    "last_event_id": "0-0",
                })
                first = ws.receive_json()
                second = ws.receive_json()

        assert first["type"] == "subscribed"
        assert second["type"] == "event"
        assert second["event"]["type"] == "job.queued"

    def test_garbage_last_event_id_returns_typed_error(self, ws_client: TestClient):
        """A malformed cursor is rejected explicitly, not silently replayed as zero."""
        from app.api import ws_routes
        from app.core.event_bus import InvalidReplayCursor

        job_id = str(uuid.uuid4())

        async def _reject(*args, **kwargs):
            raise InvalidReplayCursor(
                "last_event_id must be a Redis Stream ID or an event UUID"
            )

        with patch.object(ws_routes.event_bus, "subscribe", side_effect=_reject):
            with ws_client.websocket_connect("/ws/jobs") as ws:
                ws.send_json({
                    "type": "subscribe",
                    "job_id": job_id,
                    "last_event_id": "not-a-cursor",
                })
                msg = ws.receive_json()

        assert msg["type"] == "error"
        assert msg["code"] == "invalid_last_event_id"
        assert msg["job_id"] == job_id

    def test_missing_type_field_returns_error(self, ws_client: TestClient):
        """Message without 'type' field should return unknown_message_type error."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"job_id": "some-id"})
            msg = ws.receive_json()

        assert msg["type"] == "error"
        assert msg["code"] == "unknown_message_type"

    def test_subscribe_with_extra_fields_succeeds(self, ws_client: TestClient):
        """Extra fields in a subscribe message are silently ignored."""
        job_id = str(uuid.uuid4())
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({
                "type": "subscribe",
                "job_id": job_id,
                "unknown_field": "ignored_value",
            })
            msg = ws.receive_json()

        assert msg["type"] == "subscribed"
        assert msg["job_id"] == job_id

    def test_ping_with_extra_fields_still_responds_pong(self, ws_client: TestClient):
        """Extra fields on a ping are ignored; pong is still returned."""
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "ping", "client_time": 1234567890.0})
            msg = ws.receive_json()

        assert msg["type"] == "pong"
        assert "server_time" in msg

    def test_subscribe_then_cancel_then_ping(self, ws_client: TestClient):
        """Sequence: subscribe → cancel same job → ping; connection stays live."""
        job_id = str(uuid.uuid4())
        with ws_client.websocket_connect("/ws/jobs") as ws:
            ws.send_json({"type": "subscribe", "job_id": job_id})
            ws.receive_json()  # subscribed ack

            ws.send_json({"type": "cancel", "job_id": job_id})
            ws.send_json({"type": "ping"})
            msg = ws.receive_json()

        assert msg["type"] == "pong"


@pytest.mark.asyncio
class TestJobWebSocketAuthorization:
    """Job channels require readable, valid ownership metadata."""

    @pytest.mark.parametrize(
        ("raw_meta", "user_id", "expected"),
        [
            (json.dumps({"user_id": None}), None, True),
            (json.dumps({"user_id": "user-1"}), "user-1", True),
            (json.dumps({"user_id": "user-1"}), "user-2", False),
            (None, "user-1", False),
            ("not-json", "user-1", False),
        ],
    )
    async def test_access_requires_valid_metadata(
        self,
        raw_meta: str | None,
        user_id: str | None,
        expected: bool,
    ):
        redis = MagicMock()
        redis.get = AsyncMock(return_value=raw_meta)
        with patch(
            "app.api.ws_routes.get_redis_client",
            new_callable=AsyncMock,
            return_value=redis,
        ):
            assert await _job_ws_access_ok("job-1", user_id) is expected

    async def test_access_denied_when_redis_lookup_fails(self):
        with patch(
            "app.api.ws_routes.get_redis_client",
            new_callable=AsyncMock,
            side_effect=RuntimeError("redis unavailable"),
        ):
            assert await _job_ws_access_ok("job-1", "user-1") is False


class TestWebSocketTickets:
    """Reusable login sessions are exchanged for scoped, one-use WS tickets."""

    @pytest.mark.asyncio
    async def test_ticket_is_hashed_at_rest_and_scope_is_recorded(self):
        redis = MagicMock()
        redis.set = AsyncMock(return_value=True)
        with patch(
            "app.api.ws_routes.get_redis_client",
            new_callable=AsyncMock,
            return_value=redis,
        ):
            response = await create_websocket_ticket(
                WebSocketTicketRequest(purpose="collab", resume_id="resume-1"),
                user_id="user-1",
            )

        key, raw = redis.set.call_args.args[:2]
        kwargs = redis.set.call_args.kwargs
        assert response.ticket not in key
        assert key == _ws_ticket_key(response.ticket)
        assert kwargs == {"ex": response.expires_in, "nx": True}
        assert json.loads(raw) | {"expires_at": 0} == {
            "user_id": "user-1",
            "purpose": "collab",
            "resume_id": "resume-1",
            "expires_at": 0,
        }

    @pytest.mark.asyncio
    async def test_ticket_is_single_use_and_resume_bound(self):
        envelope = json.dumps({
            "user_id": "user-1",
            "purpose": "collab",
            "resume_id": "resume-1",
            "expires_at": time.time() + 30,
        })
        redis = MagicMock()
        redis.getdel = AsyncMock(side_effect=[envelope, None])
        websocket = MagicMock()
        websocket.query_params = {"ticket": "one-use"}
        with patch(
            "app.api.ws_routes.get_redis_client",
            new_callable=AsyncMock,
            return_value=redis,
        ):
            first = await _consume_ws_ticket(
                websocket,
                purpose="collab",
                resume_id="resume-1",
            )
            reused = await _consume_ws_ticket(
                websocket,
                purpose="collab",
                resume_id="resume-1",
            )

        assert first == "user-1"
        assert reused is None
        assert redis.getdel.await_count == 2

    @pytest.mark.asyncio
    async def test_wrong_purpose_or_resume_fails_closed(self):
        websocket = MagicMock()
        websocket.query_params = {"ticket": "scoped"}
        envelope = json.dumps({
            "user_id": "user-1",
            "purpose": "collab",
            "resume_id": "resume-1",
            "expires_at": time.time() + 30,
        })
        redis = MagicMock()
        redis.getdel = AsyncMock(side_effect=[envelope, envelope])
        with patch(
            "app.api.ws_routes.get_redis_client",
            new_callable=AsyncMock,
            return_value=redis,
        ):
            wrong_purpose = await _consume_ws_ticket(websocket, purpose="jobs")
            wrong_resume = await _consume_ws_ticket(
                websocket,
                purpose="collab",
                resume_id="resume-2",
            )

        assert wrong_purpose is None
        assert wrong_resume is None
