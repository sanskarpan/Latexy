"""Admin worker/container health: heartbeats, stale detection and privacy."""

from __future__ import annotations

import fnmatch
import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import admin_operations_service, worker_health_service

HEARTBEAT_PREFIX = worker_health_service.HEARTBEAT_KEY_PREFIX
EXPECTED_QUEUES = list(worker_health_service.EXPECTED_QUEUES)


class _FakeAsyncRedis:
    """In-memory Redis surface used by the heartbeat reader and health probe."""

    def __init__(self, values: dict[str, object] | None = None):
        self.values = dict(values or {})
        self.get_calls: list[str] = []
        self.mget_calls: list[list[str]] = []
        self.scan_calls: list[tuple[str, int]] = []

    async def ping(self) -> bool:
        return True

    async def get(self, key: str) -> object | None:
        self.get_calls.append(key)
        return self.values.get(key)

    async def mget(self, keys: list[str]) -> list[object | None]:
        batch = list(keys)
        self.mget_calls.append(batch)
        return [self.values.get(key) for key in batch]

    async def scan_iter(self, match: str = "*", count: int = 100):
        self.scan_calls.append((match, count))
        for key in list(self.values):
            if fnmatch.fnmatch(key, match):
                yield key


class _OutageRedis:
    def scan_iter(self, *args, **kwargs):
        raise RuntimeError("redis://latexy:super-secret@provider-host:6379/0")


async def _create_user(
    db: AsyncSession,
    *,
    role: str = "user",
) -> tuple[str, str]:
    user_id = str(uuid.uuid4())
    email = f"test_worker_health_{user_id.replace('-', '')}@example.com"
    await db.execute(
        text(
            "INSERT INTO users (id, email, name, role, email_verified, "
            "subscription_plan, subscription_status, trial_used) "
            "VALUES (:id, :email, :name, :role, true, 'free', 'active', false)"
        ),
        {
            "id": user_id,
            "email": email,
            "name": "Worker Health User",
            "role": role,
        },
    )
    await db.commit()
    return user_id, email


async def _session_headers(db: AsyncSession, user_id: str) -> dict[str, str]:
    token = f"worker_health_sess_{uuid.uuid4().hex}"
    await db.execute(
        text('INSERT INTO session (id, "userId", "expiresAt", token) VALUES (:id, :uid, :exp, :tok)'),
        {
            "id": str(uuid.uuid4()),
            "uid": user_id,
            "exp": datetime.now(timezone.utc) + timedelta(days=1),
            "tok": token,
        },
    )
    await db.commit()
    return {"Authorization": f"Bearer {token}"}


async def _headers(db: AsyncSession, role: str = "admin") -> dict[str, str]:
    user_id, _ = await _create_user(db, role=role)
    return await _session_headers(db, user_id)


@pytest.fixture(autouse=True)
def _clear_health_cache():
    admin_operations_service.reset_admin_operations_cache()
    yield
    admin_operations_service.reset_admin_operations_cache()


@pytest.fixture
def heartbeat_redis(monkeypatch: pytest.MonkeyPatch):
    """Replace the shared Redis client so the test cannot be flushed by peers."""
    from app.core import redis as redis_module

    client = _FakeAsyncRedis()
    monkeypatch.setattr(redis_module.redis_manager, "redis_client", client)
    return client


def _write_heartbeat(
    store: _FakeAsyncRedis,
    *,
    worker_id: str = "celery-test0001",
    kind: str = "celery",
    queues: list[str] | None = None,
    recorded_at: datetime | None = None,
    cpu_percent: float | None = 12.5,
    memory_percent: float | None = 30.0,
    memory_mb: float | None = 256.0,
    extra: dict | None = None,
) -> dict:
    payload = {
        "worker_id": worker_id,
        "kind": kind,
        "queues": EXPECTED_QUEUES if queues is None else queues,
        "recorded_at": (recorded_at or datetime.now(timezone.utc)).isoformat(),
    }
    if cpu_percent is not None:
        payload["cpu_percent"] = cpu_percent
    if memory_percent is not None:
        payload["memory_percent"] = memory_percent
    if memory_mb is not None:
        payload["memory_mb"] = memory_mb
    if extra:
        payload.update(extra)
    store.values[f"{HEARTBEAT_PREFIX}{worker_id}"] = json.dumps(payload)
    return payload


def _heartbeat_payload(
    *,
    recorded_at: datetime,
    queues: list[str] | None = None,
    cpu_percent: float | None = 12.5,
    memory_percent: float | None = 30.0,
) -> dict:
    payload = {
        "worker_id": "celery-classify",
        "kind": "celery",
        "queues": EXPECTED_QUEUES if queues is None else queues,
        "recorded_at": recorded_at.isoformat(),
    }
    if cpu_percent is not None:
        payload["cpu_percent"] = cpu_percent
    if memory_percent is not None:
        payload["memory_percent"] = memory_percent
    if cpu_percent is not None and memory_percent is not None:
        payload["memory_mb"] = 128.0
    return payload


def test_worker_queue_discovery_prefers_consumed_queues():
    sender = SimpleNamespace(
        task_consumer=SimpleNamespace(queues=[SimpleNamespace(name="latex"), SimpleNamespace(name="llm")]),
        app=None,
    )
    assert worker_health_service.queues_from_worker(sender) == ["latex", "llm"]


def test_worker_status_mapping_healthy_degraded_and_unhealthy():
    now = datetime.now(timezone.utc)

    healthy = worker_health_service.classify_worker(
        _heartbeat_payload(recorded_at=now - timedelta(seconds=10)), now=now
    )
    assert healthy is not None
    assert healthy["status"] == "healthy"
    assert healthy["age_seconds"] == 10

    degraded = worker_health_service.classify_worker(
        _heartbeat_payload(recorded_at=now - timedelta(seconds=90)), now=now
    )
    assert degraded is not None
    assert degraded["status"] == "degraded"

    missing_metrics = worker_health_service.classify_worker(
        _heartbeat_payload(
            recorded_at=now - timedelta(seconds=10),
            cpu_percent=None,
        ),
        now=now,
    )
    assert missing_metrics is not None
    assert missing_metrics["status"] == "degraded"
    assert missing_metrics["missing_metrics"] is True

    missing_ownership = worker_health_service.classify_worker(
        _heartbeat_payload(recorded_at=now - timedelta(seconds=10), queues=[]),
        now=now,
    )
    assert missing_ownership is not None
    assert missing_ownership["status"] == "degraded"
    assert missing_ownership["missing_queue_ownership"] is True

    stale = worker_health_service.classify_worker(_heartbeat_payload(recorded_at=now - timedelta(seconds=300)), now=now)
    assert stale is not None
    assert stale["status"] == "unhealthy"
    assert stale["age_seconds"] == 300


def test_heartbeat_writer_sanitizes_identity_queues_and_metrics(monkeypatch):
    class _FakeWriter:
        def __init__(self):
            self.calls = []

        def set(self, key, value, ex=None):
            self.calls.append((key, value, ex))

    monkeypatch.setattr(
        worker_health_service,
        "_resource_snapshot",
        lambda: {"cpu_percent": 22.2, "memory_percent": 44.4, "memory_mb": 555.5},
    )
    writer = _FakeWriter()
    assert worker_health_service.record_worker_heartbeat(
        kind="celery",
        queues=["latex", "latex", "not a queue"],
        client=writer,
        worker_id="raw-host-or-container-id",
        recorded_at=datetime.now(timezone.utc),
    )

    assert len(writer.calls) == 1
    key, value, ttl = writer.calls[0]
    payload = json.loads(value)
    assert key == f"{HEARTBEAT_PREFIX}{payload['worker_id']}"
    assert ttl == worker_health_service.HEARTBEAT_TTL_SECONDS
    assert payload["worker_id"].startswith("celery-")
    assert payload["worker_id"] != "raw-host-or-container-id"
    assert payload["queues"] == ["latex"]
    assert payload["cpu_percent"] == 22.2
    assert payload["memory_percent"] == 44.4
    assert payload["memory_mb"] == 555.5
    assert set(payload) == {
        "worker_id",
        "kind",
        "queues",
        "recorded_at",
        "cpu_percent",
        "memory_percent",
        "memory_mb",
    }

    assert not worker_health_service.record_worker_heartbeat(kind="not-a-worker", client=writer)
    assert len(writer.calls) == 1


async def test_heartbeat_reads_batch_multiple_workers_with_one_mget():
    now = datetime.now(timezone.utc)
    client = _FakeAsyncRedis()
    _write_heartbeat(
        client,
        worker_id="celery-healthy0001",
        queues=["latex"],
        recorded_at=now - timedelta(seconds=10),
    )
    _write_heartbeat(
        client,
        worker_id="modal-degraded01",
        kind="modal",
        queues=["llm"],
        recorded_at=now - timedelta(seconds=90),
        memory_percent=None,
    )
    _write_heartbeat(
        client,
        worker_id="celery-stale00001",
        queues=["email"],
        recorded_at=now - timedelta(seconds=300),
    )

    health = await worker_health_service.get_worker_health(client=client, now=now)

    assert client.get_calls == []
    assert client.scan_calls == [(f"{HEARTBEAT_PREFIX}*", worker_health_service.HEARTBEAT_SCAN_COUNT)]
    assert len(client.mget_calls) == 1
    assert sorted(client.mget_calls[0]) == sorted(
        [
            f"{HEARTBEAT_PREFIX}celery-healthy0001",
            f"{HEARTBEAT_PREFIX}modal-degraded01",
            f"{HEARTBEAT_PREFIX}celery-stale00001",
        ]
    )
    assert health["read_ok"] is True
    assert health["status"] == "unhealthy"
    assert health["ttl_seconds"] == worker_health_service.HEARTBEAT_TTL_SECONDS
    assert health["stale_after_seconds"] == worker_health_service.STALE_AFTER_SECONDS
    assert health["active_workers"] == 2
    assert health["stale_workers"] == 1
    assert health["missing_metrics"] == 1
    assert health["queue_ownership"] == {"latex": 1, "llm": 1}
    assert health["unowned_queues"] == [queue for queue in EXPECTED_QUEUES if queue not in {"latex", "llm"}]
    components = {component["worker_id"]: component for component in health["components"]}
    assert set(components) == {
        "celery-healthy0001",
        "modal-degraded01",
        "celery-stale00001",
    }
    assert components["celery-healthy0001"]["status"] == "healthy"
    assert components["modal-degraded01"]["status"] == "degraded"
    assert components["celery-stale00001"]["status"] == "unhealthy"


async def test_heartbeat_read_chunks_mget_calls():
    client = _FakeAsyncRedis()
    batch_size = worker_health_service.HEARTBEAT_MGET_BATCH_SIZE
    for index in range(batch_size + 1):
        client.values[f"{HEARTBEAT_PREFIX}worker-{index:04d}"] = json.dumps({"index": index})

    payloads = await worker_health_service._read_heartbeat_payloads(client)

    assert [len(call) for call in client.mget_calls] == [batch_size, 1]
    assert client.get_calls == []
    assert len(payloads) == batch_size + 1
    assert sorted(payload["index"] for payload in payloads) == list(range(batch_size + 1))


async def test_heartbeat_read_handles_bytes_missing_invalid_and_oversized_values():
    now = datetime.now(timezone.utc)
    valid_str = _heartbeat_payload(recorded_at=now - timedelta(seconds=5))
    valid_bytes = _heartbeat_payload(recorded_at=now - timedelta(seconds=10))
    valid_bytes["worker_id"] = "celery-bytes000001"
    oversized = '{"padding":"' + ("x" * worker_health_service.HEARTBEAT_MAX_VALUE_BYTES) + '"}'
    client = _FakeAsyncRedis(
        {
            f"{HEARTBEAT_PREFIX}str": json.dumps(valid_str),
            f"{HEARTBEAT_PREFIX}bytes": json.dumps(valid_bytes).encode("utf-8"),
            f"{HEARTBEAT_PREFIX}missing": None,
            f"{HEARTBEAT_PREFIX}broken": "{not-json",
            f"{HEARTBEAT_PREFIX}badutf8": b"\xff\xfe{not-json",
            f"{HEARTBEAT_PREFIX}list": "[1, 2, 3]",
            f"{HEARTBEAT_PREFIX}oversized": oversized,
        }
    )

    health = await worker_health_service.get_worker_health(client=client, now=now)

    assert health["read_ok"] is True
    assert health["status"] == "healthy"
    assert health["active_workers"] == 2
    assert {component["worker_id"] for component in health["components"]} == {
        "celery-classify",
        "celery-bytes000001",
    }
    assert client.get_calls == []
    assert len(client.mget_calls) == 1


async def test_heartbeat_scan_over_limit_fails_closed(monkeypatch: pytest.MonkeyPatch):
    client = _FakeAsyncRedis()
    monkeypatch.setattr(worker_health_service, "HEARTBEAT_MAX_SCAN_KEYS", 2)
    for index in range(3):
        _write_heartbeat(client, worker_id=f"celery-limit{index:04d}")

    health = await worker_health_service.get_worker_health(client=client)

    assert health["read_ok"] is False
    assert health["status"] == "unhealthy"
    assert health["detail"] == "Worker heartbeats could not be read"
    assert health["components"] == []
    assert client.mget_calls == []
    assert client.get_calls == []


async def test_heartbeat_empty_scan_skips_mget():
    client = _FakeAsyncRedis()

    health = await worker_health_service.get_worker_health(client=client)

    assert health["read_ok"] is True
    assert health["status"] == "unhealthy"
    assert health["detail"] == "No worker heartbeats have been received"
    assert client.mget_calls == []
    assert client.get_calls == []


async def test_worker_health_requires_admin(client: AsyncClient, db_session: AsyncSession, heartbeat_redis):
    anonymous = await client.get("/admin/operations/health")
    assert anonymous.status_code == 401

    support_headers = await _headers(db_session, "support")
    supported = await client.get("/admin/operations/health", headers=support_headers)
    assert supported.status_code == 403

    admin_headers = await _headers(db_session, "admin")
    allowed = await client.get("/admin/operations/health", headers=admin_headers)
    assert allowed.status_code == 200


async def test_health_exposes_healthy_worker_and_queue_ownership(
    client: AsyncClient,
    db_session: AsyncSession,
    heartbeat_redis,
):
    admin_headers = await _headers(db_session, "admin")
    _write_heartbeat(heartbeat_redis, worker_id="celery-healthy0001")

    response = await client.get("/admin/operations/health", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    workers = body["workers"]

    assert workers["status"] == "healthy"
    assert workers["read_ok"] is True
    assert workers["last_check_at"]
    assert workers["active_workers"] == 1
    assert workers["stale_workers"] == 0
    assert workers["missing_metrics"] == 0
    assert workers["unowned_queues"] == []
    assert workers["queue_ownership"]["latex"] == 1
    assert body["sections"]["workers"]["status"] == "healthy"
    assert workers["providers"][0]["console_url"].startswith("https://modal.com/")

    component = workers["components"][0]
    assert component["worker_id"] == "celery-healthy0001"
    assert component["kind"] == "celery"
    assert component["status"] == "healthy"
    assert component["cpu_percent"] == 12.5
    assert component["memory_percent"] == 30.0
    assert component["memory_mb"] == 256.0
    assert component["queues"] == sorted(EXPECTED_QUEUES)
    assert "recorded_at" not in component


async def test_health_marks_missing_metrics_degraded(
    client: AsyncClient,
    db_session: AsyncSession,
    heartbeat_redis,
):
    admin_headers = await _headers(db_session, "admin")
    _write_heartbeat(
        heartbeat_redis,
        worker_id="celery-nometrics01",
        memory_percent=None,
        memory_mb=None,
    )

    response = await client.get("/admin/operations/health", headers=admin_headers)
    body = response.json()
    workers = body["workers"]
    assert workers["status"] == "degraded"
    assert workers["missing_metrics"] == 1
    assert workers["components"][0]["missing_metrics"] is True
    assert workers["components"][0]["status"] == "degraded"
    assert body["sections"]["workers"]["status"] == "degraded"


async def test_health_reports_stale_workers_and_partial_queue_ownership(
    client: AsyncClient,
    db_session: AsyncSession,
    heartbeat_redis,
):
    admin_headers = await _headers(db_session, "admin")
    _write_heartbeat(
        heartbeat_redis,
        worker_id="celery-stale000001",
        recorded_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    _write_heartbeat(
        heartbeat_redis,
        worker_id="celery-fresh000001",
        queues=["latex"],
    )

    response = await client.get("/admin/operations/health", headers=admin_headers)
    body = response.json()
    workers = body["workers"]

    assert workers["status"] == "unhealthy"
    assert workers["stale_workers"] == 1
    assert workers["active_workers"] == 1
    assert any(component["status"] == "unhealthy" for component in workers["components"])
    stale = next(component for component in workers["components"] if component["worker_id"] == "celery-stale000001")
    assert stale["age_seconds"] >= 300
    assert "llm" in workers["unowned_queues"]
    assert "latex" not in workers["unowned_queues"]
    assert "stale" in (workers["detail"] or "")
    assert body["sections"]["workers"]["stale_workers"] == 1


async def test_health_reports_no_heartbeats(
    client: AsyncClient,
    db_session: AsyncSession,
    heartbeat_redis,
):
    admin_headers = await _headers(db_session, "admin")
    response = await client.get("/admin/operations/health", headers=admin_headers)
    body = response.json()
    assert body["workers"]["status"] == "unhealthy"
    assert body["workers"]["read_ok"] is True
    assert body["workers"]["components"] == []
    assert body["workers"]["detail"] == "No worker heartbeats have been received"
    assert body["sections"]["workers"]["status"] == "unhealthy"


async def test_health_survives_provider_outage_without_leaking_details(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
):
    admin_headers = await _headers(db_session, "admin")

    from app.core import redis as redis_module

    monkeypatch.setattr(redis_module.redis_manager, "redis_client", _OutageRedis())

    response = await client.get("/admin/operations/health", headers=admin_headers)
    assert response.status_code == 200
    body = response.json()
    assert body["workers"]["status"] == "unhealthy"
    assert body["workers"]["read_ok"] is False
    assert body["workers"]["detail"] == "Worker heartbeats could not be read"
    assert "super-secret" not in response.text
    assert "provider-host" not in response.text
    assert "redis://" not in response.text


async def test_health_ignores_untrusted_heartbeat_fields(
    client: AsyncClient,
    db_session: AsyncSession,
    heartbeat_redis,
):
    admin_headers = await _headers(db_session, "admin")
    _write_heartbeat(
        heartbeat_redis,
        worker_id="celery-private0001",
        extra={
            "redis_url": "redis://latexy:super-secret@provider-host:6379/0",
            "container_id": "raw-container-abc123",
            "hostname": "production-host-01",
            "environment": {"REDIS_PASSWORD": "super-secret"},
        },
    )
    heartbeat_redis.values[f"{HEARTBEAT_PREFIX}broken"] = "{not-json"

    response = await client.get("/admin/operations/health", headers=admin_headers)
    assert response.status_code == 200
    assert "super-secret" not in response.text
    assert "provider-host" not in response.text
    assert "raw-container-abc123" not in response.text
    assert "production-host-01" not in response.text
    assert "REDIS_PASSWORD" not in response.text

    body = response.json()
    assert len(body["workers"]["components"]) == 1
    component = body["workers"]["components"][0]
    assert set(component) == {
        "worker_id",
        "kind",
        "status",
        "last_seen",
        "age_seconds",
        "cpu_percent",
        "memory_percent",
        "memory_mb",
        "queues",
        "missing_metrics",
        "missing_queue_ownership",
    }


class _FakeSyncHeartbeatWriter:
    def __init__(self, initial: dict[str, object] | None = None):
        self.values = dict(initial or {})
        self.set_calls: list[tuple[str, object, object]] = []
        self.delete_calls: list[str] = []
        self.closed = 0
        self.fail_delete = False

    def set(self, key, value, ex=None):
        self.set_calls.append((key, value, ex))
        self.values[key] = value

    def delete(self, key):
        self.delete_calls.append(key)
        if self.fail_delete:
            raise RuntimeError("delete failed")
        return 1 if self.values.pop(key, None) is not None else 0

    def close(self):
        self.closed += 1


class _FakeHeartbeatThread:
    def __init__(self, *, target=None, name=None, daemon=None, stay_alive_on_join=False):
        self.target = target
        self.name = name
        self.daemon = daemon
        self.stay_alive_on_join = stay_alive_on_join
        self.started = False
        self._alive = False
        self.join_calls = 0
        self.join_timeouts: list[float | None] = []

    def start(self):
        self.started = True
        self._alive = True

    def is_alive(self):
        return self._alive

    def join(self, timeout=None):
        self.join_calls += 1
        self.join_timeouts.append(timeout)
        if not self.stay_alive_on_join:
            self._alive = False

    def finish(self):
        self._alive = False


class _HeartbeatThreadFactory:
    def __init__(self, *, stay_alive_on_join=False):
        self.created: list[_FakeHeartbeatThread] = []
        self.stay_alive_on_join = stay_alive_on_join

    def Thread(self, *, target=None, name=None, daemon=None):
        thread = _FakeHeartbeatThread(
            target=target,
            name=name,
            daemon=daemon,
            stay_alive_on_join=self.stay_alive_on_join,
        )
        self.created.append(thread)
        return thread

    @staticmethod
    def Event():
        return threading.Event()

    @staticmethod
    def Lock():
        return threading.Lock()


@pytest.fixture
def worker_heartbeat_runtime(monkeypatch: pytest.MonkeyPatch):
    from app.core import redis as redis_module
    from app.workers import event_publisher

    monkeypatch.setattr(worker_health_service, "_heartbeat_thread", None)
    monkeypatch.setattr(worker_health_service, "_heartbeat_key", None)
    monkeypatch.setattr(worker_health_service, "_heartbeat_stop", threading.Event())
    monkeypatch.setattr(worker_health_service, "_sync_client", None)
    monkeypatch.setattr(worker_health_service, "_process_worker_ids", {})
    monkeypatch.setattr(redis_module.redis_manager, "sync_redis_client", None)
    monkeypatch.setattr(event_publisher, "_worker_redis", None)
    return redis_module


def _install_fake_heartbeat_threads(
    monkeypatch: pytest.MonkeyPatch, *, stay_alive_on_join: bool = False
) -> _HeartbeatThreadFactory:
    factory = _HeartbeatThreadFactory(stay_alive_on_join=stay_alive_on_join)
    monkeypatch.setattr(worker_health_service, "threading", factory)
    return factory


def test_heartbeat_stop_deletes_only_own_key_and_closes_fallback_once(
    monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime
):
    factory = _install_fake_heartbeat_threads(monkeypatch)
    other_key = f"{HEARTBEAT_PREFIX}celery-otherworker"
    modal_key = f"{HEARTBEAT_PREFIX}modal-container01"
    writer = _FakeSyncHeartbeatWriter({other_key: "other", modal_key: "modal"})
    monkeypatch.setattr(worker_health_service, "_sync_client", writer)

    worker_health_service.start_celery_worker_heartbeat()
    own_key = f"{HEARTBEAT_PREFIX}{worker_health_service._process_worker_id('celery')}"
    writer.values[own_key] = "own"
    stop_event = worker_health_service._heartbeat_stop

    worker_health_service.stop_celery_worker_heartbeat()

    assert stop_event.is_set()
    assert factory.created[0].join_timeouts == [worker_health_service.HEARTBEAT_STOP_JOIN_TIMEOUT_SECONDS]
    assert writer.delete_calls == [own_key]
    assert own_key not in writer.values
    assert writer.values == {other_key: "other", modal_key: "modal"}
    assert writer.closed == 1
    assert worker_health_service._sync_client is None
    assert worker_health_service._heartbeat_thread is None
    assert worker_health_service._heartbeat_key is None


def test_heartbeat_stop_does_not_close_configured_shared_client(
    monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime
):
    _install_fake_heartbeat_threads(monkeypatch)
    shared = _FakeSyncHeartbeatWriter()
    monkeypatch.setattr(worker_heartbeat_runtime.redis_manager, "sync_redis_client", shared)

    worker_health_service.start_celery_worker_heartbeat()
    own_key = f"{HEARTBEAT_PREFIX}{worker_health_service._process_worker_id('celery')}"
    shared.values[own_key] = "own"

    worker_health_service.stop_celery_worker_heartbeat()

    assert shared.delete_calls == [own_key]
    assert shared.closed == 0
    assert worker_heartbeat_runtime.redis_manager.sync_redis_client is shared
    assert worker_health_service._sync_client is None


def test_heartbeat_stop_is_idempotent_after_clean_shutdown(monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime):
    factory = _install_fake_heartbeat_threads(monkeypatch)
    writer = _FakeSyncHeartbeatWriter()
    monkeypatch.setattr(worker_health_service, "_sync_client", writer)

    worker_health_service.start_celery_worker_heartbeat()
    own_key = f"{HEARTBEAT_PREFIX}{worker_health_service._process_worker_id('celery')}"
    writer.values[own_key] = "own"
    worker_health_service.stop_celery_worker_heartbeat()
    thread = factory.created[0]

    worker_health_service.stop_celery_worker_heartbeat()

    assert writer.delete_calls == [own_key]
    assert writer.closed == 1
    assert thread.join_calls == 1
    assert worker_health_service._heartbeat_thread is None
    assert worker_health_service._heartbeat_key is None


def test_heartbeat_stop_without_start_does_not_touch_redis(monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime):
    shared = _FakeSyncHeartbeatWriter()
    fallback = _FakeSyncHeartbeatWriter()
    monkeypatch.setattr(worker_heartbeat_runtime.redis_manager, "sync_redis_client", shared)
    monkeypatch.setattr(worker_health_service, "_sync_client", fallback)

    def fail_get_sync_client(client=None):
        raise AssertionError("heartbeat shutdown must not connect to Redis when never started")

    monkeypatch.setattr(worker_health_service, "_get_sync_client", fail_get_sync_client)

    worker_health_service.stop_celery_worker_heartbeat()

    assert shared.delete_calls == []
    assert shared.closed == 0
    assert fallback.delete_calls == []
    assert fallback.closed == 0
    assert worker_health_service._sync_client is fallback
    assert worker_health_service._heartbeat_thread is None
    assert worker_health_service._heartbeat_key is None


def test_heartbeat_stop_keeps_client_when_thread_outlives_join_timeout(
    monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime
):
    factory = _install_fake_heartbeat_threads(monkeypatch, stay_alive_on_join=True)
    other_key = f"{HEARTBEAT_PREFIX}celery-otherworker"
    writer = _FakeSyncHeartbeatWriter({other_key: "other"})
    monkeypatch.setattr(worker_health_service, "_sync_client", writer)

    worker_health_service.start_celery_worker_heartbeat()
    own_key = f"{HEARTBEAT_PREFIX}{worker_health_service._process_worker_id('celery')}"
    writer.values[own_key] = "own"
    stop_event = worker_health_service._heartbeat_stop
    thread = factory.created[0]

    worker_health_service.stop_celery_worker_heartbeat()

    assert stop_event.is_set()
    assert thread.join_timeouts == [worker_health_service.HEARTBEAT_STOP_JOIN_TIMEOUT_SECONDS]
    assert thread.is_alive()
    assert writer.delete_calls == []
    assert writer.closed == 0
    assert worker_health_service._sync_client is writer
    assert own_key in writer.values
    assert worker_health_service._heartbeat_thread is None
    assert worker_health_service._heartbeat_key is None

    worker_health_service.stop_celery_worker_heartbeat()
    thread.finish()
    worker_health_service.stop_celery_worker_heartbeat()

    assert thread.join_calls == 1
    assert writer.delete_calls == []
    assert writer.closed == 0
    assert worker_health_service._sync_client is writer


def test_heartbeat_start_stop_can_restart_and_tracks_new_key(monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime):
    factory = _install_fake_heartbeat_threads(monkeypatch)
    first_writer = _FakeSyncHeartbeatWriter()
    monkeypatch.setattr(worker_health_service, "_sync_client", first_writer)

    worker_health_service.start_celery_worker_heartbeat()
    first_thread = factory.created[0]
    own_key = f"{HEARTBEAT_PREFIX}{worker_health_service._process_worker_id('celery')}"
    first_writer.values[own_key] = "first"
    first_stop = worker_health_service._heartbeat_stop

    worker_health_service.start_celery_worker_heartbeat()
    assert len(factory.created) == 1
    assert worker_health_service._heartbeat_thread is first_thread

    worker_health_service.stop_celery_worker_heartbeat()
    assert first_stop.is_set()
    assert first_writer.delete_calls == [own_key]
    assert first_writer.closed == 1
    assert worker_health_service._heartbeat_thread is None

    second_writer = _FakeSyncHeartbeatWriter()
    monkeypatch.setattr(worker_health_service, "_sync_client", second_writer)
    worker_health_service.start_celery_worker_heartbeat()
    second_thread = factory.created[1]
    second_stop = worker_health_service._heartbeat_stop
    second_writer.values[own_key] = "second"

    assert len(factory.created) == 2
    assert second_thread is not first_thread
    assert second_thread.started
    assert worker_health_service._heartbeat_thread is second_thread
    assert worker_health_service._heartbeat_key == own_key
    assert second_stop is not first_stop

    worker_health_service.stop_celery_worker_heartbeat()

    assert second_stop.is_set()
    assert second_writer.delete_calls == [own_key]
    assert second_writer.closed == 1
    assert first_writer.closed == 1
    assert first_thread.join_calls == 1
    assert second_thread.join_calls == 1
    assert worker_health_service._heartbeat_thread is None
    assert worker_health_service._heartbeat_key is None


def test_heartbeat_stop_swallows_delete_failure_and_still_closes_fallback(
    monkeypatch: pytest.MonkeyPatch, worker_heartbeat_runtime
):
    _install_fake_heartbeat_threads(monkeypatch)
    writer = _FakeSyncHeartbeatWriter()
    writer.fail_delete = True
    monkeypatch.setattr(worker_health_service, "_sync_client", writer)

    worker_health_service.start_celery_worker_heartbeat()
    own_key = f"{HEARTBEAT_PREFIX}{worker_health_service._process_worker_id('celery')}"
    writer.values[own_key] = "own"

    worker_health_service.stop_celery_worker_heartbeat()

    assert writer.delete_calls == [own_key]
    assert writer.closed == 1
    assert worker_health_service._sync_client is None
    assert worker_health_service._heartbeat_thread is None
    assert worker_health_service._heartbeat_key is None
